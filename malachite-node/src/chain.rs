mod evidence;
#[cfg(test)]
mod tests;

use std::collections::BTreeSet;
use std::time::Instant;

use anyhow::{Context, Result, ensure};
use bytes::Bytes;
use malachitebft_app_channel::app::types::codec::Codec;
use malachitebft_core_types::{CommitCertificate, ExtendedCommitCertificate};
use prost::Message;
use time::{OffsetDateTime, format_description::well_known::Rfc3339};
use tokio::task::block_in_place;

use crate::abci::{Application, native, wire};
use crate::config::{Genesis, MAX_TX_BYTES, MAX_VALIDATORS, read_validator_updates, timestamp};
use crate::consensus::{BlockId, BlockValue, XianCodec, XianContext, XianVerifier};
use crate::store::{ChainState, Decision, Store, TransactionIndex};

pub type Certificate = CommitCertificate<XianContext>;
pub type ExtendedCertificate = ExtendedCommitCertificate<XianContext>;
pub const MAX_CLOCK_DRIFT_NANOS: u64 = 5_000_000_000;

pub fn proposal_time(parent: u64, now: u64) -> Result<u64> {
    let earliest = parent.checked_add(1).context("chain clock is exhausted")?;
    Ok(now.max(earliest))
}

pub fn check_live_time(parent: u64, proposed: u64, now: u64) -> Result<()> {
    // A certified parent can be ahead of the local clock after an adjustment.
    // In that case only the minimum monotonic successor is allowed.
    let limit = proposal_time(parent, now.saturating_add(MAX_CLOCK_DRIFT_NANOS))?;
    ensure!(
        proposed <= limit,
        "block time is too far ahead of the local clock"
    );
    Ok(())
}

pub async fn recover(
    app: &mut Application,
    store: &Store,
    genesis: &Genesis,
    verifier: &XianVerifier,
) -> Result<ChainState> {
    let status = app.chain_info(&genesis.chain_id).await?;
    let Some(state) = store.state()? else {
        return initialize(app, store, genesis, &status).await;
    };

    ensure!(
        state.domain == genesis.domain,
        "configuration genesis differs from initialized node"
    );
    if let Some(decision) = store.pending()? {
        let mut commit = BlockCommit::new(store, &state, verifier, genesis);
        return commit.recover_pending(app, &status, &decision).await;
    }
    ensure!(
        same_app_point(
            &status,
            state.height,
            state.time_nanos,
            &state.app_hash,
            state.hash
        ),
        "application head disagrees with completed Rust chain"
    );
    Ok(state)
}

async fn initialize(
    app: &mut Application,
    store: &Store,
    genesis: &Genesis,
    status: &native::ApplicationInfo,
) -> Result<ChainState> {
    let info = status.info.as_ref().context("missing application info")?;
    ensure!(
        info.last_block_height == 0 && status.committed_block_id.is_empty(),
        "missing Rust chain store for existing application state"
    );
    let initialized = app.init_chain(genesis.init_request()?).await?;
    ensure!(
        initialized.app_hash == genesis.expected_app_hash,
        "application uses a different genesis state"
    );
    let approved =
        crate::consensus::ValidatorSet::new(read_validator_updates(&initialized.validators)?)?;
    ensure!(
        approved == genesis.validators,
        "application and Rust genesis validator sets disagree"
    );
    let state = ChainState {
        domain: genesis.domain,
        height: 0,
        time_nanos: genesis.time_nanos,
        hash: None,
        app_hash: initialized.app_hash,
        earliest: None,
        last_validators: None,
        certificate: Bytes::new(),
        current_validators: approved.clone(),
        next_validators: approved,
    };
    block_in_place(|| store.init(&state))?;
    Ok(state)
}

fn same_app_point(
    status: &native::ApplicationInfo,
    height: u64,
    time_nanos: u64,
    hash: &[u8],
    expected_id: Option<[u8; 32]>,
) -> bool {
    // Genesis has no decision. Later blocks can share a state root, so
    // recovery must match the ID recorded alongside the application writes.
    let Some(info) = &status.info else {
        return false;
    };
    let block_id = status.committed_block_id.as_slice();
    let same_block = match expected_id {
        Some(id) => block_id == id,
        None => height == 0 && block_id.is_empty(),
    };
    same_block
        && status.time_nanos == time_nanos
        && u64::try_from(info.last_block_height) == Ok(height)
        && info.last_block_app_hash == hash
}

async fn commit_application(app: &mut Application, decision: &Decision) -> Result<()> {
    app.commit_decision(
        native::Checkpoint {
            height: decision.height,
            app_hash: decision.app_hash.clone(),
        },
        decision.hash,
    )
    .await
}

pub struct BlockCommit<'a> {
    store: &'a Store,
    state: &'a ChainState,
    verifier: &'a XianVerifier,
    genesis: &'a Genesis,
}

pub struct VerifiedBlock {
    previous_votes: Option<wire::CommitInfo>,
    evidence: Vec<wire::Misbehavior>,
}

impl<'a> BlockCommit<'a> {
    pub fn new(
        store: &'a Store,
        state: &'a ChainState,
        verifier: &'a XianVerifier,
        genesis: &'a Genesis,
    ) -> Self {
        Self {
            store,
            state,
            verifier,
            genesis,
        }
    }

    pub async fn check(&self, value: &BlockValue) -> Result<VerifiedBlock> {
        ensure!(
            value.height == self.state.height + 1,
            "unexpected block height"
        );
        ensure!(
            value.previous_app_hash == self.state.app_hash,
            "incorrect previous application hash"
        );
        ensure!(
            value.time_nanos > self.state.time_nanos,
            "block time must advance past the committed parent"
        );
        ensure!(
            self.state
                .current_validators
                .validators()
                .iter()
                .any(|entry| entry.address == value.proposer),
            "block proposer is not in validator set"
        );
        let mut total = 0usize;
        for tx in &value.txs {
            ensure!(
                !tx.is_empty() && tx.len() <= MAX_TX_BYTES,
                "invalid transaction size"
            );
            total = total
                .checked_add(tx.len())
                .context("block transaction bytes overflowed")?;
        }
        ensure!(
            total <= self.genesis.block_bytes,
            "block exceeds transaction byte budget"
        );
        Ok(VerifiedBlock {
            previous_votes: self.previous_votes(value).await?,
            evidence: self.verify_evidence(&value.evidence).await?,
        })
    }

    async fn previous_votes(&self, value: &BlockValue) -> Result<Option<wire::CommitInfo>> {
        let Some(expected) = self.state.hash else {
            ensure!(
                value.previous_commit.is_none(),
                "genesis has no previous commit certificate"
            );
            return Ok(None);
        };
        let bytes = value
            .previous_commit
            .as_ref()
            .context("missing previous commit certificate")?;
        let cert: Certificate = XianCodec.decode(Bytes::copy_from_slice(bytes))?;
        ensure!(
            cert.height.0 == self.state.height && cert.value_id.0 == expected,
            "previous certificate is for a different block"
        );
        let past = self
            .state
            .last_validators
            .as_ref()
            .context("missing previous validator set")?;
        self.verifier.verify_certificate(&cert, past).await?;
        let signers: BTreeSet<_> = cert
            .commit_signatures
            .iter()
            .map(|signature| signature.address)
            .collect();
        let votes = past
            .validators()
            .iter()
            .map(|entry| wire::VoteInfo {
                validator: Some(wire::Validator {
                    address: entry.address.0.to_vec(),
                    power: entry.power as i64,
                }),
                block_id_flag: if signers.contains(&entry.address) {
                    2
                } else {
                    // A certificate can omit a healthy validator's vote.
                    0
                },
            })
            .collect();
        Ok(Some(wire::CommitInfo {
            round: cert.round.as_i64().try_into()?,
            votes,
        }))
    }

    pub async fn process(
        &self,
        app: &mut Application,
        value: &BlockValue,
        id: BlockId,
        verified: VerifiedBlock,
    ) -> Result<bool> {
        let verdict = app
            .process_proposal(wire::RequestProcessProposal {
                txs: value.txs.clone(),
                proposed_last_commit: verified.previous_votes,
                misbehavior: verified.evidence,
                hash: id.0.to_vec(),
                height: value.height.try_into()?,
                time: Some(timestamp(value.time_nanos)),
                proposer_address: value.proposer.0.to_vec(),
                ..Default::default()
            })
            .await?;
        Ok(verdict.status == wire::response_process_proposal::ProposalStatus::Accept as i32)
    }

    pub async fn finalize_request(
        &self,
        value: &BlockValue,
        id: BlockId,
    ) -> Result<native::FinalizeBlock> {
        let verified = self.check(value).await?;
        Ok(native::FinalizeBlock {
            parent: Some(native::Checkpoint {
                height: self.state.height,
                app_hash: self.state.app_hash.clone(),
            }),
            block: Some(wire::RequestFinalizeBlock {
                txs: value.txs.clone(),
                decided_last_commit: verified.previous_votes,
                misbehavior: verified.evidence,
                hash: id.0.to_vec(),
                height: value.height.try_into()?,
                time: Some(timestamp(value.time_nanos)),
                proposer_address: value.proposer.0.to_vec(),
                ..Default::default()
            }),
        })
    }

    async fn execute(
        &self,
        app: &mut Application,
        value: &BlockValue,
        request: native::FinalizeBlock,
    ) -> Result<wire::ResponseFinalizeBlock> {
        let result = app.finalize_block(request).await?;
        ensure!(
            result.app_hash.len() == 32 && result.tx_results.len() == value.txs.len(),
            "application returned an invalid finalized block"
        );
        Ok(result)
    }

    pub async fn persist(
        &mut self,
        app: &mut Application,
        certificate: ExtendedCertificate,
        value_bytes: Bytes,
        value: &BlockValue,
        request: native::FinalizeBlock,
    ) -> Result<(ChainState, TransactionIndex)> {
        let decision = self
            .prepare_decision(app, certificate, value_bytes, value, request)
            .await?;
        self.commit_decision(app, &decision, value).await
    }

    async fn certified_value(
        &self,
        decision: &Decision,
    ) -> Result<(BlockValue, ExtendedCertificate)> {
        let value = BlockValue::decode(&decision.value)?;
        let id = BlockId::from_block_bytes(&decision.value);
        let certificate: ExtendedCertificate = XianCodec.decode(decision.certificate.clone())?;
        ensure!(
            id.0 == decision.hash
                && certificate.value_id == id
                && certificate.height.0 == value.height,
            "stored decision contains a mismatched commit certificate"
        );
        ensure!(
            certificate
                .commit_signatures
                .iter()
                .all(|signature| signature.extension.is_none()),
            "stored decision contains an unsupported vote extension"
        );
        self.verifier
            .verify_certificate(
                &certificate.trim_vote_extensions(),
                &self.state.current_validators,
            )
            .await?;
        Ok((value, certificate))
    }

    fn pending_response(
        &self,
        decision: &Decision,
        value: &BlockValue,
    ) -> Result<wire::ResponseFinalizeBlock> {
        ensure!(
            value.height == self.state.height + 1
                && decision.height == value.height
                && decision.time_nanos == value.time_nanos
                && decision.previous_hash == self.state.hash
                && value.previous_app_hash == self.state.app_hash,
            "pending block does not match the stored chain"
        );
        let saved = wire::ResponseFinalizeBlock::decode(decision.response.as_slice())?;
        ensure!(
            saved.app_hash == decision.app_hash && saved.tx_results.len() == value.txs.len(),
            "pending block has an inconsistent finalize response"
        );
        let upcoming = self
            .state
            .next_validators
            .apply_updates(read_validator_updates(&saved.validator_updates)?)?;
        ensure!(
            decision.validators == self.state.current_validators
                && decision.upcoming_validators == upcoming,
            "pending validator sets disagree with the parent and finalize response"
        );
        Ok(saved)
    }

    async fn recover_pending(
        &mut self,
        app: &mut Application,
        status: &native::ApplicationInfo,
        decision: &Decision,
    ) -> Result<ChainState> {
        // The application may already have committed this block. Authenticate
        // the staged value and its publication metadata even if replay is skipped.
        let (value, _) = self.certified_value(decision).await?;
        let saved = self.pending_response(decision, &value)?;
        if same_app_point(
            status,
            self.state.height,
            self.state.time_nanos,
            &self.state.app_hash,
            self.state.hash,
        ) {
            let request = self
                .finalize_request(&value, BlockId(decision.hash))
                .await?;
            let restored = self.execute(app, &value, request).await?;
            ensure!(
                restored == saved,
                "replay produced a different finalize response"
            );
            commit_application(app, decision).await?;
        } else {
            ensure!(
                same_app_point(
                    status,
                    decision.height,
                    decision.time_nanos,
                    &decision.app_hash,
                    Some(decision.hash)
                ),
                "application head disagrees with pending Rust decision"
            );
        }
        block_in_place(|| {
            self.store
                .complete(self.state, decision, &value.txs, &value.evidence)
        })
    }

    pub async fn replay_checkpoint(
        &mut self,
        app: &mut Application,
        archived: &Decision,
    ) -> Result<ChainState> {
        let (value, certificate) = self.certified_value(archived).await?;
        let id = certificate.value_id;
        let verified = self.check(&value).await?;
        ensure!(
            self.process(app, &value, id, verified).await?,
            "application rejected archived proposal"
        );
        let request = self.finalize_request(&value, id).await?;
        let decision = self
            .prepare_decision(app, certificate, archived.value.clone(), &value, request)
            .await?;
        ensure!(
            &decision == archived,
            "replayed application decision differs from archived history"
        );
        self.commit_decision(app, &decision, &value)
            .await
            .map(|(state, _)| state)
    }

    async fn prepare_decision(
        &mut self,
        app: &mut Application,
        certificate: ExtendedCertificate,
        value_bytes: Bytes,
        value: &BlockValue,
        request: native::FinalizeBlock,
    ) -> Result<Decision> {
        let result = self.execute(app, value, request).await?;
        let upcoming_validators = self
            .state
            .next_validators
            .apply_updates(read_validator_updates(&result.validator_updates)?)?;
        ensure!(
            upcoming_validators.validators().len() <= MAX_VALIDATORS,
            "validator update exceeds validator limit"
        );
        Ok(Decision {
            height: value.height,
            time_nanos: value.time_nanos,
            hash: certificate.value_id.0,
            previous_hash: self.state.hash,
            value: value_bytes,
            certificate: XianCodec.encode(&certificate)?,
            validators: self.state.current_validators.clone(),
            upcoming_validators,
            response: result.encode_to_vec(),
            app_hash: result.app_hash,
        })
    }

    async fn commit_decision(
        &self,
        app: &mut Application,
        decision: &Decision,
        value: &BlockValue,
    ) -> Result<(ChainState, TransactionIndex)> {
        let stage_started = Instant::now();
        let indexed = block_in_place(|| self.store.stage(decision, &value.txs))?;
        tracing::trace!(height = decision.height, elapsed = ?stage_started.elapsed(), "stage application decision");
        commit_application(app, decision).await?;
        let publish_started = Instant::now();
        let state = block_in_place(|| {
            self.store
                .complete(self.state, decision, &value.txs, &value.evidence)
        })?;
        tracing::trace!(height = decision.height, elapsed = ?publish_started.elapsed(), "publish application decision");
        Ok((state, indexed))
    }
}

pub fn format_time(nanos: u64) -> Result<String> {
    Ok(OffsetDateTime::from_unix_timestamp_nanos(i128::from(nanos))?.format(&Rfc3339)?)
}

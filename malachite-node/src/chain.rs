#[cfg(test)]
mod tests;

use std::collections::BTreeSet;

use anyhow::{Context, Result, ensure};
use bytes::Bytes;
use malachitebft_app_channel::app::types::codec::Codec;
use malachitebft_core_types::{CommitCertificate, ExtendedCommitCertificate};
use prost::Message;
use time::{OffsetDateTime, format_description::well_known::Rfc3339};
use tokio::task::block_in_place;

use crate::abci::{Application, wire};
use crate::config::{Genesis, MAX_TX_BYTES, MAX_VALIDATORS, read_validator_updates, timestamp};
use crate::consensus::{BlockId, BlockValue, XianCodec, XianContext, XianVerifier};
use crate::store::{ChainState, Decision, Store};

pub type Certificate = CommitCertificate<XianContext>;
pub type ExtendedCertificate = ExtendedCommitCertificate<XianContext>;
pub const MAX_TIME_STEP_NANOS: u64 = 30_000_000_000;

pub async fn recover(
    app: &mut Application,
    store: &Store,
    genesis: &Genesis,
    verifier: &XianVerifier,
) -> Result<ChainState> {
    let info = app.info(wire::RequestInfo::default()).await?;
    let Some(state) = store.state()? else {
        ensure!(
            info.last_block_height == 0,
            "missing Rust chain store for existing application state"
        );
        let initialized = app.init_chain(genesis.init_request()?).await?;
        ensure!(
            initialized.app_hash.len() == 32,
            "invalid genesis application root"
        );
        if let Some(expected) = genesis.expected_app_hash {
            ensure!(
                initialized.app_hash == expected,
                "application uses a different genesis state"
            );
        }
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
        return Ok(state);
    };

    ensure!(
        state.domain == genesis.domain,
        "configuration genesis differs from initialized node"
    );
    if let Some(decision) = store.pending()? {
        let value = BlockValue::decode(&decision.value)?;
        ensure!(
            value.height == state.height + 1,
            "pending block does not extend chain"
        );
        if same_app_point(&info, state.height, &state.app_hash) {
            let mut commit = BlockCommit::new(store, &state, verifier, genesis.block_bytes);
            let restored = commit.execute(app, &value, BlockId(decision.hash)).await?;
            let saved = wire::ResponseFinalizeBlock::decode(decision.response.as_slice())?;
            ensure!(
                restored == saved,
                "replay produced a different finalize response"
            );
            app.commit(wire::RequestCommit {}).await?;
        } else {
            ensure!(
                same_app_point(&info, decision.height, &decision.app_hash),
                "application head disagrees with pending Rust decision"
            );
        }
        return block_in_place(|| store.complete(&state, &decision, &value.txs));
    }
    ensure!(
        same_app_point(&info, state.height, &state.app_hash),
        "application head disagrees with completed Rust chain"
    );
    Ok(state)
}

fn same_app_point(info: &wire::ResponseInfo, height: u64, hash: &[u8]) -> bool {
    u64::try_from(info.last_block_height) == Ok(height) && info.last_block_app_hash == hash
}

pub struct BlockCommit<'a> {
    store: &'a Store,
    state: &'a ChainState,
    verifier: &'a XianVerifier,
    block_bytes: usize,
}

impl<'a> BlockCommit<'a> {
    pub fn new(
        store: &'a Store,
        state: &'a ChainState,
        verifier: &'a XianVerifier,
        block_bytes: usize,
    ) -> Self {
        Self {
            store,
            state,
            verifier,
            block_bytes,
        }
    }

    pub async fn check(&self, value: &BlockValue) -> Result<Option<wire::CommitInfo>> {
        ensure!(
            value.height == self.state.height + 1,
            "unexpected block height"
        );
        ensure!(
            value.previous_app_hash == self.state.app_hash,
            "incorrect previous application hash"
        );
        ensure!(
            value.time_nanos > self.state.time_nanos
                && value.time_nanos - self.state.time_nanos <= MAX_TIME_STEP_NANOS,
            "block time must advance by at most 30 seconds"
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
            total <= self.block_bytes,
            "block exceeds transaction byte budget"
        );
        self.previous_votes(value).await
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
                    1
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
        votes: Option<wire::CommitInfo>,
    ) -> Result<bool> {
        let verdict = app
            .process_proposal(wire::RequestProcessProposal {
                txs: value.txs.clone(),
                proposed_last_commit: votes,
                hash: id.0.to_vec(),
                height: value.height.try_into()?,
                time: Some(timestamp(value.time_nanos)),
                proposer_address: value.proposer.0.to_vec(),
                ..Default::default()
            })
            .await?;
        Ok(verdict.status == wire::response_process_proposal::ProposalStatus::Accept as i32)
    }

    async fn execute(
        &mut self,
        app: &mut Application,
        value: &BlockValue,
        id: BlockId,
    ) -> Result<wire::ResponseFinalizeBlock> {
        let votes = self.check(value).await?;
        let result = app
            .finalize_block(wire::RequestFinalizeBlock {
                txs: value.txs.clone(),
                decided_last_commit: votes,
                hash: id.0.to_vec(),
                height: value.height.try_into()?,
                time: Some(timestamp(value.time_nanos)),
                proposer_address: value.proposer.0.to_vec(),
                ..Default::default()
            })
            .await?;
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
    ) -> Result<ChainState> {
        let result = self.execute(app, value, certificate.value_id).await?;
        let upcoming_validators = self
            .state
            .next_validators
            .apply_updates(read_validator_updates(&result.validator_updates)?)?;
        ensure!(
            upcoming_validators.validators().len() <= MAX_VALIDATORS,
            "validator update exceeds validator limit"
        );
        let decision = Decision {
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
        };
        block_in_place(|| self.store.stage(&decision))?;
        app.commit(wire::RequestCommit {}).await?;
        block_in_place(|| self.store.complete(self.state, &decision, &value.txs))
    }
}

pub fn format_time(nanos: u64) -> Result<String> {
    Ok(OffsetDateTime::from_unix_timestamp_nanos(i128::from(nanos))?.format(&Rfc3339)?)
}

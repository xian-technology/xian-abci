use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{Context as _, Result, anyhow, bail, ensure};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use bytes::Bytes;
use malachitebft_app_channel::app::config::{
    ChannelNames, ConsensusConfig, NodeConfig, P2pConfig, ValueSyncConfig,
};
use malachitebft_app_channel::app::consensus::{
    LocallyProposedValue, MAX_FUTURE_ROUND_LOOKAHEAD, VoteExtensionError,
};
use malachitebft_app_channel::app::engine::host::SyncedValueOutcome;
use malachitebft_app_channel::app::engine::util::streaming::{
    StreamContent, StreamId, StreamMessage,
};
use malachitebft_app_channel::app::types::codec::Codec;
use malachitebft_app_channel::app::types::sync::RawDecidedValue;
use malachitebft_app_channel::app::types::{Keypair, ProposedValue};
use malachitebft_app_channel::{
    AppMsg, Channels, ConsensusContext, EngineBuilder, NetworkContext, NetworkIdentity, NetworkMsg,
    RequestContext, Signer, SyncContext, WalContext,
};
use malachitebft_core_types::{Context, HeightParams, LinearTimeouts, Round, Validity};
use tokio::net::TcpListener;
use tokio::sync::broadcast;
use tokio::task::block_in_place;

use crate::abci::{Application, wire};
use crate::backend::{Backend, MAX_PENDING_BYTES};
use crate::chain::{BlockCommit, ExtendedCertificate, MAX_TIME_STEP_NANOS, recover};
use crate::config::{Genesis, MAX_TX_BYTES, Settings, timestamp};
use crate::consensus::{
    Address, BlockId, BlockValue, Height, ProposalPart, XianCodec, XianContext, XianSigner,
    XianVerifier,
};
use crate::store::{ChainState, Store};

const BLOCK_INTERVAL: Duration = Duration::from_secs(1);
const MAX_PROPOSAL_BYTES: usize = crate::config::MAX_BLOCK_BYTES + 512 * 1024;
const MAX_TRACKED_VALUES: usize = 96;

#[derive(Clone)]
struct EngineConfig {
    moniker: String,
    consensus: ConsensusConfig,
    sync: ValueSyncConfig,
}

impl NodeConfig for EngineConfig {
    fn moniker(&self) -> &str {
        &self.moniker
    }
    fn consensus(&self) -> &ConsensusConfig {
        &self.consensus
    }
    fn consensus_mut(&mut self) -> &mut ConsensusConfig {
        &mut self.consensus
    }
    fn value_sync(&self) -> &ValueSyncConfig {
        &self.sync
    }
    fn value_sync_mut(&mut self) -> &mut ValueSyncConfig {
        &mut self.sync
    }
}

pub async fn run(settings: Settings) -> Result<()> {
    let genesis = Genesis::read(&settings.genesis_path)?;
    let private = settings.key()?;
    let public = private.public_key();
    let address = Address::from_public_key(&public);
    let signer = XianSigner::new(genesis.domain, private.clone());
    let verifier = XianVerifier::new(genesis.domain);
    let keypair = Keypair::ed25519_from_bytes(private.inner().to_bytes())?;
    let peer = keypair.public().to_peer_id();
    let moniker = settings.moniker.unwrap_or_else(|| hex::encode(address.0));
    let proof = signer
        .sign_validator_proof(public.as_bytes().to_vec(), peer.to_bytes())
        .await?;
    let identity = NetworkIdentity::new_validator(
        moniker.clone(),
        keypair,
        address.to_string(),
        XianCodec.encode(&proof)?,
    );

    let topic_prefix = format!("/xian/{}", URL_SAFE_NO_PAD.encode(genesis.domain));
    let config = EngineConfig {
        moniker: moniker.clone(),
        consensus: ConsensusConfig {
            p2p: P2pConfig {
                listen_addr: settings.p2p_addr,
                persistent_peers: settings.peers,
                pubsub_max_size: bytesize::ByteSize::mib(10),
                rpc_max_size: bytesize::ByteSize::mib(12),
                channel_names: ChannelNames {
                    consensus: format!("{topic_prefix}/consensus"),
                    proposal_parts: format!("{topic_prefix}/parts"),
                    sync: format!("{topic_prefix}/sync"),
                    liveness: format!("{topic_prefix}/liveness"),
                },
                ..Default::default()
            },
            ..Default::default()
        },
        sync: ValueSyncConfig {
            status_update_interval: Duration::from_secs(2),
            batch_size: 1,
            ..Default::default()
        },
    };

    let rpc_listener = TcpListener::bind(settings.rpc_addr).await?;
    let mempool_listener = TcpListener::bind(settings.mempool_addr).await?;
    let store = Store::open(&settings.data_dir)?;
    let wal = settings.data_dir.join("consensus.wal");
    store.bind_validator(&address.0, &wal)?;
    let mut app = Application::connect(&settings.abci_addr).await?;
    let state = recover(&mut app, &store, &genesis, &verifier).await?;
    let (mut channels, mut engine) = EngineBuilder::new(XianContext, config)
        .with_default_wal(WalContext::new(wal, XianCodec))
        .with_default_network(NetworkContext::new(identity, XianCodec))
        .with_default_consensus(ConsensusContext::new_validator(
            address,
            Box::new(XianVerifier::new(genesis.domain)),
            Box::new(XianSigner::new(genesis.domain, private)),
        ))
        .with_default_sync(SyncContext::new(XianCodec))
        .with_default_request(RequestContext::new(100))
        .build()
        .await
        .map_err(|error| anyhow!("{error:#}"))?;

    let domain = genesis.domain;
    let (outbound, _) = broadcast::channel(32);
    let backend = Backend::new(
        app,
        store,
        genesis,
        (address, peer.to_string(), moniker),
        channels.net_requests.clone(),
        outbound.clone(),
    );
    let mut host = Host::new(backend.clone(), state, address, signer, verifier)?;
    let snapshot = backend.clone();
    let admit = backend.clone();
    let gossip = crate::gossip::run(
        mempool_listener,
        settings.mempool_peers,
        domain,
        outbound,
        MAX_TX_BYTES,
        move || snapshot.candidates(MAX_PENDING_BYTES),
        move |tx| {
            let admit = admit.clone();
            async move {
                admit.admit_peer(tx).await;
            }
        },
    );
    tracing::info!(%address, %peer, chain = %backend.genesis_data().chain_id, height = host.state.height, "starting Xian Malachite node");
    let mut terminate = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    let result = tokio::select! {
        result = host.drive(&mut channels) => result,
        result = crate::rpc::serve(rpc_listener, Arc::new(backend)) => result.map_err(Into::into),
        result = gossip => result.map_err(Into::into),
        result = &mut engine.handle => result.context("Malachite engine task failed").and_then(|_| Err(anyhow!("Malachite engine stopped"))),
        result = tokio::signal::ctrl_c() => result.map_err(Into::into),
        _ = terminate.recv() => Ok(()),
    };
    let safety_reason = engine.safety_hang.borrow().clone();
    let _ = engine.actor.kill_and_wait(None).await;
    if let Some(reason) = safety_reason {
        bail!("Malachite safety halt: {reason}");
    }
    result
}

struct Host {
    backend: Backend,
    state: ChainState,
    address: Address,
    signer: XianSigner,
    verifier: XianVerifier,
    round: Round,
    checked: BTreeMap<BlockId, (Round, Validity)>,
    stream_sequence: u64,
}

impl Host {
    fn new(
        backend: Backend,
        state: ChainState,
        address: Address,
        signer: XianSigner,
        verifier: XianVerifier,
    ) -> Result<Self> {
        let checked = backend
            .store()
            .height_parts(state.height + 1)?
            .into_iter()
            .map(|(id, part)| (id, (part.round, Validity::Valid)))
            .collect();
        Ok(Self {
            backend,
            state,
            address,
            signer,
            verifier,
            round: Round::new(0),
            checked,
            stream_sequence: 0,
        })
    }

    fn height(&self) -> Height {
        Height(self.state.height + 1)
    }

    fn params(&self) -> HeightParams<XianContext> {
        HeightParams::new(
            self.state.current_validators.clone(),
            LinearTimeouts::default(),
            Some(BLOCK_INTERVAL),
        )
    }

    fn block_commit(&self) -> BlockCommit<'_> {
        BlockCommit::new(
            self.backend.store(),
            &self.state,
            &self.verifier,
            self.backend.genesis_data().block_bytes,
        )
    }

    async fn drive(&mut self, channels: &mut Channels<XianContext>) -> Result<()> {
        let mut round_started = None;
        while let Some(message) = channels.consensus.recv().await {
            match message {
                AppMsg::ConsensusReady { reply } => {
                    block_in_place(|| self.backend.store().mark_started())?;
                    let _ = reply.send((self.height(), self.params()));
                }
                AppMsg::StartedRound {
                    height,
                    round,
                    reply_value,
                    ..
                } => {
                    ensure!(
                        height == self.height(),
                        "Malachite started an unexpected height"
                    );
                    self.round = round;
                    round_started = Some(std::time::Instant::now());
                    let values = self.recover_round(round, channels)?;
                    let _ = reply_value.send(values);
                }
                AppMsg::GetValue {
                    height,
                    round,
                    reply,
                    ..
                } => {
                    ensure!(
                        height == self.height(),
                        "Malachite requested an unexpected proposal height"
                    );
                    let (id, part) = self.build_part(round).await?;
                    let _ = reply.send(LocallyProposedValue::new(height, round, id));
                    self.publish(channels, id, part).await?;
                }
                AppMsg::ReceivedProposalPart { part, reply, .. } => {
                    let value = match (part.sequence, part.content) {
                        (0, StreamContent::Data(part)) => self.receive_part(part, channels).await?,
                        _ => None,
                    };
                    let _ = reply.send(value);
                }
                AppMsg::RestreamProposal {
                    height, value_id, ..
                } => {
                    if let Some(part) = self.backend.store().part(height.0, value_id)? {
                        self.publish(channels, value_id, part).await?;
                    }
                }
                AppMsg::Decided {
                    certificate,
                    extensions,
                    reply,
                } => {
                    let certificate = ExtendedCertificate::from_commit_certificate_and_extensions(
                        certificate,
                        extensions,
                    );
                    if let Some(started) = round_started.take() {
                        tracing::debug!(target: "xian_malachite::perf", height = %certificate.height,
                            round = %self.round, proposal_round = %certificate.round,
                            elapsed_ms = started.elapsed().as_secs_f64() * 1000.0, "consensus round decided");
                    }
                    self.decide(certificate).await?;
                    let _ = reply.send(());
                }
                AppMsg::Finalized {
                    certificate,
                    extensions,
                    reply,
                    ..
                } => {
                    let certificate = ExtendedCertificate::from_commit_certificate_and_extensions(
                        certificate,
                        extensions,
                    );
                    self.finalize(certificate)?;
                    let _ = reply.send(self.params());
                }
                AppMsg::GetHistoryMinHeight { reply } => {
                    let _ = reply.send(Height(1));
                }
                AppMsg::GetDecidedValues { range, reply } => {
                    let _ = reply.send(self.read_decisions(range.start().0, range.end().0)?);
                }
                AppMsg::ProcessSyncedValue {
                    height,
                    round,
                    proposer,
                    value_bytes,
                    certificate_value_id,
                    reply,
                } => {
                    let verdict = self
                        .synced(height, round, proposer, value_bytes, certificate_value_id)
                        .await?;
                    let _ = reply.send(verdict);
                }
                AppMsg::ExtendVote { reply, .. } => {
                    let _ = reply.send(None);
                }
                AppMsg::VerifyVoteExtensions {
                    extensions, reply, ..
                } => {
                    let _ = reply.send(
                        extensions
                            .into_iter()
                            .map(|(address, _)| {
                                (address, Err(VoteExtensionError::InvalidVoteExtension))
                            })
                            .collect(),
                    );
                }
            }
        }
        bail!("Malachite consensus channel closed")
    }

    fn recover_round(
        &self,
        round: Round,
        channels: &Channels<XianContext>,
    ) -> Result<Vec<ProposedValue<XianContext>>> {
        let mut snapshot = channels.value_admission.snapshot();
        let mut proposals = Vec::new();
        for (id, (stored_round, validity)) in &self.checked {
            if *stored_round != round || !snapshot.admit(self.height(), round, id) {
                continue;
            }
            if let Some(part) = self.backend.store().part(self.height().0, *id)? {
                proposals.push(proposed(&part, *id, *validity));
            }
        }
        Ok(proposals)
    }

    async fn build_part(&mut self, round: Round) -> Result<(BlockId, ProposalPart)> {
        let height = self.height();
        let round_number = round.as_u32().context("missing proposal round")?;
        if let Some(existing) = self.backend.store().local_part(height.0, round_number)? {
            return Ok(existing);
        }
        let max_bytes = self.backend.genesis_data().block_bytes;
        let txs = self
            .backend
            .candidates(max_bytes.saturating_mul(2))
            .into_iter()
            .map(|tx| tx.to_vec())
            .collect();
        let now: u64 = SystemTime::now()
            .duration_since(UNIX_EPOCH)?
            .as_nanos()
            .try_into()?;
        let time_nanos = now.clamp(
            self.state.time_nanos.saturating_add(1),
            self.state.time_nanos.saturating_add(MAX_TIME_STEP_NANOS),
        );
        let mut app = self.backend.app().lock().await;
        let response = app
            .prepare_proposal(wire::RequestPrepareProposal {
                max_tx_bytes: max_bytes.try_into()?,
                txs,
                height: height.0.try_into()?,
                time: Some(timestamp(time_nanos)),
                proposer_address: self.address.0.to_vec(),
                ..Default::default()
            })
            .await?;
        let previous_commit = if self.state.height > 0 {
            let extended: ExtendedCertificate = XianCodec.decode(self.state.certificate.clone())?;
            Some(XianCodec.encode(&extended.trim_vote_extensions())?.to_vec())
        } else {
            None
        };
        let value = BlockValue {
            height: height.0,
            time_nanos,
            proposer: self.address,
            previous_app_hash: self.state.app_hash.clone(),
            txs: response.txs,
            previous_commit,
        };
        let commit = self.block_commit();
        let votes = commit.check(&value).await?;
        let block = value.encode()?;
        let id = BlockId::from_block_bytes(&block);
        ensure!(
            commit.process(&mut app, &value, id, votes).await?,
            "application rejected its own prepared proposal"
        );
        drop(app);
        let part = self
            .signer
            .sign_part(height, round, Round::Nil, self.address, block)?;
        block_in_place(|| {
            self.backend
                .store()
                .save_part(&part, id, Some(round_number))
        })?;
        self.checked.insert(id, (round, Validity::Valid));
        Ok((id, part))
    }

    async fn receive_part(
        &mut self,
        part: ProposalPart,
        channels: &Channels<XianContext>,
    ) -> Result<Option<ProposedValue<XianContext>>> {
        let Some(round) = part.round.as_u32() else {
            return Ok(None);
        };
        let current = self.round.as_u32().unwrap_or(0);
        if part.height != self.height()
            || round > current.saturating_add(MAX_FUTURE_ROUND_LOOKAHEAD)
            || part.block.len() > MAX_PROPOSAL_BYTES
            || part.valid_round != Round::Nil
        {
            return Ok(None);
        }
        let proposer =
            XianContext.select_proposer(&self.state.current_validators, part.height, part.round);
        if part.proposer != proposer.address
            || self
                .verifier
                .verify_part(&part, &proposer.public_key)
                .is_err()
        {
            return Ok(None);
        }
        let id = BlockId::from_block_bytes(&part.block);
        if let Some((_, validity)) = self.checked.get(&id) {
            return Ok(Some(proposed(&part, id, *validity)));
        }
        if self.checked.len() >= MAX_TRACKED_VALUES {
            self.checked
                .retain(|_, (_, validity)| *validity == Validity::Valid);
        }
        let mut snapshot = channels.value_admission.snapshot();
        for (id, (round, _)) in &self.checked {
            snapshot.admit(self.height(), *round, id);
        }
        if !snapshot.admit(part.height, part.round, &id) {
            return Ok(None);
        }
        let Ok(value) = BlockValue::decode(&part.block) else {
            return Ok(None);
        };
        if value.proposer != part.proposer {
            return Ok(None);
        }
        let validity = self.validate_value(&value, id).await?;
        if validity == Validity::Valid {
            block_in_place(|| self.backend.store().save_part(&part, id, None))?;
        }
        self.checked.insert(id, (part.round, validity));
        Ok(Some(proposed(&part, id, validity)))
    }

    async fn validate_value(&self, value: &BlockValue, id: BlockId) -> Result<Validity> {
        let commit = self.block_commit();
        let votes = match commit.check(value).await {
            Ok(votes) => votes,
            Err(error) => {
                tracing::debug!(%error, "rejected proposed block fields");
                return Ok(Validity::Invalid);
            }
        };
        let valid = commit
            .process(&mut *self.backend.app().lock().await, value, id, votes)
            .await?;
        Ok(if valid {
            Validity::Valid
        } else {
            Validity::Invalid
        })
    }

    async fn synced(
        &self,
        height: Height,
        round: Round,
        proposer: Address,
        bytes: Bytes,
        id: BlockId,
    ) -> Result<SyncedValueOutcome<XianContext>> {
        if height != self.height() {
            return Ok(SyncedValueOutcome::LocalTransientError);
        }
        if bytes.len() > MAX_PROPOSAL_BYTES || BlockId::from_block_bytes(&bytes) != id {
            return Ok(SyncedValueOutcome::PeerFault);
        }
        let Ok(value) = BlockValue::decode(&bytes) else {
            return Ok(SyncedValueOutcome::PeerFault);
        };
        let validity = self.validate_value(&value, id).await?;
        if validity == Validity::Valid {
            block_in_place(|| self.backend.store().save_synced(height.0, id, &bytes))?;
            self.backend.set_catching_up(true);
        }
        Ok(SyncedValueOutcome::Verdict(ProposedValue {
            height,
            round,
            valid_round: Round::Nil,
            proposer,
            value: id,
            validity,
        }))
    }

    async fn decide(&mut self, certificate: ExtendedCertificate) -> Result<()> {
        ensure!(
            certificate.height == self.height(),
            "Malachite decided an unexpected height"
        );
        let id = certificate.value_id;
        let store = self.backend.store();
        let (bytes, synced) = match store.part(certificate.height.0, id)? {
            Some(part) => (part.block, false),
            None => (
                store
                    .synced(certificate.height.0, id)?
                    .context("missing validated block for decision")?,
                true,
            ),
        };
        ensure!(
            BlockId::from_block_bytes(&bytes) == id,
            "stored decision value does not match certificate"
        );
        let value = BlockValue::decode(&bytes)?;
        let mut app = self.backend.app().lock().await;
        let mut commit = self.block_commit();
        let next = commit.persist(&mut app, certificate, bytes, &value).await?;
        self.backend.finish_block(&value.txs);
        self.backend.recheck(&mut app).await?;
        self.backend.set_catching_up(synced);
        self.state = next;
        self.checked.clear();
        Ok(())
    }

    fn finalize(&mut self, certificate: ExtendedCertificate) -> Result<()> {
        ensure!(
            certificate.height.0 == self.state.height
                && Some(certificate.value_id.0) == self.state.hash,
            "Malachite finalized a different block than the Rust store"
        );
        let encoded = XianCodec.encode(&certificate)?;
        if encoded != self.state.certificate {
            self.state.certificate = encoded;
            block_in_place(|| self.backend.store().save_state(&self.state))?;
        }
        tracing::debug!(height = self.state.height, "finalized Xian block");
        Ok(())
    }

    fn read_decisions(&self, start: u64, end: u64) -> Result<Vec<RawDecidedValue<XianContext>>> {
        self.backend
            .store()
            .range(start..=end, 1)?
            .into_iter()
            .map(|decision| {
                let certificate: ExtendedCertificate = XianCodec.decode(decision.certificate)?;
                Ok(RawDecidedValue::new(decision.value, certificate))
            })
            .collect()
    }

    async fn publish(
        &mut self,
        channels: &Channels<XianContext>,
        id: BlockId,
        part: ProposalPart,
    ) -> Result<()> {
        self.stream_sequence = self.stream_sequence.wrapping_add(1);
        let mut stream = Vec::from(id.0);
        stream.extend_from_slice(&self.stream_sequence.to_be_bytes());
        let stream = StreamId::new(stream.into());
        channels
            .network
            .send(NetworkMsg::PublishProposalPart(StreamMessage::new(
                stream,
                0,
                StreamContent::Data(part),
            )))
            .await?;
        Ok(())
    }
}

fn proposed(part: &ProposalPart, id: BlockId, validity: Validity) -> ProposedValue<XianContext> {
    ProposedValue {
        height: part.height,
        round: part.round,
        valid_round: part.valid_round,
        proposer: part.proposer,
        value: id,
        validity,
    }
}

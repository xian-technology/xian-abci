use std::collections::BTreeMap;
use std::net::SocketAddr;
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
use malachitebft_app_channel::app::types::{Keypair, MisbehaviorEvidence, ProposedValue};
use malachitebft_app_channel::{
    AppMsg, Channels, ConsensusContext, EngineBuilder, NetworkContext, NetworkIdentity, NetworkMsg,
    RequestContext, Signer, SyncContext, WalContext,
};
use malachitebft_core_types::{Context, HeightParams, LinearTimeouts, Round, Validity};
use sha2::{Digest, Sha256};
use tokio::net::TcpListener;
use tokio::sync::{broadcast, watch};
use tokio::task::block_in_place;

use crate::abci::{Application, wire};
use crate::backend::{Backend, MAX_PENDING_BYTES};
use crate::chain::{BlockCommit, ExtendedCertificate, check_live_time, proposal_time, recover};
use crate::config::{Genesis, MAX_TX_BYTES, Settings, timestamp};
use crate::consensus::{
    Address, BlockId, BlockValue, DuplicateVoteEvidence, Height, ProposalPart, SignatureSuite,
    SignerStart, XianCodec, XianContext, XianSigner, XianVerifier,
};
use crate::peer_tls::Transport;
use crate::peer_wait::wait_for_quorum;
use crate::signing_fence::SigningFence;
use crate::store::{ChainState, Reader, Store, StoreIdentity};
use crate::sync_watch::SyncWatch;

const BLOCK_INTERVAL: Duration = Duration::from_secs(1);
/// As long as the first proposal timeout, which a start without peers would waste.
const PEER_WAIT: Duration = Duration::from_secs(3);
const MAX_PROPOSAL_BYTES: usize = crate::config::MAX_BLOCK_BYTES + 512 * 1024;
const MAX_TRACKED_VALUES: usize = 96;

fn wall_clock_nanos() -> Result<u64> {
    Ok(SystemTime::now()
        .duration_since(UNIX_EPOCH)?
        .as_nanos()
        .try_into()?)
}

async fn wait_for_genesis_clock(genesis_time: u64) -> Result<()> {
    loop {
        let remaining = genesis_time.saturating_sub(wall_clock_nanos()?);
        if remaining == 0 {
            return Ok(());
        }
        tokio::time::sleep(Duration::from_nanos(remaining).min(Duration::from_secs(60))).await;
    }
}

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
    let retention = settings.retention.keep_blocks(settings.has_validator())?;
    let genesis = Genesis::read(&settings.genesis_path)?;
    let keys = settings.keys(genesis.validators.suite())?;
    let mut transport = settings.transport(&keys, &genesis)?;
    let fence_path = settings.signing_state_path();
    let validator = keys.validator_address();
    let peer = keys.network.public().to_peer_id();
    let address = validator.unwrap_or_else(|| replica_address(&peer.to_bytes()));
    let verifier = XianVerifier::new(genesis.domain);
    let moniker = settings.moniker.unwrap_or_else(|| {
        validator.map_or_else(|| peer.to_string(), |address| hex::encode(address.0))
    });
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

    let rpc_listener = listen("rpc_addr", settings.rpc_addr).await?;
    let metrics_listener = match settings.metrics_addr {
        Some(addr) => Some(listen("metrics_addr", addr).await?),
        None => None,
    };
    let mempool_listener = listen("mempool_addr", settings.mempool_addr).await?;
    let store = Store::open(&settings.data_dir)?;
    let wal = settings.data_dir.join("consensus.wal");
    let binding = match validator {
        None => StoreIdentity::Replica,
        Some(address) if fence_path.is_some() => StoreIdentity::LocalSigner(address),
        Some(address) => StoreIdentity::RemoteSigner(address),
    };
    let started = store.bind_identity(&peer.to_bytes(), binding, &wal)?;
    if started {
        crate::wal::drop_unwritten_tail(&wal).context("checking the end of the consensus WAL")?;
    }
    let signing_fence = fence_path
        .zip(validator)
        .map(|(path, address)| {
            SigningFence::open(&path, genesis.domain, address, &peer.to_bytes(), started)
        })
        .transpose()?;
    let mut app = Application::connect(&settings.abci_addr).await?;
    let state = recover(&mut app, &store, &genesis, &verifier).await?;
    for validators in state
        .last_validators
        .iter()
        .chain([&state.current_validators, &state.next_validators])
    {
        transport.enforce(validators)?;
    }
    libp2p_noise::xian::install_consensus(transport.consensus.clone())?;
    let signer = if let Some(remote) = settings.remote_signer {
        let public_key = keys
            .validator_public
            .context("remote signer requires its public key")?;
        let start = if started {
            SignerStart::WalRestart
        } else if crate::snapshot::verify_signer_checkpoint(
            &settings.data_dir,
            &genesis,
            &store,
            &state,
        )
        .await?
        {
            SignerStart::CertifiedCheckpoint
        } else {
            SignerStart::First
        };
        Some(
            XianSigner::connect_remote(
                &remote.socket,
                genesis.domain,
                public_key,
                peer.to_bytes(),
                state.height,
                start,
            )
            .await?,
        )
    } else if let Some((fence, key)) = signing_fence.zip(keys.validator) {
        fence.check_start(state.height, started)?;
        Some(XianSigner::with_fence(genesis.domain, key, Arc::new(fence)))
    } else {
        None
    };
    let identity = network_identity(moniker.clone(), keys.network, signer.as_ref()).await?;
    let signer_failure = signer.as_ref().and_then(XianSigner::remote_signer_failure);
    let consensus = match &signer {
        Some(signer) => ConsensusContext::new_validator(
            address,
            Box::new(verifier.clone()),
            Box::new(signer.clone()),
        ),
        None => ConsensusContext::new_full_node(address, Box::new(verifier.clone())),
    };
    let sync_watch = SyncWatch::new(state.height);
    let genesis_time = (state.height == 0).then_some(state.time_nanos);
    let (mut channels, mut engine) = EngineBuilder::new(XianContext, config)
        .with_default_wal(WalContext::new(wal, XianCodec))
        .with_default_network(NetworkContext::new(identity, sync_watch.clone()))
        .with_default_consensus(consensus)
        .with_default_sync(SyncContext::new(XianCodec))
        .with_default_request(RequestContext::new(100))
        .build()
        .await
        .map_err(|error| anyhow!("{error:#}"))?;

    let (outbound, _) = broadcast::channel(32);
    let maintenance_reader = app.reader();
    let admission = app.admission().await?;
    let backend = Backend::new(
        app,
        admission,
        store,
        genesis,
        (signer.as_ref(), peer.to_string(), moniker),
        channels.net_requests.clone(),
        outbound.clone(),
    );
    let mut host = Host::new(backend.clone(), state, address, signer, verifier)?;
    let maintenance =
        crate::store::maintain_history(backend.clone(), maintenance_reader, retention);
    let snapshot = backend.clone();
    let admit = backend.clone();
    let gossip = crate::gossip::run(
        mempool_listener,
        settings.mempool_peers,
        crate::gossip::Relay::new(transport.relay.clone(), backend.cache().clone()),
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
    let backend = Arc::new(backend);
    let result = tokio::select! {
        result = host.drive(&mut channels, &mut transport) => result,
        result = crate::rpc::serve(rpc_listener, backend.clone()) => result.map_err(Into::into),
        result = crate::rpc::serve_metrics(metrics_listener, backend.clone()) => result.map_err(Into::into),
        result = maintenance => result,
        result = watch_sync(&sync_watch, &backend, genesis_time) => result,
        result = gossip => result.map_err(Into::into),
        result = &mut engine.handle => result.context("Malachite engine task failed").and_then(|_| Err(anyhow!("Malachite engine stopped"))),
        result = remote_signer_failure(signer_failure) => result,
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

async fn watch_sync(watch: &SyncWatch, backend: &Backend, genesis_time: Option<u64>) -> Result<()> {
    if let Some(time) = genesis_time {
        wait_for_genesis_clock(time).await?;
    }
    watch
        .run(
            || backend.store().published_height(),
            || backend.catching_up(),
        )
        .await;
    Ok(())
}

async fn listen(setting: &str, addr: SocketAddr) -> Result<TcpListener> {
    TcpListener::bind(addr)
        .await
        .with_context(|| format!("listening on {setting} {addr}"))
}

async fn remote_signer_failure(failure: Option<watch::Receiver<bool>>) -> Result<()> {
    let Some(mut failure) = failure else {
        return std::future::pending().await;
    };
    let _ = failure.wait_for(|&failed| failed).await?;
    bail!("validator lost its remote signer session");
}

fn replica_address(peer: &[u8]) -> Address {
    let mut hash = Sha256::new();
    hash.update(b"xian-malachite/replica-address/v1\0");
    hash.update(peer);
    let mut address = [0; 20];
    address.copy_from_slice(&hash.finalize()[..20]);
    Address(address)
}

async fn network_identity(
    moniker: String,
    keypair: Keypair,
    validator: Option<&XianSigner>,
) -> Result<NetworkIdentity> {
    // Malachite 0.9 caps validator network proofs at 1024 bytes. ML-DSA-65
    // validators join the same authenticated peer network without that proof.
    let Some(signer) =
        validator.filter(|signer| signer.public_key().suite() == SignatureSuite::Ed25519)
    else {
        return Ok(NetworkIdentity::new(moniker, keypair, None));
    };
    let public = signer.public_key();
    let peer = keypair.public().to_peer_id();
    let proof = signer
        .sign_validator_proof(public.as_bytes().to_vec(), peer.to_bytes())
        .await?;
    Ok(NetworkIdentity::new_validator(
        moniker,
        keypair,
        Address::from_public_key(public).to_string(),
        XianCodec.encode(&proof)?,
    ))
}

struct Host {
    backend: Backend,
    state: ChainState,
    address: Address,
    signer: Option<XianSigner>,
    verifier: XianVerifier,
    round: Round,
    checked: BTreeMap<BlockId, (Round, Validity)>,
    attempted_compact: bool,
    stream_sequence: u64,
}

impl Host {
    fn new(
        backend: Backend,
        state: ChainState,
        address: Address,
        signer: Option<XianSigner>,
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
            attempted_compact: false,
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
            self.backend.genesis_data(),
        )
    }

    async fn drive(
        &mut self,
        channels: &mut Channels<XianContext>,
        transport: &mut Transport,
    ) -> Result<()> {
        let mut round_started = None;
        while let Some(message) = channels.consensus.recv().await {
            match message {
                AppMsg::ConsensusReady { reply } => {
                    if self.state.height == 0 {
                        wait_for_genesis_clock(self.state.time_nanos).await?;
                    }
                    block_in_place(|| self.backend.store().mark_started())?;
                    wait_for_quorum(&channels.net_requests, PEER_WAIT).await;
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
                    let Some(mut part) = part else {
                        continue;
                    };
                    // Re-streams and subsequent rounds always have the canonical full value.
                    if round == Round::ZERO
                        && let Some(data) = self.backend.cache().compact(&part.block, id)
                    {
                        tracing::debug!(target:"xian_malachite::perf",full=part.block.len(),compact=data.len(),"compact proposal");
                        part.block = data;
                    }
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
                    self.decide(certificate, transport).await?;
                    let _ = reply.send(());
                }
                AppMsg::Finalized {
                    certificate,
                    extensions,
                    evidence,
                    reply,
                } => {
                    let certificate = ExtendedCertificate::from_commit_certificate_and_extensions(
                        certificate,
                        extensions,
                    );
                    self.finalize(certificate, &evidence)?;
                    let _ = reply.send(self.params());
                }
                AppMsg::GetHistoryMinHeight { reply } => {
                    let _ = reply.send(Height(self.backend.store().history_floor()?));
                }
                AppMsg::GetDecidedValues { range, reply } => {
                    let store = self.backend.store();
                    let _ = reply.send(decided_values(store, range.start().0, range.end().0));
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

    /// Without a part the node abstains from its proposal.
    async fn build_part(&mut self, round: Round) -> Result<(BlockId, Option<ProposalPart>)> {
        let signer = self
            .signer
            .as_ref()
            .context("replica cannot propose a block")?;
        let round_number = round.as_u32().context("missing proposal round")?;
        let height = self.height();
        if let Some((id, part)) = self.backend.store().local_part(height.0, round_number)? {
            return Ok((id, Some(part)));
        }
        let (id, part) = sign_local_part(
            self.backend.store(),
            signer,
            height,
            round_number,
            self.address,
            self.prepare_block(),
        )
        .await?;
        if let Some(part) = &part {
            block_in_place(|| self.backend.store().save_part(part, id, Some(round_number)))?;
            self.checked.insert(id, (round, Validity::Valid));
        } else {
            // Only this validator can sign a part for its own round.
            ensure!(
                self.checked.values().all(|(checked, _)| *checked != round),
                "another node proposes with the key of this validator"
            );
        }
        Ok((id, part))
    }

    async fn prepare_block(&self) -> Result<(BlockId, Bytes)> {
        let height = self.height();
        let max_bytes = self.backend.genesis_data().block_bytes;
        let (candidates, hold) = self.backend.proposal(max_bytes.saturating_mul(2));
        let txs = candidates.into_iter().map(|tx| tx.to_vec()).collect();
        let time_nanos = proposal_time(self.state.time_nanos, wall_clock_nanos()?)?;
        let response = self
            .backend
            .app("prepare_proposal")
            .await
            .prepare_proposal(wire::RequestPrepareProposal {
                max_tx_bytes: max_bytes.try_into()?,
                txs,
                height: height.0.try_into()?,
                time: Some(timestamp(time_nanos)),
                proposer_address: self.address.0.to_vec(),
                hold,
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
            evidence: self
                .backend
                .store()
                .pending_evidence(self.backend.genesis_data().evidence_bytes)?,
        };
        let commit = self.block_commit();
        let votes = commit.check(&value).await?;
        let block = value.encode()?;
        let id = BlockId::from_block_bytes(&block);
        ensure!(
            commit
                .process(
                    &mut *self.backend.app("process_proposal").await,
                    &value,
                    id,
                    votes
                )
                .await?,
            "application rejected its own prepared proposal"
        );
        Ok((id, block))
    }

    async fn receive_part(
        &mut self,
        mut part: ProposalPart,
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
        let id = crate::compact::identifier(&part.block);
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
        if crate::compact::is_compact(&part.block) {
            // The signature authenticates the canonical ID, not the transport
            // hints. Never spend another repair window on a replay at this height.
            if round != 0 || self.attempted_compact {
                return Ok(None);
            }
            self.attempted_compact = true;
            let Some(full) = self
                .backend
                .cache()
                .expand(&part.block, id, self.backend.genesis_data().block_bytes)
                .await
            else {
                tracing::debug!(target:"xian_malachite::perf",%id,"compact proposal unavailable");
                return Ok(None);
            };
            if full.len() > MAX_PROPOSAL_BYTES {
                return Ok(None);
            }
            part.block = full;
        }
        let Ok(value) = BlockValue::decode(&part.block) else {
            return Ok(None);
        };
        if value.proposer != part.proposer {
            return Ok(None);
        }
        // This is a live voting rule. A value that is early by this node's
        // clock may be received again. Do not cache a time-based rejection.
        if check_live_time(self.state.time_nanos, value.time_nanos, wall_clock_nanos()?).is_err() {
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
            .process(
                &mut *self.backend.app("process_proposal").await,
                value,
                id,
                votes,
            )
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
            self.backend.update_progress(&self.state, true);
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

    async fn decide(
        &mut self,
        certificate: ExtendedCertificate,
        transport: &mut Transport,
    ) -> Result<()> {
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
        // The parent is fixed for this decision. Check the certificate and
        // evidence and build the request before taking the consensus lock.
        let mut commit = self.block_commit();
        let request = commit.finalize_request(&value, id).await?;
        let mut app = self.backend.app("decide").await;
        let decision = commit
            .prepare_decision(&mut app, certificate, bytes, &value, request)
            .await?;
        // Drain the last parent-state check before the committed head changes.
        let admission = self.backend.pause_admission().await;
        let (next, indexed) = commit.commit_decision(&mut app, &decision, &value).await?;
        if next.next_validators != self.state.next_validators {
            transport.enforce(&next.next_validators)?;
        }
        self.backend.finish_block(&value.txs, indexed);
        self.backend.recheck(&mut app, &next).await?;
        drop(admission);
        drop(app);
        self.backend.update_progress(&next, synced);
        self.state = next;
        self.checked.clear();
        self.attempted_compact = false;
        Ok(())
    }

    fn finalize(
        &mut self,
        certificate: ExtendedCertificate,
        evidence: &MisbehaviorEvidence<XianContext>,
    ) -> Result<()> {
        ensure!(
            certificate.height.0 == self.state.height
                && Some(certificate.value_id.0) == self.state.hash,
            "Malachite finalized a different block than the Rust store"
        );
        if self.backend.genesis_data().evidence_bytes > 0 {
            let proofs = DuplicateVoteEvidence::from_observations(evidence)?;
            block_in_place(|| self.backend.store().record_evidence(&proofs))?;
        }
        let encoded = XianCodec.encode(&certificate)?;
        if encoded != self.state.certificate {
            self.state.certificate = encoded;
            block_in_place(|| self.backend.store().save_state(&self.state))?;
        }
        tracing::debug!(height = self.state.height, "finalized Xian block");
        Ok(())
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

/// The decided value at `start` for a syncing peer. A block this node cannot
/// read intact (the store logs why) is not served; the peer asks another node.
fn decided_values(store: &Store, start: u64, end: u64) -> Vec<RawDecidedValue<XianContext>> {
    // Check the returned range itself. A separate floor lookup would race a
    // concurrent retention pass and could skip the requested block.
    let read = || -> Result<Vec<_>> {
        store
            .range(start..=end, 1)?
            .into_iter()
            .filter(|decision| decision.height == start)
            .map(|decision| {
                let certificate: ExtendedCertificate = XianCodec.decode(decision.certificate)?;
                Ok(RawDecidedValue::new(decision.value, certificate))
            })
            .collect()
    };
    Reader::Sync.observe(read()).unwrap_or_else(|error| {
        tracing::error!(
            height = start,
            error = format!("{error:#}"),
            "not serving a decided block to a syncing peer"
        );
        Vec::new()
    })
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

async fn sign_local_part(
    store: &Store,
    signer: &XianSigner,
    height: Height,
    round: u32,
    proposer: Address,
    prepare: impl Future<Output = Result<(BlockId, Bytes)>>,
) -> Result<(BlockId, Option<ProposalPart>)> {
    // The signer can commit its watermark before we receive its reply. Keep
    // the exact validated bytes so a restart never proposes a different clock,
    // transaction list or evidence for the same signing slot.
    let (id, block) = match store.local_draft(height.0, round)? {
        Some(block) => (BlockId::from_block_bytes(&block), block),
        None => {
            let prepared = prepare.await?;
            block_in_place(|| store.stage_local_draft(height.0, round, &prepared.1))?;
            prepared
        }
    };
    let round = Round::new(round);
    let signed = signer.sign_part(height, round, Round::Nil, proposer, block);
    let part = match signed.await {
        Ok(part) => Some(part),
        // The engine abstains in the same way when a vote is refused. A block
        // that took longer than its round is refused, because the node has
        // already voted in that round.
        Err(error) => {
            tracing::error!(%height, %round, %error, "failed to sign own block, abstaining");
            None
        }
    };
    Ok((id, part))
}

#[cfg(test)]
mod tests {
    use malachitebft_app_channel::app::types::core::NilOrVal;

    use super::*;
    use crate::consensus::{PrivateKey, Validator, ValidatorSet};

    #[test]
    fn syncing_peers_are_not_served_a_block_that_fails_its_integrity_check() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path()).unwrap();
        let validators = ValidatorSet::new(vec![Validator::new(
            PrivateKey::from([5; 32]).public_key(),
            1,
        )])
        .unwrap();
        let genesis = ChainState {
            domain: [3; 32],
            height: 0,
            time_nanos: 10,
            hash: None,
            app_hash: vec![0; 32],
            earliest: None,
            last_validators: None,
            certificate: Bytes::new(),
            current_validators: validators.clone(),
            next_validators: validators.clone(),
        };
        store.init(&genesis).unwrap();
        let block = crate::store::decided(1, 20, None, vec![b"tx".to_vec()], validators);
        store.stage(&block, &[b"tx".to_vec()]).unwrap();
        store.complete(&genesis, &block, &[]).unwrap();
        let served = decided_values(&store, 1, 1);
        assert_eq!(served.len(), 1);
        assert_eq!(served[0].value_bytes, block.value);

        let mut altered = block;
        altered.value = crate::store::decided(
            1,
            20,
            None,
            vec![b"tx!".to_vec()],
            altered.validators.clone(),
        )
        .value;
        let failures = Reader::Sync.failures();
        store.put_block_row(1, &crate::store::sealed(&altered));
        assert!(decided_values(&store, 1, 1).is_empty());
        assert_eq!(Reader::Sync.failures() - failures, 1);
    }

    #[test]
    fn sync_config_keeps_human_readable_timeout_units() -> Result<()> {
        let mut json = serde_json::to_value(ValueSyncConfig::default())?;
        json["status_update_interval"] = serde_json::json!("250ms");
        json["request_timeout"] = serde_json::json!("1m 2s");
        let sync: ValueSyncConfig = serde_json::from_value(json.clone())?;
        assert_eq!(sync.status_update_interval, Duration::from_millis(250));
        assert_eq!(sync.request_timeout, Duration::from_secs(62));
        let encoded = serde_json::to_value(sync)?;
        assert_eq!(serde_json::from_value::<ValueSyncConfig>(encoded)?, sync);
        json["request_timeout"] = serde_json::json!("invalid");
        assert!(serde_json::from_value::<ValueSyncConfig>(json).is_err());
        Ok(())
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn retries_identical_local_block_when_signer_reply_was_lost() {
        let dir = tempfile::tempdir().unwrap();
        let domain = [9; 32];
        let key = PrivateKey::from([5; 32]);
        let proposer = Address::from_public_key(&key.public_key());
        let open = |started| {
            let store = Store::open(dir.path()).unwrap();
            let fence = SigningFence::open(
                &dir.path().join("signer.redb"),
                domain,
                proposer,
                b"peer",
                started,
            )
            .unwrap();
            (
                store,
                XianSigner::with_fence(domain, key.clone(), Arc::new(fence)),
            )
        };
        let prepare = |time_nanos| async move {
            let bytes = BlockValue {
                height: 1,
                time_nanos,
                proposer,
                previous_app_hash: vec![0; 32],
                txs: vec![],
                previous_commit: None,
                evidence: vec![],
            }
            .encode()?;
            Ok((BlockId::from_block_bytes(&bytes), bytes))
        };
        let first = {
            let (store, signer) = open(false);
            // The signing journal is durable but the host never publishes the signed part.
            sign_local_part(&store, &signer, Height(1), 0, proposer, prepare(10))
                .await
                .unwrap()
        };
        let (store, signer) = open(true);
        assert!(store.local_part(1, 0).unwrap().is_none());
        assert!(store.local_draft(1, 1).unwrap().is_none());
        assert!(store.local_draft(2, 0).unwrap().is_none());
        let retry = sign_local_part(&store, &signer, Height(1), 0, proposer, prepare(20))
            .await
            .unwrap();
        assert_eq!(retry, first);
        let part = retry.1.unwrap();
        store.save_part(&part, retry.0, Some(0)).unwrap();
        assert_eq!(store.local_part(1, 0).unwrap(), Some((retry.0, part)));
        assert!(store.local_draft(1, 0).unwrap().is_none());
        drop((store, signer));

        // This block was ready only after the node had voted in its round.
        let (store, signer) = open(true);
        let vote = XianContext.new_prevote(Height(1), Round::new(4), NilOrVal::Nil, proposer);
        signer.sign_vote(vote).await.unwrap();
        let late = sign_local_part(&store, &signer, Height(1), 4, proposer, prepare(30));
        assert!(late.await.unwrap().1.is_none());
        let next = sign_local_part(&store, &signer, Height(1), 8, proposer, prepare(40));
        assert_eq!(next.await.unwrap().1.unwrap().round, Round::new(8));
    }
}

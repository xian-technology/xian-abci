use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use bytes::Bytes;
use malachitebft_app_channel::NetworkRequest;
use prost::Message;
use serde_json::{Value, json};
use tokio::sync::{Mutex, MutexGuard, Semaphore, broadcast, mpsc, watch};

use crate::abci::{Admission, Application, ReadApplication, wire};
use crate::chain::format_time;
use crate::config::{Genesis, MAX_TX_BYTES, read_validator_updates};
use crate::consensus::{
    BlockValue, MAX_BLOCK_TXS, Validator, ValidatorSet, XianSigner, telemetry::Observer,
};
use crate::gossip::RelayTx;
use crate::mempool::{Insert, NonceSlot, Pool};
use crate::rpc::{
    Block, BlockHeader, ExecutionResult, NodeStatus, RpcBackend, RpcError, SubmissionPermit, Tx,
    TxReceipt,
};
use crate::rpc::{project_block_meta, project_header};
use crate::store::{ChainState, Decision, Reader, Store, TransactionIndex, tx_hash};

pub const MAX_PENDING_BYTES: usize = 64 * 1024 * 1024;
/// What one sender may keep pending once the pool is half full: 1/128 of it.
const SENDER_PENDING_TXS: usize = MAX_BLOCK_TXS / 128;
const SENDER_PENDING_BYTES: usize = MAX_PENDING_BYTES / 128;
const MAX_PENDING_AGE: Duration = Duration::from_secs(300);
/// How long a proposer waits for a nonce that may still be relayed to it
/// before a sender's later transaction may skip it.
const NONCE_GAP_GRACE: Duration = Duration::from_secs(3);
const MAX_PENDING_READS: usize = 64;
const RECHECKS_PER_BLOCK: usize = 16;
const READINESS_TIMEOUT: Duration = Duration::from_secs(2);
const READ_PUBLICATION_TIMEOUT: Duration = Duration::from_millis(500);
const MAX_READY_BLOCK_AGE: Duration = Duration::from_secs(30);

#[derive(Clone)]
pub struct Backend(Arc<Inner>);

/// One outstanding application request per relayed wire hash. The frame
/// permits bound this set, and dropping a cancelled future frees the claim.
#[derive(Default)]
struct Inflight(std::sync::Mutex<std::collections::HashSet<[u8; 32]>>);

struct Claim<'a> {
    inflight: &'a Inflight,
    hash: [u8; 32],
}

impl Inflight {
    fn claim(&self, hash: [u8; 32]) -> Option<Claim<'_>> {
        let inserted = self.0.lock().expect("relay claims").insert(hash);
        inserted.then(|| Claim {
            inflight: self,
            hash,
        })
    }
}

impl Drop for Claim<'_> {
    fn drop(&mut self) {
        self.inflight
            .0
            .lock()
            .expect("relay claims")
            .remove(&self.hash);
    }
}

struct Inner {
    relays: Inflight,
    cache: crate::compact::Cache,
    app: Mutex<Application>,
    admission: Mutex<Admission>,
    reader: ReadApplication,
    pub store: Store,
    pub genesis: Genesis,
    pub pool: RwLock<Pool>,
    signer: Option<Observer>,
    node_id: String,
    moniker: String,
    network: mpsc::Sender<NetworkRequest>,
    outbound: broadcast::Sender<RelayTx>,
    read_slots: Arc<Semaphore>,
    catching_up: AtomicBool,
    protocol: crate::protocol::Cache,
}

impl Backend {
    pub fn new(
        app: Application,
        admission: Admission,
        store: Store,
        genesis: Genesis,
        identity: (Option<&XianSigner>, String, String),
        network: mpsc::Sender<NetworkRequest>,
        outbound: broadcast::Sender<RelayTx>,
    ) -> Self {
        let (signer, node_id, moniker) = identity;
        Self(Arc::new(Inner {
            relays: Inflight::default(),
            cache: Default::default(),
            reader: app.reader(),
            app: Mutex::new(app),
            admission: Mutex::new(admission),
            store,
            genesis,
            signer: signer.map(XianSigner::observer),
            node_id,
            moniker,
            network,
            outbound,
            pool: RwLock::new(
                Pool::new(MAX_BLOCK_TXS, MAX_PENDING_BYTES, MAX_PENDING_AGE)
                    .limit_senders(SENDER_PENDING_TXS, SENDER_PENDING_BYTES),
            ),
            read_slots: Arc::new(Semaphore::new(MAX_PENDING_READS)),
            catching_up: AtomicBool::new(true),
            protocol: Default::default(),
        }))
    }

    pub fn cache(&self) -> &crate::compact::Cache {
        &self.0.cache
    }

    pub fn genesis_data(&self) -> &Genesis {
        &self.0.genesis
    }

    pub fn store(&self) -> &Store {
        &self.0.store
    }

    pub async fn app(&self, operation: &'static str) -> MutexGuard<'_, Application> {
        let started = Instant::now();
        let app = self.0.app.lock().await;
        tracing::trace!(operation, elapsed = ?started.elapsed(), "application lock wait");
        app
    }

    /// The consensus task holds this guard through publication and recheck.
    /// Admission never needs the consensus stream or its lock.
    pub async fn pause_admission(&self) -> MutexGuard<'_, Admission> {
        self.0.admission.lock().await
    }

    async fn ensure_read_published(&self, application_height: i64) -> Result<(), RpcError> {
        let application_height = u64::try_from(application_height).map_err(internal)?;
        if application_height <= self.0.store.published_height() {
            return Ok(());
        }
        wait_for_read_publication(
            self.0.store.committed_heights(),
            application_height,
            READ_PUBLICATION_TIMEOUT,
        )
        .await
    }

    pub fn update_progress(&self, state: &ChainState, catching_up: bool) {
        if let Some(signer) = &self.0.signer {
            signer.update(state.height, &state.current_validators, catching_up);
        }
        self.0.catching_up.store(catching_up, Ordering::Relaxed);
    }

    pub fn catching_up(&self) -> bool {
        self.0.catching_up.load(Ordering::Relaxed)
    }

    pub fn candidates(&self, max_bytes: usize) -> Vec<Bytes> {
        let mut pool = self.0.pool.write().expect("mempool lock");
        pool.expire(Instant::now());
        pool.candidates(max_bytes)
    }

    /// See `Pool::proposal`.
    pub fn proposal(&self, max_bytes: usize) -> (Vec<Bytes>, Vec<bool>) {
        let mut pool = self.0.pool.write().expect("mempool lock");
        let now = Instant::now();
        pool.expire(now);
        pool.proposal(max_bytes, now, NONCE_GAP_GRACE)
    }

    pub fn finish_block(&self, txs: &[Vec<u8>], index: TransactionIndex) {
        let mut pool = self.0.pool.write().expect("mempool lock");
        pool.remove_committed(txs, index);
        pool.expire(Instant::now());
    }

    pub async fn recheck(&self, app: &mut Application, state: &ChainState) -> Result<()> {
        let candidates = self
            .0
            .pool
            .write()
            .expect("mempool lock")
            .recheck_candidates(RECHECKS_PER_BLOCK);
        if candidates.is_empty() {
            return Ok(());
        }
        let results = app
            .recheck_batch(wire::RecheckBatch {
                checkpoint: Some(wire::Checkpoint {
                    height: state.height,
                    app_hash: state.app_hash.clone(),
                }),
                transactions: candidates
                    .iter()
                    .map(|transaction| transaction.to_vec())
                    .collect(),
            })
            .await?;
        ensure!(
            results.codes.len() == candidates.len(),
            "application returned the wrong recheck count"
        );
        let mut pool = self.0.pool.write().expect("mempool lock");
        for (tx, code) in candidates.iter().zip(results.codes) {
            if code != 0 {
                pool.remove(tx);
            }
        }
        Ok(())
    }

    pub async fn admit_peer(&self, tx: RelayTx) {
        let hash = tx_hash(&tx.raw);
        let Some(_claim) = self.0.relays.claim(hash) else {
            return;
        };
        {
            let mut pool = self.0.pool.write().expect("mempool lock");
            pool.expire(Instant::now());
            if pool.contains(&tx.raw) || pool.recently_committed(&hash) {
                return;
            }
        }
        // The relay's inbound frame permit bounds outstanding work. The
        // later check under the admission lock covers concurrent inserts.
        if let Err(error) = self.check_and_enqueue(tx, Some(hash)).await {
            tracing::warn!(%error, "relay transaction admission failed");
        }
    }

    async fn check_and_enqueue(
        &self,
        tx: RelayTx,
        relay_hash: Option<[u8; 32]>,
    ) -> Result<ExecutionResult> {
        let raw = &tx.raw;
        if raw.is_empty() || raw.len() > MAX_TX_BYTES.min(self.0.genesis.block_bytes) {
            return Ok(reject(
                "transaction exceeds the node size limit or is empty",
            ));
        }
        let started = Instant::now();
        let mut app = self.0.admission.lock().await;
        tracing::trace!(operation = "check_tx", elapsed = ?started.elapsed(), "application lock wait");
        if let Some(refused) = self.refuse_queued(raw, relay_hash) {
            return Ok(refused);
        }
        let info = app
            .check_tx(wire::RequestCheckTx {
                tx: raw.to_vec(),
                r#type: wire::CheckTxType::New as i32,
            })
            .await?;
        let result = ExecutionResult {
            code: info.code,
            log: info.log,
            ..Default::default()
        };
        if result.code != 0 {
            return Ok(result);
        }
        let slot = (!info.sender.is_empty()).then_some(NonceSlot {
            sender: info.sender,
            nonce: info.nonce,
        });
        Ok(match self.enqueue(&mut app, raw, slot).await? {
            Insert::Accepted => {
                self.cache().remember(raw.clone());
                let _ = self.0.outbound.send(tx);
                result
            }
            Insert::Duplicate => result,
            Insert::Conflict(_) => reject(PENDING_NONCE),
            // Clients wait and retry on exactly this text, so a sender above
            // its share gets the same answer.
            Insert::Full => reject("transaction pool is full"),
        })
    }

    fn refuse_queued(&self, raw: &[u8], relay_hash: Option<[u8; 32]>) -> Option<ExecutionResult> {
        let mut pool = self.0.pool.write().expect("mempool lock");
        pool.expire(Instant::now());
        // The block may have committed while this peer waited for ABCI.
        if relay_hash.is_some_and(|hash| pool.recently_committed(&hash)) {
            return Some(reject("transaction already committed"));
        }
        if pool.contains(raw) {
            return Some(reject("tx already exists in mempool"));
        }
        (!pool.can_fit(raw.len())).then(|| reject("transaction pool is full"))
    }

    /// A pending transaction keeps its sender and nonce while it still passes.
    async fn enqueue(
        &self,
        app: &mut Admission,
        raw: &Bytes,
        slot: Option<NonceSlot>,
    ) -> Result<Insert> {
        let insert = |slot| {
            let mut pool = self.0.pool.write().expect("mempool lock");
            pool.insert(raw.clone(), slot, Instant::now())
        };
        let outcome = insert(slot.clone());
        let Insert::Conflict(pending) = &outcome else {
            return Ok(outcome);
        };
        let recheck = wire::RequestCheckTx {
            tx: pending.to_vec(),
            r#type: wire::CheckTxType::Recheck as i32,
        };
        if app.check_tx(recheck).await?.code == 0 {
            return Ok(outcome);
        }
        self.0.pool.write().expect("mempool lock").remove(pending);
        Ok(insert(slot))
    }

    fn header(decision: Decision) -> Result<BlockHeader> {
        Ok(BlockHeader {
            height: decision.height,
            hash: decision.hash,
            app_hash: decision.app_hash,
            time: format_time(decision.time_nanos)?,
        })
    }

    fn decision_at(&self, height: Option<u64>) -> Result<Option<Decision>> {
        let store = &self.0.store;
        let height = match height {
            Some(height) => height,
            None => store.state()?.map_or(0, |state| state.height),
        };
        Reader::Rpc.observe(store.block(height))
    }

    fn indexed_decision(&self, hash: &[u8; 32]) -> Result<Option<(Decision, usize)>> {
        Reader::Rpc.observe(self.0.store.transaction(hash))
    }

    fn validator_view(validator: &Validator) -> Value {
        json!({
            "address": hex::encode_upper(validator.address.0),
            "pub_key": { "type": validator.public_key.suite().genesis_name(), "value": STANDARD.encode(validator.public_key.as_bytes()) },
            "voting_power": validator.power.to_string()
        })
    }

    fn validator_set(&self, height: Option<u64>) -> Result<Option<(u64, ValidatorSet)>> {
        let state = self.0.store.state()?.context("missing initialized chain")?;
        match height {
            Some(height) if height != 0 && height <= state.height => {
                let block = self.decision_at(Some(height))?;
                Ok(block.map(|block| (height, block.validators)))
            }
            Some(height) if height > state.height + 1 => Ok(None),
            _ => Ok(Some((state.height + 1, state.current_validators))),
        }
    }

    fn get_status(&self) -> Result<NodeStatus> {
        let (state, floor) = self.0.store.state_and_floor()?;
        let state = state.context("missing initialized chain")?;
        let earliest = state
            .earliest
            .map(|(nanos, hash, app_hash)| {
                Ok::<_, anyhow::Error>(BlockHeader {
                    height: floor,
                    hash,
                    app_hash,
                    time: format_time(nanos)?,
                })
            })
            .transpose()?;
        let latest = state
            .hash
            .map(|hash| {
                Ok::<_, anyhow::Error>(BlockHeader {
                    height: state.height,
                    hash,
                    app_hash: state.app_hash,
                    time: format_time(state.time_nanos)?,
                })
            })
            .transpose()?;
        let validator_info = self
            .0
            .signer
            .as_ref()
            .and_then(|signer| signer.active(&state.current_validators))
            .map(Self::validator_view);
        let catching_up = self.catching_up();
        let eligible_at = (validator_info.is_some() && !catching_up).then_some(state.height);
        Ok(NodeStatus {
            chain_id: self.0.genesis.chain_id.clone(),
            node_id: self.0.node_id.clone(),
            moniker: self.0.moniker.clone(),
            catching_up,
            earliest,
            latest,
            validator_info,
            signing: self
                .0
                .signer
                .as_ref()
                .map(|signer| signer.status(eligible_at))
                .unwrap_or_default(),
            protocol_info: None,
        })
    }
}

impl RpcBackend for Backend {
    fn committed_heights(&self) -> tokio::sync::watch::Receiver<u64> {
        self.0.store.committed_heights()
    }

    async fn status(&self) -> Result<NodeStatus, RpcError> {
        self.get_status().map_err(internal)
    }

    async fn protocol_info(&self, height: u64) -> Option<crate::protocol::ProtocolInfo> {
        if let Some(info) = self.0.protocol.get(height) {
            return Some(info);
        }
        let _permit = request_slot(&self.0.read_slots).ok()?;
        let request = wire::RequestQuery {
            path: crate::protocol::STATUS_QUERY.into(),
            ..Default::default()
        };
        let reply = tokio::time::timeout(READINESS_TIMEOUT, self.0.reader.query(request))
            .await
            .ok()?
            .ok()?;
        let info = crate::protocol::ProtocolInfo::from_query(reply.code, &reply.info, &reply.value)
            .inspect_err(|error| tracing::debug!(%error, "application protocol status"))
            .ok()?;
        // Keyed by the application's committed height, which leads the
        // published height only between commit and publication.
        self.0
            .protocol
            .put(u64::try_from(reply.height).ok()?, info.clone());
        Some(info)
    }

    async fn readiness(&self) -> Result<Value, RpcError> {
        if self.catching_up() {
            return Err(RpcError::unavailable("consensus is catching up"));
        }
        let _permit = request_slot(&self.0.read_slots)?;
        let app = tokio::time::timeout(READINESS_TIMEOUT, self.0.reader.info())
            .await
            .ok()
            .and_then(Result::ok)
            .ok_or_else(|| RpcError::unavailable("application is unavailable"))?;
        self.ensure_read_published(app.last_block_height).await?;
        let chain = self
            .0
            .store
            .state()
            .map_err(internal)?
            .ok_or_else(|| RpcError::unavailable("consensus has no initialized checkpoint"))?;
        let age_nanos =
            time::OffsetDateTime::now_utc().unix_timestamp_nanos() - i128::from(chain.time_nanos);
        if chain.height == 0 || age_nanos > MAX_READY_BLOCK_AGE.as_nanos() as i128 {
            return Err(RpcError::unavailable(
                "consensus has no recent committed block",
            ));
        }
        if u64::try_from(app.last_block_height).ok() != Some(chain.height)
            || app.last_block_app_hash != chain.app_hash
        {
            return Err(RpcError::unavailable(
                "application is between committed checkpoints",
            ));
        }
        Ok(json!({"height": chain.height.to_string()}))
    }

    async fn genesis(&self) -> Result<Value, RpcError> {
        Ok(self.0.genesis.document.clone())
    }

    async fn abci_info(&self) -> Result<Value, RpcError> {
        let _permit = request_slot(&self.0.read_slots)?;
        let reply = self.0.reader.info().await.map_err(internal)?;
        self.ensure_read_published(reply.last_block_height).await?;
        Ok(json!({
            "data": reply.data,
            "version": reply.version,
            "app_version": reply.app_version.to_string(),
            "last_block_height": reply.last_block_height.to_string(),
            "last_block_app_hash": STANDARD.encode(reply.last_block_app_hash),
        }))
    }

    async fn query(
        &self,
        path: String,
        data: Vec<u8>,
        height: i64,
        prove: bool,
    ) -> Result<Value, RpcError> {
        let _permit = request_slot(&self.0.read_slots)?;
        let started = Instant::now();
        let reply = self
            .0
            .reader
            .query(wire::RequestQuery {
                path,
                data,
                height,
                prove,
            })
            .await
            .map_err(internal)?;
        self.ensure_read_published(reply.height).await?;
        tracing::trace!(elapsed = ?started.elapsed(), "application read");
        Ok(query_response(reply))
    }

    async fn submit(
        &self,
        tx: Vec<u8>,
        permit: SubmissionPermit,
    ) -> Result<ExecutionResult, RpcError> {
        let this = self.clone();
        // Keep the queue slot and finish the ABCI exchange if the client
        // disconnects. Dropping the exchange could leave an unread reply.
        tokio::spawn(async move {
            let _permit = permit;
            this.check_and_enqueue(Bytes::from(tx).into(), None).await
        })
        .await
        .map_err(internal)?
        .map_err(internal)
    }

    async fn block(&self, height: Option<u64>) -> Result<Option<Block>, RpcError> {
        tokio::task::block_in_place(|| self.decision_at(height)?.map(decode_block).transpose())
            .map_err(internal)
    }

    async fn block_meta(&self, height: u64, chain_id: &str) -> Result<Option<Value>, RpcError> {
        tokio::task::block_in_place(|| {
            self.decision_at(Some(height))?
                .as_ref()
                .map(|decision| decode_block_meta(chain_id, decision))
                .transpose()
        })
        .map_err(internal)
    }

    async fn signed_header(&self, height: Option<u64>) -> Result<Option<Value>, RpcError> {
        tokio::task::block_in_place(|| {
            self.decision_at(height)?
                .map(|decision| signed_header(&self.0.genesis.chain_id, decision))
                .transpose()
        })
        .map_err(internal)
    }

    async fn transaction(&self, hash: [u8; 32]) -> Result<Option<Tx>, RpcError> {
        tokio::task::block_in_place(|| -> Result<_> {
            let Some((decision, index)) = self.indexed_decision(&hash)? else {
                return Ok(None);
            };
            let bytes = BlockValue::decode(&decision.value)?
                .txs
                .into_iter()
                .nth(index)
                .filter(|bytes| tx_hash(bytes) == hash)
                .context("transaction index is inconsistent with block")?;
            Ok(Some(Tx {
                height: decision.height,
                index,
                bytes,
                result: indexed_result(decision.response, index)?,
            }))
        })
        .map_err(internal)
    }

    async fn transaction_result(&self, hash: [u8; 32]) -> Result<Option<TxReceipt>, RpcError> {
        tokio::task::block_in_place(|| -> Result<_> {
            let Some((decision, index)) = self.indexed_decision(&hash)? else {
                return Ok(None);
            };
            Ok(Some(TxReceipt {
                height: decision.height,
                result: indexed_result(decision.response, index)?,
            }))
        })
        .map_err(internal)
    }

    async fn validators(
        &self,
        height: Option<u64>,
        page: usize,
        per_page: usize,
    ) -> Result<Value, RpcError> {
        let (height, set) = tokio::task::block_in_place(|| self.validator_set(height))
            .map_err(internal)?
            .ok_or_else(|| {
                let height = height.unwrap_or_default();
                RpcError::backend(format!("validators ({height}) not found"))
            })?;
        let validators: Vec<_> = set
            .validators()
            .iter()
            .skip(page.saturating_sub(1).saturating_mul(per_page))
            .take(per_page)
            .map(Self::validator_view)
            .collect();
        Ok(json!({
            "block_height": height.to_string(), "count": validators.len().to_string(),
            "total": set.validators().len().to_string(), "validators": validators
        }))
    }

    async fn unconfirmed(&self, limit: Option<usize>) -> Result<Value, RpcError> {
        Ok(pending_view(&self.0.pool, limit))
    }

    async fn net_info(&self) -> Result<Value, RpcError> {
        let dump = tokio::time::timeout(
            Duration::from_secs(2),
            NetworkRequest::dump_state(&self.0.network),
        )
        .await
        .map_err(internal)?
        .map_err(internal)?
        .context("network state unavailable")
        .map_err(internal)?;
        let mut connected: Vec<_> = dump.peers.into_iter().collect();
        connected.sort_unstable_by_key(|(id, _)| *id);
        let peers: Vec<_> = connected.into_iter().map(|(id, peer)| {
            use multiaddr::Protocol;

            let remote_host = peer.address.iter().find_map(|part| match part {
                Protocol::Ip4(ip) => Some(ip.to_string()),
                Protocol::Ip6(ip) => Some(ip.to_string()),
                Protocol::Dns(name) | Protocol::Dns4(name) | Protocol::Dns6(name) => {
                    Some(name.into_owned())
                }
                _ => None,
            });
            json!({
                "node_info": {
                    "id": id.to_string(),
                    "moniker": peer.moniker,
                    "network": self.0.genesis.chain_id,
                },
                "is_outbound": peer.connection_direction.map(|direction| direction.as_str() == "outbound"),
                "remote_ip": remote_host,
                "remote_addr": peer.address.to_string(),
            })
        }).collect();

        Ok(json!({
            "listening": true,
            "listeners": [dump.local_node.listen_addr.to_string()],
            "n_peers": peers.len().to_string(),
            "peers": peers,
        }))
    }
}

fn pending_view(pool: &RwLock<Pool>, limit: Option<usize>) -> Value {
    let (total, bytes, payloads) = {
        let mut pool = pool.write().expect("mempool lock");
        pool.expire(Instant::now());
        (
            pool.len(),
            pool.bytes(),
            limit.map(|limit| pool.first(limit)),
        )
    };
    let count = payloads.as_ref().map_or(total, Vec::len);
    let mut result = json!({
        "n_txs": count.to_string(),
        "total": total.to_string(),
        "total_bytes": bytes.to_string(),
    });
    if let Some(payloads) = payloads {
        result["txs"] = json!(
            payloads
                .iter()
                .map(|tx| STANDARD.encode(tx))
                .collect::<Vec<_>>()
        );
    }
    result
}

fn request_slot(slots: &Arc<Semaphore>) -> Result<tokio::sync::OwnedSemaphorePermit, RpcError> {
    slots
        .clone()
        .try_acquire_owned()
        .map_err(|_| RpcError::unavailable("too many pending application requests"))
}

const PENDING_NONCE: &str = "a transaction with this sender and nonce is already pending";

fn reject(log: &str) -> ExecutionResult {
    ExecutionResult {
        code: 1,
        log: log.into(),
        codespace: "mempool".into(),
        ..Default::default()
    }
}

fn internal(error: impl std::fmt::Display) -> RpcError {
    tracing::warn!(%error, "RPC backend request failed");
    RpcError::backend("node backend request failed")
}

fn query_response(reply: wire::ResponseQuery) -> Value {
    // The application marks an empty string as `str` even when its bytes are empty.
    let has_value = !reply.value.is_empty() || reply.info == "str";
    json!({
        "code": reply.code,
        "log": reply.log,
        "info": reply.info,
        "index": reply.index.to_string(),
        "key": STANDARD.encode(reply.key),
        "value": has_value.then(|| STANDARD.encode(&reply.value)),
        "height": reply.height.to_string(),
        "codespace": reply.codespace,
        "proofOps": null
    })
}

fn event(entry: wire::Event) -> Value {
    json!({
        "type": entry.r#type,
        "attributes": entry.attributes.into_iter().map(|attribute| json!({
            "key": attribute.key, "value": attribute.value, "index": attribute.index
        })).collect::<Vec<_>>()
    })
}

fn execution_result(tx: wire::ExecTxResult) -> ExecutionResult {
    ExecutionResult {
        code: tx.code,
        data: tx.data.into(),
        log: tx.log,
        info: tx.info,
        gas_wanted: tx.gas_wanted,
        gas_used: tx.gas_used,
        events: tx.events.into_iter().map(event).collect(),
        codespace: tx.codespace,
    }
}

// Select one nested response from the existing FinalizeBlock wire format. A
// protobuf message and bytes both use length-delimited fields. Holding Bytes
// slices here avoids parsing or copying the other execution results.
#[derive(Message)]
struct FinalizedTxResults {
    #[prost(bytes = "bytes", repeated, tag = "2")]
    transactions: Vec<Bytes>,
}

fn indexed_result(response: Vec<u8>, index: usize) -> Result<ExecutionResult> {
    let response = FinalizedTxResults::decode(Bytes::from(response))?;
    let encoded = response
        .transactions
        .into_iter()
        .nth(index)
        .context("indexed transaction has no execution result")?;
    // Give the selected receipt its own bytes. It can outlive the block.
    let result = wire::ExecTxResult::decode(encoded.as_ref())?;
    Ok(execution_result(result))
}

/// `decision` comes from the store, which has checked that its certificate
/// decides its value.
fn signed_header(chain_id: &str, decision: Decision) -> Result<Value> {
    let value = BlockValue::decode(&decision.value)?;
    Ok(json!({
        "header": project_header(
            chain_id, value.height, &format_time(value.time_nanos)?, decision.previous_hash,
            &value.previous_app_hash, &hex::encode_upper(value.proposer.0),
        ),
        "commit": {
            "height": decision.height.to_string(),
            "block_id": {"hash": hex::encode_upper(decision.hash)},
            "malachite": {"certificate": STANDARD.encode(decision.certificate)},
        },
    }))
}

fn decode_block_meta(chain_id: &str, decision: &Decision) -> Result<Value> {
    let value = BlockValue::decode(&decision.value)?;
    let header = project_header(
        chain_id,
        decision.height,
        &format_time(decision.time_nanos)?,
        decision.previous_hash,
        &value.previous_app_hash,
        &hex::encode_upper(value.proposer.0),
    );
    Ok(project_block_meta(decision.hash, value.txs.len(), header))
}

fn decode_block(decision: Decision) -> Result<Block> {
    let value = BlockValue::decode(&decision.value)?;
    let result = wire::ResponseFinalizeBlock::decode(decision.response.as_slice())?;
    let previous_hash = decision.previous_hash;

    let header = Backend::header(decision)?;
    Ok(Block {
        height: header.height,
        hash: header.hash,
        time: header.time,
        previous_hash,
        previous_app_hash: value.previous_app_hash,
        app_hash: header.app_hash,
        proposer_address: hex::encode_upper(value.proposer.0),
        txs: value.txs,
        evidence: value.evidence,
        events: result.events.into_iter().map(event).collect(),
        tx_results: result
            .tx_results
            .into_iter()
            .map(execution_result)
            .collect(),
        validator_updates: read_validator_updates(&result.validator_updates)?
            .into_iter()
            .map(|entry| {
                json!({"pub_key":{
                "type":entry.public_key.suite().genesis_name(),
                "value":STANDARD.encode(entry.public_key.as_bytes()),
            },"power":entry.power.to_string()})
            })
            .collect(),
    })
}

async fn wait_for_read_publication(
    mut committed_heights: watch::Receiver<u64>,
    application_height: u64,
    deadline: Duration,
) -> Result<(), RpcError> {
    match tokio::time::timeout(
        deadline,
        committed_heights.wait_for(|height| *height >= application_height),
    )
    .await
    {
        Ok(Ok(_)) => Ok(()),
        _ => Err(RpcError::unavailable(
            "application checkpoint publication in progress",
        )),
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::consensus::{BlockId, XianCodec};
    use malachitebft_app_channel::app::types::codec::Codec;

    #[test]
    fn peer_admission_claims_are_exclusive_and_released_on_drop() {
        let inflight = Inflight::default();
        let first = inflight.claim([1; 32]).unwrap();
        assert!(inflight.claim([1; 32]).is_none());
        let _other = inflight.claim([2; 32]).unwrap();
        drop(first);
        assert!(inflight.claim([1; 32]).is_some());
    }

    #[test]
    fn pending_view_preserves_fifo_totals_and_requested_payloads() {
        let now = Instant::now();
        let mut pool = Pool::new(4, 20, MAX_PENDING_AGE);
        for tx in [b"one".as_slice(), b"two", b"three"] {
            assert_eq!(
                pool.insert(Bytes::copy_from_slice(tx), None, now),
                Insert::Accepted
            );
        }
        let pool = RwLock::new(pool);
        assert_eq!(
            pending_view(&pool, Some(1)),
            json!({"n_txs": "1", "total": "3", "total_bytes": "11", "txs": ["b25l"]})
        );
        assert_eq!(
            pending_view(&pool, Some(0)),
            json!({"n_txs": "0", "total": "3", "total_bytes": "11", "txs": []})
        );
        assert_eq!(
            pending_view(&pool, None),
            json!({"n_txs": "3", "total": "3", "total_bytes": "11"})
        );
    }

    /// A backend over a scripted application. Transactions are `<id><nonce>`
    /// from one sender; listed transactions fail their next check.
    pub(crate) async fn scripted_backend(
        invalid: Arc<std::sync::Mutex<Vec<u8>>>,
    ) -> (Backend, broadcast::Receiver<RelayTx>, tempfile::TempDir) {
        use crate::consensus::{PrivateKey, Validator, ValidatorSet, XianSigner};
        use tokio::io::{AsyncReadExt, AsyncWriteExt};

        async fn frame(stream: &mut tokio::net::UnixStream) -> Option<wire::request::Value> {
            let length = stream.read_u8().await.ok()?;
            let mut payload = vec![0; usize::from(length)];
            stream.read_exact(&mut payload).await.ok()?;
            wire::Request::decode(payload.as_slice()).unwrap().value
        }
        async fn reply(stream: &mut tokio::net::UnixStream, value: wire::response::Value) {
            let response = wire::Response { value: Some(value) };
            let encoded = response.encode_length_delimited_to_vec();
            stream.write_all(&encoded).await.unwrap();
        }

        let home = tempfile::tempdir().unwrap();
        let socket = home.path().join("abci.sock");
        let listener = tokio::net::UnixListener::bind(&socket).unwrap();
        tokio::spawn(async move {
            while let Ok((mut stream, _)) = listener.accept().await {
                let invalid = invalid.clone();
                tokio::spawn(async move {
                    while let Some(request) = frame(&mut stream).await {
                        let value = match request {
                            wire::request::Value::Open(open) => wire::response::Value::Open(open),
                            wire::request::Value::CheckTx(check) => {
                                let response = if invalid.lock().unwrap().contains(&check.tx[0]) {
                                    reject("Transaction nonce is invalid")
                                } else {
                                    ExecutionResult::default()
                                };
                                wire::response::Value::CheckTx(wire::ResponseCheckTx {
                                    code: response.code,
                                    log: response.log,
                                    sender: "alice".into(),
                                    nonce: check.tx[1].into(),
                                })
                            }
                            // The application has always committed height 1.
                            wire::request::Value::Info(_) => {
                                let info = wire::ResponseInfo {
                                    last_block_height: 1,
                                    last_block_app_hash: vec![9; 32],
                                    ..Default::default()
                                };
                                wire::response::Value::Info(wire::ApplicationInfo {
                                    info: Some(info),
                                    ..Default::default()
                                })
                            }
                            other => panic!("unexpected application frame: {other:?}"),
                        };
                        reply(&mut stream, value).await;
                    }
                });
            }
        });
        let application = Application::connect(&socket).await.unwrap();
        let admission = application.admission().await.unwrap();
        let signer = XianSigner::new([0; 32], PrivateKey::from([5; 32]));
        let genesis = Genesis {
            document: json!({"chain_id": "test"}),
            chain_id: "test".into(),
            time_nanos: 1,
            domain: [0; 32],
            expected_app_hash: [0; 32],
            validators: ValidatorSet::new(vec![Validator::new(signer.public_key().clone(), 1)])
                .unwrap(),
            block_bytes: 4096,
            evidence_bytes: 4096,
        };
        let (network, _requests) = mpsc::channel(1);
        let (outbound, relayed) = broadcast::channel(8);
        let backend = Backend::new(
            application,
            admission,
            Store::open(home.path()).unwrap(),
            genesis,
            (Some(&signer), "peer".into(), "test".into()),
            network,
            outbound,
        );
        (backend, relayed, home)
    }

    #[tokio::test]
    async fn a_pending_sender_nonce_refuses_a_different_transaction_until_it_is_invalid() {
        let invalid = Arc::new(std::sync::Mutex::new(Vec::new()));
        let (backend, mut relayed, _home) = scripted_backend(invalid.clone()).await;
        let [first, second, next] = [b"a\x05", b"b\x05", b"c\x06"].map(|tx| Bytes::from_static(tx));
        let submit = |tx: &Bytes| backend.check_and_enqueue(tx.clone().into(), None);

        assert_eq!(submit(&first).await.unwrap().code, 0);
        let refused = submit(&second).await.unwrap();
        assert_eq!(refused, reject(PENDING_NONCE));
        // A peer's conflicting variant is neither kept nor relayed onward.
        backend.admit_peer(second.clone().into()).await;
        assert_eq!(submit(&next).await.unwrap().code, 0);
        let pending = |backend: &Backend| backend.0.pool.read().unwrap().first(8);
        assert_eq!(pending(&backend), [first.clone(), next.clone()]);
        assert_eq!(relayed.try_recv().unwrap().raw, first);
        assert_eq!(relayed.try_recv().unwrap().raw, next);

        // A pending transaction that no longer passes gives up its nonce.
        invalid.lock().unwrap().push(b'a');
        assert_eq!(submit(&second).await.unwrap().code, 0);
        assert_eq!(pending(&backend), [next, second.clone()]);
        assert_eq!(relayed.try_recv().unwrap().raw, second);
        assert!(relayed.try_recv().is_err());
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_node_stays_ready_while_it_publishes_a_block() {
        let (backend, _relayed, _home) = scripted_backend(Arc::default()).await;
        let (store, validators) = (&backend.0.store, backend.0.genesis.validators.clone());
        let genesis = genesis_state(&validators);
        store.init(&genesis).unwrap();
        let now = time::OffsetDateTime::now_utc().unix_timestamp_nanos() as u64;
        let mut block = crate::store::decided(1, now, None, Vec::new(), validators);
        block.app_hash = vec![9; 32];
        store.stage(&block, &[]).unwrap();
        backend.update_progress(&genesis, false);
        let publication = async {
            tokio::time::sleep(Duration::from_millis(50)).await;
            store.complete(&genesis, &block, &[]).unwrap();
        };
        let (ready, ()) = tokio::join!(backend.readiness(), publication);
        assert_eq!(ready.unwrap(), json!({"height": "1"}));
    }

    fn genesis_state(validators: &ValidatorSet) -> ChainState {
        ChainState {
            domain: [0; 32],
            height: 0,
            time_nanos: 1,
            hash: None,
            app_hash: vec![0; 32],
            earliest: None,
            last_validators: None,
            certificate: Bytes::new(),
            current_validators: validators.clone(),
            next_validators: validators.clone(),
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn rpc_reads_of_a_corrupted_block_fail_closed_and_count_as_rpc_failures() {
        let (backend, _relayed, _home) = scripted_backend(Arc::default()).await;
        let (store, validators) = (&backend.0.store, backend.0.genesis.validators.clone());
        let genesis = genesis_state(&validators);
        store.init(&genesis).unwrap();
        let txs = [b"tx".to_vec()];
        let mut block = crate::store::decided(1, 20, None, txs.to_vec(), validators);
        block.response = wire::ResponseFinalizeBlock {
            tx_results: vec![wire::ExecTxResult::default()],
            ..Default::default()
        }
        .encode_to_vec();
        store.stage(&block, &txs).unwrap();
        store.complete(&genesis, &block, &[]).unwrap();
        let hash = tx_hash(&txs[0]);
        assert!(backend.transaction(hash).await.unwrap().is_some());

        let failures = Reader::Rpc.failures();
        let mut row = crate::store::sealed(&block);
        *row.last_mut().unwrap() ^= 1;
        store.put_block_row(1, &row);
        assert!(backend.block(Some(1)).await.is_err());
        assert!(backend.transaction(hash).await.is_err());
        assert!(backend.transaction_result(hash).await.is_err());
        assert!(backend.validators(Some(1), 1, 1).await.is_err());
        assert_eq!(Reader::Rpc.failures() - failures, 4);
        // Only integrity failures count: a missing block is not one.
        assert!(backend.block(Some(2)).await.unwrap().is_none());
        let unknown = backend.validators(Some(3), 1, 1).await.unwrap_err();
        assert!(format!("{unknown:?}").contains("validators (3) not found"));
        assert_eq!(Reader::Rpc.failures() - failures, 4);
    }

    fn decision_with_evidence(evidence: Vec<crate::consensus::DuplicateVoteEvidence>) -> Decision {
        let key = crate::consensus::PrivateKey::from_seed(
            crate::consensus::SignatureSuite::Ed25519,
            [4; 32],
        );
        let validator = Validator::new(key.public_key(), 1);
        let value = BlockValue {
            height: 7,
            time_nanos: 100,
            proposer: validator.address,
            previous_app_hash: vec![8; 32],
            txs: vec![vec![2], vec![3]],
            previous_commit: None,
            evidence,
        };
        let roster = ValidatorSet::new(vec![validator]).unwrap();
        Decision {
            height: value.height,
            time_nanos: value.time_nanos,
            hash: [12; 32],
            previous_hash: Some([11; 32]),
            value: value.encode().unwrap(),
            certificate: Bytes::new(),
            validators: roster.clone(),
            upcoming_validators: roster,
            response: wire::ResponseFinalizeBlock::default().encode_to_vec(),
            app_hash: vec![9; 32],
        }
    }

    #[test]
    fn block_metadata_matches_full_projection_without_reading_execution_results() {
        let mut decision = decision_with_evidence(vec![]);
        let valid_response = std::mem::replace(&mut decision.response, vec![0]);
        let metadata = decode_block_meta("testchain", &decision).unwrap();
        decision.response = valid_response;
        assert_eq!(
            metadata,
            decode_block(decision).unwrap().rpc_meta("testchain")
        );
        assert_eq!(metadata["num_txs"], "2");
    }

    #[tokio::test]
    async fn block_rpc_preserves_the_committed_duplicate_votes() {
        use crate::consensus::{
            Address, DuplicateVoteEvidence, Height, PrivateKey, XianContext, XianSigner,
        };
        use malachitebft_app_channel::app::types::SignedConsensusMsg;
        use malachitebft_core_types::{Context as _, NilOrVal, Round};
        use malachitebft_signing::Signer;

        let signer = XianSigner::new([1; 32], PrivateKey::from([4; 32]));
        let address = Address::from_public_key(signer.public_key());
        let mut votes = vec![];
        for value in [NilOrVal::Nil, NilOrVal::Val(BlockId([1; 32]))] {
            let vote = XianContext.new_prevote(Height(6), Round::ZERO, value, address);
            votes.push(signer.sign_vote(vote).await.unwrap().unwrap());
        }
        let proof = DuplicateVoteEvidence::from_votes(&votes[0], &votes[1])
            .unwrap()
            .unwrap();
        let block = decode_block(decision_with_evidence(vec![proof])).unwrap();
        let response = block.rpc_block("testchain");
        let records = response["block"]["evidence"]["evidence"]
            .as_array()
            .unwrap();
        assert_eq!(records.len(), 1);
        assert_eq!(records[0]["type"], "xian/MalachiteDuplicateVoteEvidence");
        let mut expected = votes
            .into_iter()
            .map(|vote| XianCodec.encode(&SignedConsensusMsg::Vote(vote)).unwrap())
            .collect::<Vec<_>>();
        expected.sort();
        for (field, bytes) in ["vote_a", "vote_b"].into_iter().zip(expected) {
            let vote = &records[0]["value"][field];
            assert_eq!(vote["height"], "6");
            assert_eq!(vote["validator_address"], address.to_string());
            assert_eq!(vote["malachite"]["signed_vote"], STANDARD.encode(bytes));
        }
    }

    #[tokio::test]
    async fn reads_wait_for_their_application_checkpoint_to_be_published() {
        let (publication, heights) = watch::channel(18);
        let reply = wait_for_read_publication(heights, 19, READ_PUBLICATION_TIMEOUT);
        tokio::pin!(reply);
        tokio::select! {
            biased;
            result = &mut reply => panic!("unpublished read returned early: {result:?}"),
            () = tokio::task::yield_now() => (),
        }
        publication.send_replace(19);
        reply.await.unwrap();
    }

    #[tokio::test]
    async fn reads_fail_closed_when_the_application_checkpoint_is_never_published() {
        let (_publication, heights) = watch::channel(18);
        assert!(
            wait_for_read_publication(heights, 19, Duration::from_millis(1))
                .await
                .is_err()
        );
    }

    #[test]
    fn query_distinguishes_an_absent_value_from_an_encoded_empty_string() {
        let absent = query_response(wire::ResponseQuery::default());
        assert_eq!(absent["value"], Value::Null);

        let stored_empty = query_response(wire::ResponseQuery {
            info: "str".into(),
            ..Default::default()
        });
        assert_eq!(stored_empty["value"], "");
    }

    #[test]
    fn indexed_receipt_matches_full_finalize_decoding_at_the_same_position() {
        let response = wire::ResponseFinalizeBlock {
            events: vec![wire::Event {
                r#type: "block_event".into(),
                ..Default::default()
            }],
            tx_results: vec![
                wire::ExecTxResult {
                    code: 4,
                    ..Default::default()
                },
                wire::ExecTxResult {
                    data: Bytes::from_static(&[1, 2, 3]),
                    gas_used: 24,
                    ..Default::default()
                },
                wire::ExecTxResult::default(),
            ],
            app_hash: vec![0; 32],
            ..Default::default()
        };
        let encoded = response.encode_to_vec();
        for (index, expected) in response.tx_results.into_iter().enumerate() {
            assert_eq!(
                indexed_result(encoded.clone(), index).unwrap(),
                execution_result(expected)
            );
        }
        assert!(indexed_result(encoded, 3).is_err());
    }
}

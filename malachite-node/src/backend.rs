use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::time::{Duration, Instant};

use anyhow::{Context, Result};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use bytes::Bytes;
use malachitebft_app_channel::NetworkRequest;
use prost::Message;
use serde_json::{Value, json};
use tokio::sync::{Mutex, Semaphore, broadcast, mpsc};

use crate::abci::{Application, tendermint::crypto::public_key::Sum, wire};
use crate::chain::format_time;
use crate::config::{Genesis, MAX_TX_BYTES};
use crate::consensus::{Address, BlockValue, MAX_BLOCK_TXS, Validator, ValidatorSet};
use crate::mempool::{Insert, Pool};
use crate::rpc::{Block, BlockHeader, ExecutionResult, NodeStatus, RpcBackend, RpcError, Tx};
use crate::store::{Decision, Store, tx_hash};

pub const MAX_PENDING_BYTES: usize = 64 * 1024 * 1024;
const MAX_PENDING_AGE: Duration = Duration::from_secs(300);
const MAX_PENDING_ADMISSIONS: usize = 16;
const MAX_PENDING_READS: usize = 64;
const RECHECKS_PER_BLOCK: usize = 16;

#[derive(Clone)]
pub struct Backend(Arc<Inner>);

struct Inner {
    pub app: Mutex<Application>,
    pub store: Store,
    pub genesis: Genesis,
    pub pool: RwLock<Pool>,
    address: Address,
    node_id: String,
    moniker: String,
    network: mpsc::Sender<NetworkRequest>,
    outbound: broadcast::Sender<Bytes>,
    admission_slots: Arc<Semaphore>,
    read_slots: Arc<Semaphore>,
    catching_up: AtomicBool,
}

impl Backend {
    pub fn new(
        app: Application,
        store: Store,
        genesis: Genesis,
        identity: (Address, String, String),
        network: mpsc::Sender<NetworkRequest>,
        outbound: broadcast::Sender<Bytes>,
    ) -> Self {
        let (address, node_id, moniker) = identity;
        Self(Arc::new(Inner {
            app: Mutex::new(app),
            store,
            genesis,
            address,
            node_id,
            moniker,
            network,
            outbound,
            pool: RwLock::new(Pool::new(MAX_BLOCK_TXS, MAX_PENDING_BYTES, MAX_PENDING_AGE)),
            admission_slots: Arc::new(Semaphore::new(MAX_PENDING_ADMISSIONS)),
            read_slots: Arc::new(Semaphore::new(MAX_PENDING_READS)),
            catching_up: AtomicBool::new(true),
        }))
    }

    pub fn genesis_data(&self) -> &Genesis {
        &self.0.genesis
    }

    pub fn store(&self) -> &Store {
        &self.0.store
    }

    pub fn app(&self) -> &Mutex<Application> {
        &self.0.app
    }

    pub fn set_catching_up(&self, catching_up: bool) {
        self.0.catching_up.store(catching_up, Ordering::Relaxed);
    }

    pub fn candidates(&self, max_bytes: usize) -> Vec<Bytes> {
        let mut pool = self.0.pool.write().expect("mempool lock");
        pool.expire(Instant::now());
        pool.candidates(max_bytes)
    }

    pub fn finish_block(&self, txs: &[Vec<u8>]) {
        let mut pool = self.0.pool.write().expect("mempool lock");
        pool.remove_committed(txs);
        pool.expire(Instant::now());
    }

    pub async fn recheck(&self, app: &mut Application) -> Result<()> {
        let candidates = self
            .0
            .pool
            .write()
            .expect("mempool lock")
            .recheck_candidates(RECHECKS_PER_BLOCK);
        let mut stale = Vec::new();
        for tx in candidates {
            let check = app
                .check_tx(wire::RequestCheckTx {
                    tx: tx.to_vec(),
                    r#type: wire::CheckTxType::Recheck as i32,
                })
                .await?;
            if check.code != 0 {
                stale.push(tx);
            }
        }
        let mut pool = self.0.pool.write().expect("mempool lock");
        for tx in stale {
            pool.remove(&tx);
        }
        Ok(())
    }

    pub async fn admit(&self, raw: Bytes) -> Result<ExecutionResult, RpcError> {
        let permit = request_slot(&self.0.admission_slots)?;
        let this = self.clone();
        // Keep ownership of the socket until its full response has been read,
        // even if the client disconnects while CheckTx is running.
        tokio::spawn(async move {
            let _permit = permit;
            this.check_and_enqueue(raw).await
        })
        .await
        .map_err(internal)?
        .map_err(internal)
    }

    pub async fn admit_peer(&self, raw: Bytes) {
        let Ok(permit) = self.0.admission_slots.clone().acquire_owned().await else {
            return;
        };
        let this = self.clone();
        let _ = tokio::spawn(async move {
            let _permit = permit;
            if let Err(error) = this.check_and_enqueue(raw).await {
                tracing::warn!(%error, "relay transaction admission failed");
            }
        })
        .await;
    }

    async fn check_and_enqueue(&self, raw: Bytes) -> Result<ExecutionResult> {
        if raw.is_empty() || raw.len() > MAX_TX_BYTES.min(self.0.genesis.block_bytes) {
            return Ok(reject(
                "transaction exceeds the node size limit or is empty",
            ));
        }
        let mut app = self.0.app.lock().await;
        {
            let mut pool = self.0.pool.write().expect("mempool lock");
            pool.expire(Instant::now());
            if pool.contains(&raw) {
                return Ok(reject("tx already exists in mempool"));
            }
            if !pool.can_fit(raw.len()) {
                return Ok(reject("transaction pool is full"));
            }
        }
        let info = app
            .check_tx(wire::RequestCheckTx {
                tx: raw.to_vec(),
                r#type: wire::CheckTxType::New as i32,
            })
            .await?;
        let mut result = ExecutionResult {
            code: info.code,
            data: info.data,
            log: info.log,
            info: info.info,
            gas_wanted: info.gas_wanted,
            gas_used: info.gas_used,
            events: info.events.into_iter().map(event).collect(),
            codespace: info.codespace,
        };
        if result.code == 0 {
            let outcome = self
                .0
                .pool
                .write()
                .expect("mempool lock")
                .insert(raw.clone(), Instant::now());
            match outcome {
                Insert::Accepted => {
                    let _ = self.0.outbound.send(raw);
                }
                Insert::Duplicate => {}
                Insert::Full => result = reject("transaction pool is full"),
            }
        }
        Ok(result)
    }

    fn header(decision: Decision) -> Result<BlockHeader> {
        Ok(BlockHeader {
            height: decision.height,
            hash: decision.hash,
            app_hash: decision.app_hash,
            time: format_time(decision.time_nanos)?,
        })
    }

    fn validator_view(validator: &Validator) -> Value {
        json!({
            "address": hex::encode_upper(validator.address.0),
            "pub_key": { "type": "tendermint/PubKeyEd25519", "value": STANDARD.encode(validator.public_key.as_bytes()) },
            "voting_power": validator.power.to_string()
        })
    }

    fn validator_set(&self, height: Option<u64>) -> Result<(u64, ValidatorSet)> {
        let state = self.0.store.state()?.context("missing initialized chain")?;
        match height {
            Some(height) if height != 0 && height <= state.height => {
                let block = self
                    .0
                    .store
                    .block(height)?
                    .context("unknown validator height")?;
                Ok((height, block.validators))
            }
            Some(height) if height > state.height + 1 => anyhow::bail!("unknown validator height"),
            _ => Ok((state.height + 1, state.current_validators)),
        }
    }

    fn get_status(&self) -> Result<NodeStatus> {
        let state = self.0.store.state()?.context("missing initialized chain")?;
        let earliest = state
            .earliest
            .map(|(nanos, hash, app_hash)| {
                Ok::<_, anyhow::Error>(BlockHeader {
                    height: 1,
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
        let validator_info = state
            .current_validators
            .validators()
            .iter()
            .find(|entry| entry.address == self.0.address)
            .map(Self::validator_view);
        Ok(NodeStatus {
            chain_id: self.0.genesis.chain_id.clone(),
            node_id: self.0.node_id.clone(),
            moniker: self.0.moniker.clone(),
            catching_up: self.0.catching_up.load(Ordering::Relaxed),
            earliest,
            latest,
            validator_info,
        })
    }
}

impl RpcBackend for Backend {
    async fn status(&self) -> Result<NodeStatus, RpcError> {
        self.get_status().map_err(internal)
    }

    async fn genesis(&self) -> Result<Value, RpcError> {
        Ok(self.0.genesis.document.clone())
    }

    async fn abci_info(&self) -> Result<Value, RpcError> {
        let permit = request_slot(&self.0.read_slots)?;
        let this = self.clone();
        let reply = tokio::spawn(async move {
            let _permit = permit;
            this.0
                .app
                .lock()
                .await
                .info(wire::RequestInfo::default())
                .await
        })
        .await
        .map_err(internal)?
        .map_err(internal)?;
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
        let permit = request_slot(&self.0.read_slots)?;
        let this = self.clone();
        let reply = tokio::spawn(async move {
            let _permit = permit;
            this.0
                .app
                .lock()
                .await
                .query(wire::RequestQuery {
                    path,
                    data,
                    height,
                    prove,
                })
                .await
        })
        .await
        .map_err(internal)?
        .map_err(internal)?;
        Ok(json!({
            "code": reply.code,
            "log": reply.log,
            "info": reply.info,
            "index": reply.index.to_string(),
            "key": STANDARD.encode(reply.key),
            "value": STANDARD.encode(reply.value),
            "height": reply.height.to_string(),
            "codespace": reply.codespace,
            "proofOps": reply.proof_ops.map(|proof| json!({"ops": proof.ops.into_iter().map(|op| json!({
                "type": op.r#type, "key": STANDARD.encode(op.key), "data": STANDARD.encode(op.data)
            })).collect::<Vec<_>>()}))
        }))
    }

    async fn submit(&self, tx: Vec<u8>) -> Result<ExecutionResult, RpcError> {
        self.admit(Bytes::from(tx)).await
    }

    async fn block(&self, height: Option<u64>) -> Result<Option<Block>, RpcError> {
        let store = &self.0.store;
        let height = match height {
            Some(height) => height,
            None => store
                .state()
                .map_err(internal)?
                .map_or(0, |state| state.height),
        };
        store
            .block(height)
            .map_err(internal)?
            .map(decode_block)
            .transpose()
            .map_err(internal)
    }

    async fn transaction(&self, hash: [u8; 32]) -> Result<Option<Tx>, RpcError> {
        let Some((decision, index)) = self.0.store.transaction(&hash).map_err(internal)? else {
            return Ok(None);
        };
        let mut block = decode_block(decision).map_err(internal)?;
        if index >= block.txs.len()
            || index >= block.tx_results.len()
            || tx_hash(&block.txs[index]) != hash
        {
            return Err(RpcError::backend(
                "transaction index is inconsistent with block",
            ));
        }
        Ok(Some(Tx {
            height: block.height,
            index,
            bytes: block.txs.swap_remove(index),
            result: block.tx_results.swap_remove(index),
        }))
    }

    async fn validators(
        &self,
        height: Option<u64>,
        page: usize,
        per_page: usize,
    ) -> Result<Value, RpcError> {
        let (height, set) = self.validator_set(height).map_err(internal)?;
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
        let mut pool = self.0.pool.write().expect("mempool lock");
        pool.expire(Instant::now());
        let transactions = limit.map(|limit| {
            pool.candidates(MAX_PENDING_BYTES)
                .iter()
                .take(limit)
                .map(|tx| STANDARD.encode(tx))
                .collect::<Vec<_>>()
        });
        let count = transactions.as_ref().map_or_else(|| pool.len(), Vec::len);
        let mut result = json!({
            "n_txs": count.to_string(),
            "total": pool.len().to_string(),
            "total_bytes": pool.bytes().to_string(),
        });
        if let Some(transactions) = transactions {
            result["txs"] = json!(transactions);
        }
        Ok(result)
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

fn request_slot(slots: &Arc<Semaphore>) -> Result<tokio::sync::OwnedSemaphorePermit, RpcError> {
    slots
        .clone()
        .try_acquire_owned()
        .map_err(|_| RpcError::unavailable("too many pending application requests"))
}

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

fn event(entry: wire::Event) -> Value {
    json!({
        "type": entry.r#type,
        "attributes": entry.attributes.into_iter().map(|attribute| json!({
            "key": attribute.key, "value": attribute.value, "index": attribute.index
        })).collect::<Vec<_>>()
    })
}

fn decode_block(decision: Decision) -> Result<Block> {
    let value = BlockValue::decode(&decision.value)?;
    let result = wire::ResponseFinalizeBlock::decode(decision.response.as_slice())?;
    let previous_hash = decision.previous_hash;

    let header = Backend::header(decision)?;
    Ok(Block {
        height: header.height, hash: header.hash, time: header.time,
        previous_hash, previous_app_hash: value.previous_app_hash,
        app_hash: header.app_hash, proposer_address: hex::encode_upper(value.proposer.0), txs: value.txs,
        events: result.events.into_iter().map(event).collect(),
        tx_results: result.tx_results.into_iter().map(|tx| ExecutionResult {
            code: tx.code, data: tx.data, log: tx.log, info: tx.info, gas_wanted: tx.gas_wanted,
            gas_used: tx.gas_used, events: tx.events.into_iter().map(event).collect(), codespace: tx.codespace,
        }).collect(),
        validator_updates: result.validator_updates.into_iter().map(|entry| {
            let key = entry.pub_key.and_then(|key| key.sum).and_then(|key| match key {
                Sum::Ed25519(bytes) => Some(STANDARD.encode(bytes)),
                _ => None,
            });
            json!({"pub_key":{"type":"tendermint/PubKeyEd25519","value":key},"power":entry.power.to_string()})
        }).collect(),
    })
}

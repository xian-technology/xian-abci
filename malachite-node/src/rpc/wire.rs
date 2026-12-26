use base64::{Engine as _, engine::general_purpose::STANDARD as BASE64};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::consensus::DuplicateVoteEvidence;

const EPOCH: &str = "1970-01-01T00:00:00Z";

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct ExecutionResult {
    pub code: u32,
    pub data: Vec<u8>,
    pub log: String,
    pub info: String,
    pub gas_wanted: i64,
    pub gas_used: i64,
    pub events: Vec<Value>,
    pub codespace: String,
}

impl ExecutionResult {
    pub(super) fn rpc_value(&self) -> Value {
        json!({
            "code": self.code,
            "data": (!self.data.is_empty()).then(|| BASE64.encode(&self.data)),
            "log": self.log,
            "info": self.info,
            "gas_wanted": self.gas_wanted.to_string(),
            "gas_used": self.gas_used.to_string(),
            "events": self.events,
            "codespace": self.codespace,
        })
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Block {
    pub height: u64,
    pub hash: [u8; 32],
    pub time: String,
    pub previous_hash: Option<[u8; 32]>,
    pub previous_app_hash: Vec<u8>,
    pub app_hash: Vec<u8>,
    pub proposer_address: String,
    pub txs: Vec<Vec<u8>>,
    pub evidence: Vec<DuplicateVoteEvidence>,
    pub tx_results: Vec<ExecutionResult>,
    pub events: Vec<Value>,
    pub validator_updates: Vec<Value>,
}

impl Block {
    pub(super) fn rpc_header(&self, chain_id: &str) -> Value {
        project_header(
            chain_id,
            self.height,
            &self.time,
            self.previous_hash,
            &self.previous_app_hash,
            &self.proposer_address,
        )
    }

    pub(crate) fn rpc_block(&self, chain_id: &str) -> Value {
        json!({
            "block_id": {"hash": hash_hex(self.hash)},
            "block": {
                "header": self.rpc_header(chain_id),
                "data": {"txs": self.txs.iter().map(|tx| BASE64.encode(tx)).collect::<Vec<_>>()},
                "evidence": {"evidence": self.evidence.iter().map(project_evidence).collect::<Vec<_>>()},
            },
        })
    }

    pub(super) fn rpc_results(&self) -> Value {
        json!({
            "height": self.height.to_string(),
            "app_hash": BASE64.encode(&self.app_hash),
            "txs_results": self.tx_results.iter().map(ExecutionResult::rpc_value).collect::<Vec<_>>(),
            "finalize_block_events": self.events,
            "validator_updates": self.validator_updates,
        })
    }

    pub(crate) fn rpc_meta(&self, chain_id: &str) -> Value {
        project_block_meta(self.hash, self.txs.len(), self.rpc_header(chain_id))
    }
}

fn project_evidence(proof: &DuplicateVoteEvidence) -> Value {
    let [vote_a, vote_b] = proof.signed_votes().map(|bytes| {
        json!({
            "height": proof.height.to_string(),
            "validator_address": proof.signer.to_string(),
            "malachite": {"signed_vote": BASE64.encode(bytes)},
        })
    });
    json!({
        "type": "xian/MalachiteDuplicateVoteEvidence",
        "value": {"vote_a": vote_a, "vote_b": vote_b},
    })
}

pub(crate) fn project_block_meta(hash: [u8; 32], count: usize, header: Value) -> Value {
    json!({
        "block_id": {"hash": hash_hex(hash)},
        "header": header,
        "num_txs": count.to_string(),
    })
}

pub(crate) fn project_header(
    chain_id: &str,
    height: u64,
    time: &str,
    previous_hash: Option<[u8; 32]>,
    previous_app_hash: &[u8],
    proposer_address: &str,
) -> Value {
    json!({
        "chain_id": chain_id,
        "height": height.to_string(),
        "time": time,
        "last_block_id": {"hash": previous_hash.map(hash_hex).unwrap_or_default()},
        "app_hash": hex::encode_upper(previous_app_hash),
        "proposer_address": proposer_address,
    })
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Tx {
    pub height: u64,
    pub index: usize,
    pub bytes: Vec<u8>,
    pub result: ExecutionResult,
}

pub struct TxReceipt {
    pub height: u64,
    pub result: ExecutionResult,
}

impl Tx {
    pub(super) fn rpc_value(&self, hash: [u8; 32]) -> Value {
        json!({
            "hash": hash_hex(hash),
            "height": self.height.to_string(),
            "index": self.index,
            "tx": BASE64.encode(&self.bytes),
            "tx_result": self.result.rpc_value(),
        })
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct BlockHeader {
    pub height: u64,
    pub hash: [u8; 32],
    pub time: String,
    pub app_hash: Vec<u8>,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct NodeStatus {
    pub chain_id: String,
    pub node_id: String,
    pub moniker: String,
    pub earliest: Option<BlockHeader>,
    pub latest: Option<BlockHeader>,
    pub catching_up: bool,
    pub validator_info: Option<Value>,
    pub signing: crate::consensus::telemetry::SigningStatus,
    /// Filled by `/status` from the application, at most once per block.
    #[serde(default)]
    pub protocol_info: Option<crate::protocol::ProtocolInfo>,
}

impl NodeStatus {
    pub(super) fn rpc_value(&self) -> Value {
        json!({
            "node_info": {
                "id": self.node_id,
                "moniker": self.moniker,
                "network": self.chain_id,
                "version": concat!("xian-malachite/", env!("XIAN_ABCI_VERSION")),
            },
            "sync_info": {
                "catching_up": self.catching_up,
                "earliest_block_height": header_height(self.earliest.as_ref()).to_string(),
                "earliest_block_hash": header_hash(self.earliest.as_ref()),
                "earliest_block_time": header_time(self.earliest.as_ref()),
                "earliest_app_hash": header_app_hash(self.earliest.as_ref()),
                "latest_block_height": header_height(self.latest.as_ref()).to_string(),
                "latest_block_hash": header_hash(self.latest.as_ref()),
                "latest_block_time": header_time(self.latest.as_ref()),
                "latest_app_hash": header_app_hash(self.latest.as_ref()),
            },
            "validator_info": self.validator_info,
            "signing": self.signing,
            "protocol_info": self.protocol_info.as_ref().map(crate::protocol::ProtocolInfo::rpc_value),
        })
    }
}

pub(super) fn header_height(header: Option<&BlockHeader>) -> u64 {
    header.map_or(0, |header| header.height)
}

fn header_hash(header: Option<&BlockHeader>) -> String {
    header
        .map(|header| hash_hex(header.hash))
        .unwrap_or_default()
}

fn header_time(header: Option<&BlockHeader>) -> &str {
    header.map_or(EPOCH, |header| header.time.as_str())
}

fn header_app_hash(header: Option<&BlockHeader>) -> String {
    header
        .map(|header| hex::encode_upper(&header.app_hash))
        .unwrap_or_default()
}

pub(super) fn hash_hex(hash: [u8; 32]) -> String {
    hex::encode_upper(hash)
}

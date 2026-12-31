//! Queries use the durable parent even while a decided block awaits CommitBlock.
//! Match the Python query boundary, including the distinction between an absent
//! value, an unknown route and a refused argument.
mod contracts;
mod digits;
mod keys;
mod policy;
#[cfg(test)]
mod protocol_tests;
mod simulation;
mod validators;
use crate::{
    Replica, protocol, receipt,
    wire::{RequestQuery, ResponseQuery},
};
use crate::{transport::Dispatch, wire::response::Value as Reply};
pub(crate) use simulation::Workers;
use std::collections::HashMap;
use xian_vm_core::{
    VmValue as V,
    protocols::{EXECUTION_POLICY_KEY, Protocol},
    validator::{CommittedStore, StateView, decode_stored_value, nonce_key, write_abci_json},
};

// The same limit as MAX_QUERY_PATH_BYTES in the Python application.
const MAX_PATH_BYTES: usize = 1 << 20;

struct Context<'a> {
    app: &'a Replica,
    view: StateView,
    parts: Vec<&'a str>,
    route: &'a str,
    key: &'a str,
    data: &'a [u8],
    params: HashMap<&'a str, &'a str>,
}

impl<'a> Context<'a> {
    fn new(app: &'a Replica, req: &'a RequestQuery) -> Self {
        let path = req.path.trim_start_matches('/');
        // Storage keys can contain literal slashes.
        let parts: Vec<_> = if let Some(key) = path.strip_prefix("get/") {
            vec!["get", key]
        } else if let Some(prefix) = path.strip_prefix("keys/") {
            keys::path_parts(prefix)
        } else {
            path.split('/').filter(|s| !s.is_empty()).collect()
        };
        let route = parts.first().copied().unwrap_or_default();
        let key = parts.get(1).copied().unwrap_or_default();
        let skip = if route == "keys" { 2 } else { 0 };
        let params = parts
            .iter()
            .skip(skip)
            .filter_map(|s| s.split_once('='))
            .collect();
        Self {
            app,
            view: app.store.view(),
            parts,
            route,
            key,
            data: &req.data,
            params,
        }
    }

    fn bounded(&self, key: &str, default: usize, min: usize, max: usize) -> usize {
        self.params
            .get(key)
            .and_then(|n| integer(n))
            .map_or(default, |n| n.clamp(min as i128, max as i128) as usize)
    }

    fn offset(&self) -> V {
        // A bounded slice index may saturate. Echo the original integer on the wire.
        self.params
            .get("offset")
            .and_then(|v| digits::decimal(v))
            .filter(|s| !s.starts_with('-'))
            .and_then(|s| s.parse().ok())
            .map(V::Int)
            .unwrap_or_else(|| int(0))
    }

    fn pagination(&self) -> (usize, usize) {
        (
            self.bounded("limit", 100, 0, 1000),
            self.bounded("offset", 0, 0, usize::MAX),
        )
    }

    fn get(&self, key: &str) -> Result<V, String> {
        self.view
            .get(key)
            .map(|v| v.unwrap_or(V::None))
            .map_err(|_| String::new())
    }

    fn scan(&self, start: &str, mut visit: impl FnMut(&str, &[u8]) -> bool) -> Result<(), String> {
        self.app
            .store
            .committed_store()
            .scan_from(start.as_bytes(), &mut |key, bytes| {
                let key = std::str::from_utf8(key).map_err(|_| String::new())?;
                Ok(visit(key, bytes))
            })
            .map_err(|_| String::new())
    }

    fn meta(&self, kind: &str) -> xian_vm_core::validator::BlockMeta {
        let marker = self.app.store.committed();
        meta(
            kind,
            &self.app.genesis.chain_id,
            marker.checkpoint.height,
            marker.nanos,
        )
    }

    /// The protocol a read runs under: the next height's, on the committed
    /// schedule. A height this build cannot run fails with the stop message.
    fn next_protocol(&self) -> Result<&'static Protocol, String> {
        let next = self.app.store.committed().checkpoint.height + 1;
        protocol::committed(&self.view)
            .and_then(|schedule| protocol::protocol_for(&schedule, next))
            .map_err(|error| protocol::query_error(&error))
    }

    fn protocol_status(&self) -> Result<V, String> {
        let committed = self.app.store.committed().checkpoint.height;
        let schedule = protocol::committed(&self.view).map_err(|e| e.to_string())?;
        let status =
            serde_json::to_string(&schedule.status(committed)).map_err(|e| e.to_string())?;
        decode_stored_value(status.as_bytes()).map_err(|e| e.to_string())
    }

    fn next_nonce(&self) -> Result<V, String> {
        match self.get(&nonce_key(self.key))? {
            V::None => Ok(int(0)),
            V::Int(n) => Ok(V::Int(n + 1)),
            _ => Err(String::new()),
        }
    }

    fn execute(&self) -> Option<Result<V, String>> {
        Some(match self.route {
            "ping" => Ok(dict([("status", text("online"))])),
            "health" => Ok(text("OK")),
            "get" => self.get(self.key),
            "get_next_nonce" => self.next_nonce(),
            "keys" => keys::query(self),
            "protocol_status" => self.protocol_status(),
            "execution_schedule" => self.get(EXECUTION_POLICY_KEY),
            _ => return self.module_query(),
        })
    }

    fn module_query(&self) -> Option<Result<V, String>> {
        Some(match self.route {
            "contract_source" | "contract_ir" | "contract_methods" | "contract_vars"
            | "contract_info" | "contracts" | "contracts_page" => contracts::query(self),
            "evidence_policy"
            | "retention_policy"
            | "matrict"
            | "state_patch_bundles"
            | "scheduled_state_patches" => policy::query(self),
            "validators_policy"
            | "validators_active"
            | "validators_candidates"
            | "validators_validator"
            | "validators_pending_unbonds"
            | "validators_pending_unbonds_page"
            | "validators_open_votes"
            | "validators_open_votes_page"
            | "validators_vote"
            | "validators_vote_records" => validators::query(self),
            _ => return None,
        })
    }

    fn response(&self, height: i64) -> ResponseQuery {
        if self.route == "perf_status" {
            return performance(height, self.key);
        }
        let Some(value) = self.execute() else {
            let mut answer = error(height, format!("Unknown query path: {}", self.route));
            answer.value.push(0);
            return answer;
        };
        let mut response = match value.and_then(|v| encode(height, self.key, v)) {
            Ok(reply) => reply,
            Err(reason) => return error(height, reason),
        };
        if self.route == "get" && self.key.starts_with("_accounts.") && response.info.is_empty() {
            response.value.push(0);
        }
        // Routes without a storage key answer with their own name.
        if matches!(
            self.route,
            "evidence_policy" | "retention_policy" | "protocol_status" | "execution_schedule"
        ) {
            response.key = self.route.as_bytes().to_vec();
        }
        response
    }
}

fn integer(raw: &str) -> Option<i128> {
    let digits = digits::decimal(raw)?;
    Some(digits.parse().unwrap_or(if digits.starts_with('-') {
        i128::MIN
    } else {
        i128::MAX
    }))
}

fn dict<const N: usize>(items: [(&str, V); N]) -> V {
    V::Dict(
        items
            .into_iter()
            .map(|(key, value)| (text(key), value))
            .collect(),
    )
}
fn text(s: impl Into<String>) -> V {
    V::String(s.into())
}
fn int(n: impl Into<i128>) -> V {
    V::Int(n.into().into())
}

fn encode(height: i64, key: &str, v: V) -> Result<ResponseQuery, String> {
    let (value, info) = match v {
        V::None => (String::new(), ""),
        V::String(s) => (s, "str"),
        V::Bool(b) => (if b { "True" } else { "False" }.into(), "bool"),
        V::Int(n) => (n.to_string(), "int"),
        V::Decimal(n) => (n.to_string(), "decimal"),
        _ => composite(&v)?,
    };
    Ok(ResponseQuery {
        height,
        key: key.as_bytes().to_vec(),
        value: value.into_bytes(),
        info: info.into(),
        ..Default::default()
    })
}

fn composite(v: &V) -> Result<(String, &'static str), String> {
    match v {
        V::List(_) => Ok((json(v)?, "list")),
        V::Dict(_) | V::Set(_) | V::FrozenSet(_) => Ok((json(v)?, "dict")),
        _ => Ok((receipt::text::state(v).map_err(|_| String::new())?, "str")),
    }
}

fn json(v: &V) -> Result<String, String> {
    let mut out = String::new();
    write_abci_json(&mut out, v).map_err(|_| String::new())?;
    Ok(out)
}

fn error(height: i64, log: impl Into<String>) -> ResponseQuery {
    ResponseQuery {
        height,
        code: 1,
        log: log.into(),
        ..Default::default()
    }
}

fn performance(height: i64, key: &str) -> ResponseQuery {
    use std::time::{SystemTime, UNIX_EPOCH};
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let value = format!(
        r#"{{"enabled":false,"node_name":null,"chain_id":null,"execution_mode":null,"pid":{},"updated_at_unix_ns":{},"global_metrics":{{}},"recent_blocks":[]}}"#,
        std::process::id(),
        now
    );
    ResponseQuery {
        height,
        key: key.as_bytes().to_vec(),
        value: value.into_bytes(),
        info: "json".into(),
        ..Default::default()
    }
}

fn meta(kind: &str, chain: &str, height: u64, nanos: u64) -> xian_vm_core::validator::BlockMeta {
    use sha3::{Digest, Sha3_256};
    let hash = Sha3_256::digest(format!("{kind}:block:{chain}:{height}:{nanos}"));
    xian_vm_core::validator::BlockMeta {
        height: int(height),
        nanos: nanos as i64,
        chain_id: text(chain),
        hash: text(hex::encode(hash)),
    }
}

pub(crate) fn query(app: &Replica, req: &RequestQuery) -> Dispatch {
    let height = app.store.committed().checkpoint.height as i64;
    let response = if req.height != 0 && req.height != height {
        error(
            height,
            format!(
                "Unsupported query height {}; only latest committed height {height} is available (height=0 selects latest)",
                req.height
            ),
        )
    } else if req.prove {
        error(
            height,
            "Merkle proof queries are not supported; use prove=false",
        )
    } else if req.path.len() > MAX_PATH_BYTES {
        error(height, format!("Query path exceeds {MAX_PATH_BYTES} bytes"))
    } else {
        let ctx = Context::new(app, req);
        if ctx.route == "simulate_tx" {
            return simulation::prepare(&ctx, height);
        }
        ctx.response(height)
    };
    Dispatch::Ready(Reply::Query(response))
}

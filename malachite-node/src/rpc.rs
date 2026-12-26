//! HTTP and JSON-RPC compatibility for existing Xian clients.

use std::future::{Future, ready};
use std::sync::Arc;
use std::time::Duration;

use axum::body::HttpBody;
use axum::extract::rejection::JsonRejection;
use axum::extract::{FromRequest, Path, Query, Request, State};
use axum::http::{Method, StatusCode, header};
use axum::routing::{get, post};
use axum::{Form, Json, Router};
use base64::{Engine as _, engine::general_purpose::STANDARD as BASE64};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::net::TcpListener;
use tokio::sync::{OwnedSemaphorePermit, Semaphore, SemaphorePermit, watch};
use tokio::time::timeout;
use tower_http::cors::CorsLayer;

use crate::store::tx_hash as hash_bytes;

mod committed;
mod event_filter;
mod events;
mod params;
mod server;
mod wire;
use params::{FlatParams, Params, Scalar};
pub use wire::{Block, BlockHeader, ExecutionResult, NodeStatus, Tx, TxReceipt};
use wire::{hash_hex, header_height};
pub(crate) use wire::{project_block_meta, project_header};

const MAX_BODY_BYTES: usize = 10 * 1024 * 1024;
const MAX_PENDING_SUBMISSIONS: usize = 64;
const MAX_WAITING_SUBMISSIONS: usize = 64;
const MAX_PENDING_SUBMISSION_BYTES: usize = 64 * 1024 * 1024;
const SUBMISSION_WAIT: Duration = Duration::from_secs(2);
const COMMIT_DEADLINE: Duration = Duration::from_secs(10);
const MAX_COMMIT_WAITERS: usize = 256;
const MAX_FEED_REQUESTS: usize = 64;
/// Each read may hold several decoded blocks of up to 8 MiB.
const MAX_BLOCK_READS: usize = 4;
const MAX_BLOCK_METAS: u64 = 20;
const MAX_METRICS_CONNECTIONS: usize = 16;

#[derive(Debug)]
pub struct RpcError {
    code: i32,
    message: &'static str,
    data: String,
    status: StatusCode,
}

impl RpcError {
    fn new(code: i32, message: &'static str, data: impl Into<String>) -> Self {
        Self {
            code,
            message,
            data: data.into(),
            status: StatusCode::OK,
        }
    }

    fn invalid(data: impl Into<String>) -> Self {
        Self::new(-32602, "Invalid params", data)
    }

    fn unknown(method: &str) -> Self {
        Self::new(-32601, "Method not found", method)
    }

    pub fn backend(data: impl Into<String>) -> Self {
        Self::new(-32603, "Internal error", data)
    }

    pub fn unavailable(data: impl Into<String>) -> Self {
        Self {
            status: StatusCode::SERVICE_UNAVAILABLE,
            ..Self::new(-32000, "Node unavailable", data)
        }
    }

    fn commit_timeout(hash: [u8; 32]) -> Self {
        Self {
            status: StatusCode::GATEWAY_TIMEOUT,
            ..Self::new(
                -32000,
                "Commit timeout",
                format!("timed out waiting for tx ({})", hash_hex(hash)),
            )
        }
    }

    fn reply(self, id: Value) -> RpcReply {
        (
            self.status,
            Json(json!({
                "jsonrpc": "2.0", "id": id,
                "error": {"code": self.code, "message": self.message, "data": self.data},
            })),
        )
    }
}

pub trait RpcBackend: Send + Sync + 'static {
    fn committed_heights(&self) -> watch::Receiver<u64>;
    fn status(&self) -> impl Future<Output = Result<NodeStatus, RpcError>> + Send;
    /// The application's protocol status at committed `height`, if it answers.
    fn protocol_info(
        &self,
        height: u64,
    ) -> impl Future<Output = Option<crate::protocol::ProtocolInfo>> + Send;
    fn readiness(&self) -> impl Future<Output = Result<Value, RpcError>> + Send;
    fn genesis(&self) -> impl Future<Output = Result<Value, RpcError>> + Send;
    fn abci_info(&self) -> impl Future<Output = Result<Value, RpcError>> + Send;
    fn query(
        &self,
        path: String,
        data: Vec<u8>,
        height: i64,
        prove: bool,
    ) -> impl Future<Output = Result<Value, RpcError>> + Send;
    fn submit(
        &self,
        tx: Vec<u8>,
        permit: SubmissionPermit,
    ) -> impl Future<Output = Result<ExecutionResult, RpcError>> + Send;
    fn block(
        &self,
        height: Option<u64>,
    ) -> impl Future<Output = Result<Option<Block>, RpcError>> + Send;
    fn block_meta(
        &self,
        height: u64,
        chain_id: &str,
    ) -> impl Future<Output = Result<Option<Value>, RpcError>> + Send {
        async move {
            Ok(self
                .block(Some(height))
                .await?
                .map(|block| block.rpc_meta(chain_id)))
        }
    }
    fn signed_header(
        &self,
        height: Option<u64>,
    ) -> impl Future<Output = Result<Option<Value>, RpcError>> + Send;
    fn transaction(
        &self,
        hash: [u8; 32],
    ) -> impl Future<Output = Result<Option<Tx>, RpcError>> + Send;

    fn transaction_result(
        &self,
        hash: [u8; 32],
    ) -> impl Future<Output = Result<Option<TxReceipt>, RpcError>> + Send {
        async move {
            Ok(self.transaction(hash).await?.map(|tx| TxReceipt {
                height: tx.height,
                result: tx.result,
            }))
        }
    }

    fn net_info(&self) -> impl Future<Output = Result<Value, RpcError>> + Send {
        ready(Err(RpcError::unknown("net_info")))
    }

    fn validators(
        &self,
        _height: Option<u64>,
        _page: usize,
        _per_page: usize,
    ) -> impl Future<Output = Result<Value, RpcError>> + Send {
        ready(Err(RpcError::unknown("validators")))
    }

    fn unconfirmed(
        &self,
        _limit: Option<usize>,
    ) -> impl Future<Output = Result<Value, RpcError>> + Send {
        ready(Err(RpcError::unknown("unconfirmed_txs")))
    }
}

type RpcReply = (StatusCode, Json<Value>);

pub struct SubmissionPermit {
    _slot: OwnedSemaphorePermit,
    _bytes: OwnedSemaphorePermit,
}

struct Rpc<B> {
    backend: Arc<B>,
    admission: Arc<Semaphore>,
    admission_waiters: Arc<Semaphore>,
    admission_bytes: Arc<Semaphore>,
    commit_waiters: Semaphore,
    feed_requests: Semaphore,
    block_reads: Semaphore,
    publishers: Semaphore,
    subscribers: Arc<Semaphore>,
    ping_interval: Duration,
}

impl<B: RpcBackend> Rpc<B> {
    fn new(backend: Arc<B>) -> Self {
        Self {
            backend,
            admission: Arc::new(Semaphore::new(MAX_PENDING_SUBMISSIONS)),
            admission_waiters: Arc::new(Semaphore::new(MAX_WAITING_SUBMISSIONS)),
            admission_bytes: Arc::new(Semaphore::new(MAX_PENDING_SUBMISSION_BYTES)),
            commit_waiters: Semaphore::new(MAX_COMMIT_WAITERS),
            feed_requests: Semaphore::new(MAX_FEED_REQUESTS),
            block_reads: Semaphore::new(MAX_BLOCK_READS),
            publishers: Semaphore::new(events::MAX_PUBLISHERS),
            subscribers: Arc::new(Semaphore::new(events::MAX_CONNECTIONS)),
            ping_interval: events::PING_INTERVAL,
        }
    }

    async fn dispatch(
        &self,
        method: &str,
        params: &Params,
        encoding: Encoding,
    ) -> Result<Value, RpcError> {
        match method {
            "abci_info" => self
                .backend
                .abci_info()
                .await
                .map(|response| json!({"response": response})),
            "abci_query" => self.query(params, encoding).await,
            _ => match BroadcastMode::parse(method) {
                Some(mode) => {
                    let tx =
                        text_param(params, "tx")?.ok_or_else(|| RpcError::invalid("missing tx"))?;
                    self.broadcast(encoding.decode_tx(&tx)?, mode).await
                }
                None => self.read(method, params, encoding).await,
            },
        }
    }

    async fn read(
        &self,
        method: &str,
        params: &Params,
        encoding: Encoding,
    ) -> Result<Value, RpcError> {
        match method {
            "health" => self.backend.status().await.map(|_| json!({})),
            "ready" => self.backend.readiness().await,
            "status" => {
                let mut status = self.backend.status().await?;
                let height = header_height(status.latest.as_ref());
                status.protocol_info = self.backend.protocol_info(height).await;
                Ok(status.rpc_value())
            }
            "genesis" => self
                .backend
                .genesis()
                .await
                .map(|genesis| json!({"genesis": genesis})),
            "net_info" => self.backend.net_info().await,
            "unconfirmed_txs" => self.unconfirmed(params).await,
            "num_unconfirmed_txs" => self.backend.unconfirmed(None).await,
            "block" | "block_results" | "commit" | "blockchain" | "validators" | "tx"
            | "committed_blocks" => self.history(method, params, encoding).await,
            _ => Err(RpcError::unknown(method)),
        }
    }

    async fn history(
        &self,
        method: &str,
        params: &Params,
        encoding: Encoding,
    ) -> Result<Value, RpcError> {
        let _slot = self.history_slot()?;
        if method == "committed_blocks" {
            return self.committed_blocks(params).await;
        }
        let _read = self.block_read().await?;
        match method {
            "block" => {
                let block = self.block(params).await?;
                Ok(block.rpc_block(&self.backend.status().await?.chain_id))
            }
            "block_results" => Ok(self.block(params).await?.rpc_results()),
            "commit" => self.commit(params).await,
            "blockchain" => self.blockchain(params).await,
            "tx" => self.transaction(params, encoding).await,
            _ => self.validators(params).await,
        }
    }

    async fn query(&self, params: &Params, encoding: Encoding) -> Result<Value, RpcError> {
        let path = text_param(params, "path")?.unwrap_or_default();
        let data = match text_param(params, "data")? {
            Some(data) => encoding.decode_data(&data)?,
            None => Vec::new(),
        };
        let height = integer_param(params, "height")?.unwrap_or(0);
        let prove = bool_param(params, "prove")?;
        Ok(json!({"response": self.backend.query(path, data, height, prove).await?}))
    }

    /// Requests for stored blocks share one bounded set of slots. A full set
    /// refuses the request instead of queueing it.
    fn history_slot(&self) -> Result<SemaphorePermit<'_>, RpcError> {
        self.feed_requests
            .try_acquire()
            .map_err(|_| RpcError::unavailable("too many pending committed block requests"))
    }

    /// Taken while stored blocks are read and converted, not while waiting for
    /// a commit, so few of the admitted requests hold blocks in memory.
    async fn block_read(&self) -> Result<SemaphorePermit<'_>, RpcError> {
        self.block_reads
            .acquire()
            .await
            .map_err(|_| RpcError::unavailable("stored block reads are closed"))
    }

    async fn block(&self, params: &Params) -> Result<Block, RpcError> {
        let height = height_param(params, "height")?;
        self.backend
            .block(height)
            .await?
            .ok_or_else(|| match height {
                Some(height) => RpcError::backend(format!("block ({height}) not found")),
                None => RpcError::backend("no committed block"),
            })
    }

    async fn commit(&self, params: &Params) -> Result<Value, RpcError> {
        let height = height_param(params, "height")?;
        let signed_header =
            self.backend
                .signed_header(height)
                .await?
                .ok_or_else(|| match height {
                    Some(height) => RpcError::backend(format!("commit ({height}) not found")),
                    None => RpcError::backend("no committed block"),
                })?;
        Ok(json!({"signed_header": signed_header, "canonical": true}))
    }

    async fn transaction(&self, params: &Params, encoding: Encoding) -> Result<Value, RpcError> {
        if bool_param(params, "prove")? {
            return Err(RpcError::invalid("transaction proofs are unavailable"));
        }
        let hash = tx_hash_param(params, encoding)?;
        let tx = self
            .backend
            .transaction(hash)
            .await?
            .ok_or_else(|| RpcError::backend(format!("tx ({}) not found", hash_hex(hash))))?;
        Ok(tx.rpc_value(hash))
    }

    async fn validators(&self, params: &Params) -> Result<Value, RpcError> {
        let height = height_param(params, "height")?;
        let page = integer_param::<usize>(params, "page")?.unwrap_or(1).max(1);
        let per_page = integer_param::<usize>(params, "per_page")?
            .unwrap_or(30)
            .clamp(1, 100);
        self.backend.validators(height, page, per_page).await
    }

    async fn unconfirmed(&self, params: &Params) -> Result<Value, RpcError> {
        let limit = integer_param::<usize>(params, "limit")?
            .unwrap_or(30)
            .min(100);
        let _read = self.block_read().await?;
        self.backend.unconfirmed(Some(limit)).await
    }

    async fn blockchain(&self, params: &Params) -> Result<Value, RpcError> {
        let status = self.backend.status().await?;
        let latest = header_height(status.latest.as_ref());
        let search_end = height_param(params, "maxHeight")?
            .unwrap_or(latest)
            .min(latest);
        let search_start = height_param(params, "minHeight")?
            .unwrap_or(1)
            .max(header_height(status.earliest.as_ref()))
            .max(search_end.saturating_sub(MAX_BLOCK_METAS - 1));
        let mut metas = Vec::new();
        for height in (search_start..=search_end).rev() {
            if let Some(meta) = self.backend.block_meta(height, &status.chain_id).await? {
                metas.push(meta);
            }
        }
        Ok(json!({"last_height": latest.to_string(), "block_metas": metas}))
    }

    async fn broadcast(&self, tx: Vec<u8>, mode: BroadcastMode) -> Result<Value, RpcError> {
        if tx.is_empty() {
            return Err(RpcError::invalid("empty tx"));
        }
        let _commit_waiter =
            if mode == BroadcastMode::Commit {
                Some(self.commit_waiters.try_acquire().map_err(|_| {
                    RpcError::unavailable("too many pending transaction confirmations")
                })?)
            } else {
                None
            };
        let hash = hash_bytes(&tx);
        let permit = self.submission_permit(tx.len(), mode).await?;
        if mode == BroadcastMode::Async {
            self.submit_background(tx, permit);
            return Ok(json!({"hash": hash_hex(hash)}));
        }

        let check = self.backend.submit(tx, permit).await?;
        if mode == BroadcastMode::Commit {
            return self.commit_result(hash, check).await;
        }
        let mut response = check.rpc_value();
        response["hash"] = Value::String(hash_hex(hash));
        Ok(response)
    }

    async fn submission_permit(
        &self,
        len: usize,
        mode: BroadcastMode,
    ) -> Result<SubmissionPermit, RpcError> {
        let len = u32::try_from(len).map_err(|_| RpcError::invalid("transaction is too large"))?;
        let bytes = Arc::clone(&self.admission_bytes)
            .try_acquire_many_owned(len)
            .map_err(|_| RpcError::unavailable("transaction submission byte budget is full"))?;
        let slot = match Arc::clone(&self.admission).try_acquire_owned() {
            Ok(slot) => slot,
            Err(_) if mode == BroadcastMode::Async => {
                return Err(RpcError::unavailable(
                    "transaction submission queue is full",
                ));
            }
            Err(_) => self.wait_for_submission_slot().await?,
        };
        Ok(SubmissionPermit {
            _slot: slot,
            _bytes: bytes,
        })
    }

    async fn wait_for_submission_slot(&self) -> Result<OwnedSemaphorePermit, RpcError> {
        let _waiting = self
            .admission_waiters
            .try_acquire()
            .map_err(|_| RpcError::unavailable("transaction submission wait queue is full"))?;
        timeout(SUBMISSION_WAIT, Arc::clone(&self.admission).acquire_owned())
            .await
            .map_err(|_| RpcError::unavailable("timed out waiting for transaction admission"))?
            .map_err(|_| RpcError::unavailable("transaction submission queue is closed"))
    }

    fn submit_background(&self, tx: Vec<u8>, permit: SubmissionPermit) {
        let backend = Arc::clone(&self.backend);
        tokio::spawn(async move {
            if let Err(error) = backend.submit(tx, permit).await {
                tracing::debug!(?error, "asynchronous transaction submission failed");
            }
        });
    }

    async fn commit_result(
        &self,
        hash: [u8; 32],
        check: ExecutionResult,
    ) -> Result<Value, RpcError> {
        let tx = if check.code == 0 {
            Some(self.wait_for_tx(hash).await?)
        } else {
            None
        };
        Ok(json!({
            "hash": hash_hex(hash),
            "check_tx": check.rpc_value(),
            "tx_result": tx.as_ref().map(|tx| tx.result.rpc_value()),
            "height": tx.map_or(0, |tx| tx.height).to_string(),
        }))
    }

    async fn wait_for_tx(&self, hash: [u8; 32]) -> Result<TxReceipt, RpcError> {
        let mut commits = self.backend.committed_heights();
        timeout(COMMIT_DEADLINE, async {
            loop {
                let read = self.block_read().await?;
                if let Some(result) = self.backend.transaction_result(hash).await? {
                    return Ok(result);
                }
                drop(read);
                committed::next_commit(&mut commits).await?;
            }
        })
        .await
        .map_err(|_| RpcError::commit_timeout(hash))?
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum BroadcastMode {
    Async,
    Sync,
    Commit,
}

impl BroadcastMode {
    fn parse(method: &str) -> Option<Self> {
        match method {
            "broadcast_tx_async" => Some(Self::Async),
            "broadcast_tx_sync" => Some(Self::Sync),
            "broadcast_tx_commit" => Some(Self::Commit),
            _ => None,
        }
    }
}

#[derive(Clone, Copy)]
enum Encoding {
    Json,
    Url,
}

impl Encoding {
    fn decode_data(self, encoded: &str) -> Result<Vec<u8>, RpcError> {
        match self {
            Self::Json => BASE64
                .decode(encoded)
                .map_err(|_| RpcError::invalid("invalid base64 data")),
            Self::Url => hex::decode(strip_hex_prefix(encoded))
                .map_err(|_| RpcError::invalid("invalid hexadecimal data")),
        }
    }

    fn decode_tx(self, encoded: &str) -> Result<Vec<u8>, RpcError> {
        match self {
            Self::Json => BASE64
                .decode(encoded)
                .map_err(|_| RpcError::invalid("invalid base64 tx")),
            Self::Url if has_hex_prefix(encoded) => hex::decode(strip_hex_prefix(encoded))
                .map_err(|_| RpcError::invalid("invalid hexadecimal tx")),
            Self::Url => Ok(encoded.as_bytes().to_vec()),
        }
    }
}

fn tx_hash_param(params: &Params, encoding: Encoding) -> Result<[u8; 32], RpcError> {
    let encoded = text_param(params, "hash")?.ok_or_else(|| RpcError::invalid("missing hash"))?;
    let data = match encoding {
        Encoding::Url => hex::decode(strip_hex_prefix(&encoded)).ok(),
        Encoding::Json => BASE64.decode(&encoded).ok(),
    };
    data.and_then(|data| data.try_into().ok())
        .ok_or_else(|| RpcError::invalid("hash must decode to 32 bytes"))
}

fn has_hex_prefix(text: &str) -> bool {
    text.starts_with("0x") || text.starts_with("0X")
}

fn strip_hex_prefix(text: &str) -> &str {
    if has_hex_prefix(text) {
        &text[2..]
    } else {
        text
    }
}

fn height_param(params: &Params, name: &str) -> Result<Option<u64>, RpcError> {
    Ok(integer_param(params, name)?.filter(|height| *height != 0))
}

fn integer_param<T: std::str::FromStr>(params: &Params, name: &str) -> Result<Option<T>, RpcError> {
    match params.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Number(number)) => number
            .to_string()
            .parse::<T>()
            .map(Some)
            .map_err(|_| RpcError::invalid(format!("invalid {name}"))),
        Some(Value::String(text)) => text
            .parse::<T>()
            .map(Some)
            .map_err(|_| RpcError::invalid(format!("invalid {name}"))),
        _ => Err(RpcError::invalid(format!("invalid {name}"))),
    }
}

fn bool_param(params: &Params, name: &str) -> Result<bool, RpcError> {
    match params.get(name) {
        None | Some(Value::Null) => Ok(false),
        Some(Value::Bool(value)) => Ok(*value),
        Some(Value::String(text)) => text
            .parse()
            .map_err(|_| RpcError::invalid(format!("invalid {name}"))),
        _ => Err(RpcError::invalid(format!("invalid {name}"))),
    }
}

fn text_param(params: &Params, name: &str) -> Result<Option<String>, RpcError> {
    match params.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) if text.starts_with('"') => serde_json::from_str(text)
            .map(Some)
            .map_err(|_| RpcError::invalid(format!("invalid quoted {name}"))),
        Some(Value::String(text)) => Ok(Some(text.clone())),
        _ => Err(RpcError::invalid(format!("invalid {name}"))),
    }
}

fn reply(id: Value, result: Result<Value, RpcError>) -> RpcReply {
    match result {
        Ok(result) => (
            StatusCode::OK,
            Json(json!({"jsonrpc": "2.0", "id": id, "result": result})),
        ),
        Err(error) => error.reply(id),
    }
}

#[derive(Deserialize)]
struct JsonRequest {
    jsonrpc: String,
    #[serde(default)]
    id: Scalar,
    method: String,
    #[serde(default)]
    params: FlatParams,
}

async fn json_rpc<B: RpcBackend>(
    State(rpc): State<Arc<Rpc<B>>>,
    json_body: Result<Json<JsonRequest>, JsonRejection>,
) -> RpcReply {
    let Json(request) = match json_body {
        Ok(request) => request,
        Err(error) => {
            let code = if error.status() == StatusCode::BAD_REQUEST {
                -32700
            } else {
                -32600
            };
            return RpcError::new(code, "Invalid request", error.body_text()).reply(Value::Null);
        }
    };
    if !request.is_valid() {
        return RpcError::new(-32600, "Invalid request", "expected a JSON-RPC 2.0 request")
            .reply(Value::Null);
    }
    let result = rpc
        .dispatch(&request.method, &request.params.0, Encoding::Json)
        .await;
    reply(request.id.0, result)
}

impl JsonRequest {
    fn is_valid(&self) -> bool {
        self.jsonrpc == "2.0" && !self.id.0.is_boolean()
    }
}

async fn http_rpc<B: RpcBackend>(
    State(rpc): State<Arc<Rpc<B>>>,
    Path(method): Path<String>,
    request: Request,
) -> RpcReply {
    let mode = BroadcastMode::parse(&method);
    // A bodyless POST from aiohttp can carry this MIME type on a URL query.
    if request.method() == Method::POST
        && (mode.is_some() || !request.body().is_end_stream())
        && request
            .headers()
            .get(header::CONTENT_TYPE)
            .is_some_and(|v| {
                v.as_bytes()
                    .eq_ignore_ascii_case(b"application/octet-stream")
            })
    {
        let Some(mode) = mode else {
            return RpcError::unknown(&method).reply(Value::Null);
        };
        if request.uri().query().is_some() {
            return RpcError::invalid("binary broadcast does not take query parameters")
                .reply(Value::Null);
        }
        let result = match axum::body::Bytes::from_request(request, &()).await {
            Ok(bytes) => rpc.broadcast(bytes.to_vec(), mode).await,
            Err(error) => Err(RpcError::invalid(error.body_text())),
        };
        return reply(Value::Null, result);
    }
    let result = match http_params(request).await {
        Ok(params) => rpc.dispatch(&method, &params, Encoding::Url).await,
        Err(error) => Err(error),
    };
    reply(Value::Null, result)
}

async fn http_params(request: Request) -> Result<Params, RpcError> {
    let Query(FlatParams(mut params)) = Query::<FlatParams>::try_from_uri(request.uri())
        .map_err(|error| RpcError::invalid(error.body_text()))?;
    if request.method() == Method::POST && has_form_content_type(&request) {
        let Form(FlatParams(form)) = Form::<FlatParams>::from_request(request, &())
            .await
            .map_err(|error| RpcError::invalid(error.body_text()))?;
        params.extend(form);
    }
    Ok(params)
}

fn has_form_content_type(request: &Request) -> bool {
    request
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| value.starts_with("application/x-www-form-urlencoded"))
}

pub async fn serve<B: RpcBackend>(listener: TcpListener, backend: Arc<B>) -> std::io::Result<()> {
    let files = rustix::process::getrlimit(rustix::process::Resource::Nofile).current;
    server::serve(listener, router(backend), server::client_limits(files)).await
}

pub async fn serve_metrics<B: RpcBackend>(
    listener: Option<TcpListener>,
    backend: Arc<B>,
) -> std::io::Result<()> {
    let Some(listener) = listener else {
        return std::future::pending().await;
    };
    let limits = server::Limits {
        connections: MAX_METRICS_CONNECTIONS,
        ..server::LIMITS
    };
    server::serve(listener, metrics_router(backend), limits).await
}

fn metrics_router<B: RpcBackend>(backend: Arc<B>) -> Router {
    Router::new()
        .route("/metrics", get(engine_metrics::<B>))
        .with_state(backend)
}

async fn engine_metrics<B: RpcBackend>(
    State(backend): State<Arc<B>>,
) -> Result<impl axum::response::IntoResponse, StatusCode> {
    let status = backend
        .status()
        .await
        .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    let mut output = signing_metrics(&status);
    let height = header_height(status.latest.as_ref());
    if let Some(protocol) = backend.protocol_info(height).await {
        output += &protocol.metrics();
    }
    output += &crate::store::integrity_metrics();
    // The engine encoder terminates the entire document with # EOF.
    malachitebft_app_channel::app::metrics::export(&mut output);
    Ok((
        [(
            header::CONTENT_TYPE,
            "application/openmetrics-text; version=1.0.0; charset=utf-8",
        )],
        output,
    ))
}

fn signing_metrics(status: &NodeStatus) -> String {
    use crate::consensus::telemetry::Mode;
    use std::fmt::Write;

    let signing = &status.signing;
    let gauges = [
        (
            "expected",
            "Whether this node currently expects to sign votes.",
            u64::from(signing.expected),
        ),
        (
            "expected_since_height",
            "Baseline height for the current period of signing duty.",
            signing.expected_since_height,
        ),
        (
            "head_height",
            "Latest locally published block height.",
            header_height(status.latest.as_ref()),
        ),
        (
            "catching_up",
            "Whether the node is synchronizing blocks.",
            u64::from(status.catching_up),
        ),
        (
            "remote",
            "Whether this node uses a remote signer.",
            u64::from(signing.mode == Mode::Remote),
        ),
        (
            "session_up",
            "Whether the configured signer is available.",
            u64::from(signing.session_up),
        ),
        (
            "last_prevote_height",
            "Highest prevote height signed successfully since startup.",
            signing.last_prevote_height,
        ),
        (
            "last_precommit_height",
            "Highest precommit height signed successfully since startup.",
            signing.last_precommit_height,
        ),
    ];
    let mut output = String::new();
    for (name, help, value) in gauges {
        writeln!(output, "# HELP xian_validator_{name} {help}").unwrap();
        writeln!(output, "# TYPE xian_validator_{name} gauge").unwrap();
        writeln!(output, "xian_validator_{name} {value}").unwrap();
    }
    writeln!(
        output,
        "# HELP xian_validator_signing_failures Failed signing operations since startup."
    )
    .unwrap();
    writeln!(output, "# TYPE xian_validator_signing_failures counter").unwrap();
    writeln!(
        output,
        "xian_validator_signing_failures_total {}",
        signing.failures_total
    )
    .unwrap();
    output
}

fn router<B: RpcBackend>(backend: Arc<B>) -> Router {
    Router::new()
        .route("/", post(json_rpc::<B>))
        .route("/websocket", get(events::upgrade::<B>))
        .route("/{method}", get(http_rpc::<B>).post(http_rpc::<B>))
        .with_state(Arc::new(Rpc::new(backend)))
        .layer(CorsLayer::permissive())
}

#[cfg(test)]
mod tests;

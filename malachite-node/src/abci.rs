use std::io;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail, ensure};
use bytes::Bytes;
use prost::Message;
use rustix::net::sockopt::{set_socket_send_buffer_size, socket_send_buffer_size};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;
use tokio::time::{sleep, timeout};

pub mod wire {
    include!(concat!(env!("OUT_DIR"), "/xian.malachite.v1.rs"));
}
use wire::{request, response};

const VERSION: u32 = 1;
const MAX_FRAME: usize = 96 * 1024 * 1024;
// Match the Python application's reply chunk. Leave larger OS defaults alone.
const REPLY_CHUNK: usize = 64 * 1024;
const CONSENSUS_SEND_BUFFER: usize = 4 * REPLY_CHUNK;
pub(crate) const MAX_FINALIZE_RESPONSE: usize = i32::MAX as usize;
const OPEN_TIMEOUT: Duration = Duration::from_secs(5);
const READ_TIMEOUT: Duration = Duration::from_secs(10);
/// A call can wait as long as a block needs. Longer than this shows in the log.
const SLOW_CALL: Duration = Duration::from_secs(10);

pub struct Application {
    connection: Connection,
    socket: PathBuf,
}

/// A dedicated stream with no consensus operations.
pub struct Admission {
    connection: Connection,
    socket: PathBuf,
}

pub struct ReadApplication {
    socket: PathBuf,
}

struct Connection {
    stream: UnixStream,
    failed: bool,
}

/// Say when the application does not answer: the node waits, and nothing else shows it.
async fn watched<T>(operation: &str, call: impl Future<Output = T>) -> T {
    let mut call = std::pin::pin!(call);
    let started = tokio::time::Instant::now();
    if let Ok(reply) = timeout(SLOW_CALL, &mut call).await {
        return reply;
    }
    tracing::warn!(operation, waited = ?started.elapsed(), "the application has not answered yet");
    let reply = call.await;
    tracing::warn!(operation, waited = ?started.elapsed(), "the application answered");
    reply
}

macro_rules! methods {
    ($($method:ident: $variant:ident ($request:ty) -> $response:ty),* $(,)?) => {
        $(
            pub async fn $method(&mut self, req: $request) -> Result<$response> {
                let started = Instant::now();
                match watched(stringify!($method), self.call(request::Value::$variant(req))).await? {
                    response::Value::$variant(value) => {
                        tracing::trace!(operation = stringify!($method), elapsed = ?started.elapsed(), "application exchange");
                        Ok(value)
                    }
                    _ => bail!("application returned the wrong response for {}", stringify!($method)),
                }
            }
        )*
    };
}

impl Application {
    pub async fn connect(path: &Path) -> Result<Self> {
        let stream = timeout(Duration::from_secs(30), async {
            loop {
                match UnixStream::connect(path).await {
                    Ok(stream) => return Ok(stream),
                    Err(error)
                        if matches!(
                            error.kind(),
                            io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
                        ) =>
                    {
                        sleep(Duration::from_millis(100)).await
                    }
                    Err(error) => return Err(error),
                }
            }
        })
        .await
        .with_context(|| {
            format!(
                "timed out waiting for application socket {}",
                path.display()
            )
        })??;
        let connection = timeout(
            OPEN_TIMEOUT,
            Connection::open(stream, wire::Role::Consensus),
        )
        .await
        .context("timed out negotiating the application consensus connection")??;
        Ok(Self {
            connection,
            socket: path.to_owned(),
        })
    }

    pub async fn admission(&self) -> Result<Admission> {
        Ok(Admission {
            connection: Admission::open(&self.socket).await?,
            socket: self.socket.clone(),
        })
    }

    pub fn reader(&self) -> ReadApplication {
        ReadApplication {
            socket: self.socket.clone(),
        }
    }

    pub async fn chain_info(&mut self, chain_id: &str) -> Result<wire::ApplicationInfo> {
        let status = self.info(wire::RequestInfo::default()).await?;
        ensure!(
            status.chain_id == chain_id,
            "application chain ID is missing or disagrees with genesis"
        );
        Ok(status)
    }

    async fn call(&mut self, value: request::Value) -> Result<response::Value> {
        self.connection.call(value).await
    }

    pub async fn commit_decision(
        &mut self,
        checkpoint: wire::Checkpoint,
        block_id: [u8; 32],
    ) -> Result<()> {
        let request = wire::CommitBlock {
            checkpoint: Some(checkpoint.clone()),
            block_id: block_id.to_vec(),
        };
        let committed = self.commit_block(request).await?;
        ensure!(
            committed == checkpoint,
            "application committed a different checkpoint"
        );
        Ok(())
    }

    methods! {
        info: Info(wire::RequestInfo) -> wire::ApplicationInfo,
        init_chain: InitChain(wire::RequestInitChain) -> wire::ResponseInitChain,
        prepare_proposal: PrepareProposal(wire::RequestPrepareProposal) -> wire::ResponsePrepareProposal,
        process_proposal: ProcessProposal(wire::RequestProcessProposal) -> wire::ResponseProcessProposal,
        finalize_block: FinalizeBlock(wire::FinalizeBlock) -> wire::ResponseFinalizeBlock,
        commit_block: CommitBlock(wire::CommitBlock) -> wire::Checkpoint,
        recheck_batch: RecheckBatch(wire::RecheckBatch) -> wire::RecheckResult,
    }
}

impl Admission {
    async fn open(socket: &Path) -> Result<Connection> {
        timeout(OPEN_TIMEOUT, async {
            let stream = UnixStream::connect(socket).await?;
            Connection::open(stream, wire::Role::Admission).await
        })
        .await
        .context("timed out opening the application admission connection")?
    }

    /// The application closes this stream after an internal error. A check only
    /// reads, so it is repeated once on a new stream.
    async fn call(&mut self, value: request::Value) -> Result<response::Value> {
        let request = wire::Request { value: Some(value) };
        let reply = self.connection.send(&request).await;
        if !self.connection.failed {
            return reply;
        }
        self.connection = Self::open(&self.socket).await?;
        self.connection.send(&request).await
    }

    methods! {
        check_tx: CheckTx(wire::RequestCheckTx) -> wire::ResponseCheckTx,
    }
}

impl ReadApplication {
    async fn call(&self, value: request::Value) -> Result<response::Value> {
        timeout(READ_TIMEOUT, async {
            let stream = UnixStream::connect(&self.socket).await?;
            let mut connection = Connection::open(stream, wire::Role::Read).await?;
            connection.call(value).await
        })
        .await
        .context("application read timed out")?
    }

    pub async fn info(&self) -> Result<wire::ResponseInfo> {
        match self
            .call(request::Value::Info(wire::RequestInfo::default()))
            .await?
        {
            response::Value::Info(info) => info.info.context("application returned no info"),
            _ => bail!("application returned the wrong response for info"),
        }
    }

    pub async fn query(&self, request: wire::RequestQuery) -> Result<wire::ResponseQuery> {
        match self.call(request::Value::Query(request)).await? {
            response::Value::Query(value) => Ok(value),
            _ => bail!("application returned the wrong response for query"),
        }
    }
}

impl Connection {
    async fn open(stream: UnixStream, role: wire::Role) -> Result<Self> {
        // Large proposals can stall on small Unix send buffers. Tuning is optional.
        if role == wire::Role::Consensus
            && let Ok(size) = socket_send_buffer_size(&stream)
            && size < REPLY_CHUNK
        {
            let _ = set_socket_send_buffer_size(&stream, CONSENSUS_SEND_BUFFER);
        }
        let mut connection = Self {
            stream,
            failed: false,
        };
        let open = wire::Open {
            version: VERSION,
            role: role as i32,
        };
        let reply = connection.call(request::Value::Open(open)).await?;
        ensure!(
            matches!(reply, response::Value::Open(accepted) if accepted == open),
            "application rejected the version or connection role"
        );
        Ok(connection)
    }

    async fn call(&mut self, value: request::Value) -> Result<response::Value> {
        self.send(&wire::Request { value: Some(value) }).await
    }

    async fn send(&mut self, request: &wire::Request) -> Result<response::Value> {
        ensure!(!self.failed, "application transport failed earlier");
        ensure!(
            request.encoded_len() <= MAX_FRAME,
            "application request exceeds frame limit"
        );
        // A canceled exchange can leave an unread reply on the stream.
        self.failed = true;
        let envelope = self.exchange(request).await.map_err(closed)?;
        self.failed = false;
        match envelope.value {
            Some(response::Value::Error(error)) => {
                if let Some(stop) = crate::protocol::ApplicationStop::from_reply(&error) {
                    return Err(stop.into());
                }
                bail!("application rejected request: {error}")
            }
            Some(value) => Ok(value),
            None => bail!("application returned an empty envelope"),
        }
    }

    async fn exchange(&mut self, request: &wire::Request) -> Result<wire::Response> {
        self.stream
            .write_all(&request.encode_length_delimited_to_vec())
            .await?;
        // The committed receipts of one metered block can exceed the
        // request budget. Accept the application's full protobuf range
        // only for this single-writer reply, including during replay.
        let limit = match request.value {
            Some(request::Value::FinalizeBlock(_)) => MAX_FINALIZE_RESPONSE,
            _ => MAX_FRAME,
        };
        let size = self.read_length(limit).await?;
        // Grow with received bytes, never allocate a whole large response
        // from its prefix. Leave the following frame on the stream.
        let mut payload = Vec::new();
        while payload.len() < size {
            let start = payload.len();
            payload.resize(size.min(start + (1 << 20)), 0);
            self.stream.read_exact(&mut payload[start..]).await?;
        }
        Self::decode_response(payload)
    }

    fn decode_response(payload: Vec<u8>) -> Result<wire::Response> {
        // Keep the frame owned so prost can slice receipts without copying them.
        Ok(wire::Response::decode(Bytes::from(payload))?)
    }

    async fn read_length(&mut self, limit: usize) -> Result<usize> {
        let mut length = 0;
        for shift in (0..35).step_by(7) {
            let byte = self.stream.read_u8().await?;
            length |= usize::from(byte & 0x7f) << shift;
            if byte < 0x80 {
                ensure!(length <= limit, "application response exceeds frame limit");
                return Ok(length);
            }
        }
        bail!("invalid application response length");
    }
}

/// An application that exits (for example with the protocol stop exit
/// code, after logging why) leaves the node a closed connection.
fn closed(error: anyhow::Error) -> anyhow::Error {
    let gone = error.downcast_ref::<io::Error>().is_some_and(|error| {
        matches!(
            error.kind(),
            io::ErrorKind::UnexpectedEof
                | io::ErrorKind::BrokenPipe
                | io::ErrorKind::ConnectionReset
        )
    });
    if gone {
        error.context(
            "the application closed its connection; a `protocol stop:` line in its log \
             means this release cannot run the next height",
        )
    } else {
        error
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn only_small_consensus_send_buffers_grow_on_open() {
        for (role, initial) in [
            (wire::Role::Consensus, 4096),
            // Linux reports twice the request, including at the threshold.
            (wire::Role::Consensus, 32 * 1024),
            (wire::Role::Consensus, 64 * 1024),
            (wire::Role::Consensus, 104 * 1024),
            (wire::Role::Consensus, 192 * 1024),
            (wire::Role::Consensus, 512 * 1024),
            (wire::Role::Admission, 4096),
            (wire::Role::Read, 4096),
        ] {
            let (client, mut server) = UnixStream::pair().unwrap();
            set_socket_send_buffer_size(&client, initial).unwrap();
            let before = socket_send_buffer_size(&client).unwrap();
            // Ask the kernel for the expected value: it may cap or double the request.
            set_socket_send_buffer_size(&server, 256 * 1024).unwrap();
            let target = socket_send_buffer_size(&server).unwrap();
            let hello = wire::Open {
                version: VERSION,
                role: role as i32,
            };
            let response = wire::Response {
                value: Some(response::Value::Open(hello)),
            };
            server
                .write_all(&response.encode_length_delimited_to_vec())
                .await
                .unwrap();
            let connection = Connection::open(client, role).await.unwrap();
            let after = socket_send_buffer_size(&connection.stream).unwrap();
            if role == wire::Role::Consensus && before < 64 * 1024 {
                assert_eq!(after, target);
            } else {
                assert_eq!(after, before);
            }
        }
    }

    /// What a slow answer leaves in the log.
    fn logged(answer: Duration) -> String {
        let log = tempfile::NamedTempFile::new().unwrap();
        let subscriber = tracing_subscriber::fmt()
            .with_ansi(false)
            .with_writer(std::sync::Mutex::new(log.reopen().unwrap()))
            .finish();
        let _guard = tracing::subscriber::set_default(subscriber);
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .start_paused(true)
            .build()
            .unwrap();
        let value = runtime.block_on(watched("finalize_block", async {
            sleep(answer).await;
            7
        }));
        assert_eq!(value, 7);
        std::fs::read_to_string(log.path()).unwrap()
    }

    #[test]
    fn an_application_that_does_not_answer_shows_in_the_log() {
        let log = logged(Duration::from_secs(62));
        assert!(
            log.contains("WARN") && log.contains("the application has not answered yet"),
            "{log}"
        );
        assert!(
            log.contains("operation=\"finalize_block\" waited=10s"),
            "{log}"
        );
        assert!(log.contains("the application answered"), "{log}");
        assert!(log.contains("waited=62s"), "{log}");
        assert_eq!(logged(Duration::from_millis(9_900)), "");
    }

    #[tokio::test]
    async fn reads_length_delimited_response_from_one_persistent_connection() {
        let (client, mut server) = UnixStream::pair().unwrap();
        let replies = [(42, 150), (43, 1_100_000)];
        let server = tokio::spawn(async move {
            for (height, size_bytes) in replies {
                let size = server.read_u8().await.unwrap() as usize;
                let mut request = vec![0; size];
                server.read_exact(&mut request).await.unwrap();
                assert!(matches!(
                    wire::Request::decode(request.as_slice()).unwrap().value,
                    Some(request::Value::Info(_))
                ));
                let response = wire::Response {
                    value: Some(response::Value::Info(wire::ApplicationInfo {
                        info: Some(wire::ResponseInfo {
                            data: "a".repeat(size_bytes),
                            last_block_height: height,
                            ..Default::default()
                        }),
                        committed_block_id: Vec::new(),
                        chain_id: "local".into(),
                        time_nanos: 10,
                    })),
                };
                server
                    .write_all(&response.encode_length_delimited_to_vec())
                    .await
                    .unwrap();
            }
        });
        let mut application = Application {
            connection: Connection {
                stream: client,
                failed: false,
            },
            socket: PathBuf::new(),
        };
        for (height, size_bytes) in replies {
            let response = application
                .info(wire::RequestInfo::default())
                .await
                .unwrap()
                .info
                .unwrap();
            assert_eq!(response.last_block_height, height);
            assert_eq!(response.data.len(), size_bytes);
        }
        server.await.unwrap();
    }

    async fn truncated_reply(request: request::Value, size: usize) -> anyhow::Error {
        let (stream, mut server) = UnixStream::pair().unwrap();
        let mut connection = Connection {
            stream,
            failed: false,
        };
        let mut prefix = Vec::new();
        prost::encode_length_delimiter(size, &mut prefix).unwrap();
        server.write_all(&prefix).await.unwrap();
        server.shutdown().await.unwrap();
        connection.call(request).await.unwrap_err()
    }

    #[tokio::test]
    async fn only_finalization_can_return_more_than_the_request_budget() {
        let finalize = || request::Value::FinalizeBlock(wire::FinalizeBlock::default());
        let info = || request::Value::Info(wire::RequestInfo::default());
        // A permitted length gets as far as reading the omitted body.
        for (request, size) in [(info(), MAX_FRAME), (finalize(), i32::MAX as usize)] {
            let error = truncated_reply(request, size).await;
            assert_eq!(
                error.downcast_ref::<io::Error>().map(io::Error::kind),
                Some(io::ErrorKind::UnexpectedEof),
                "{error}"
            );
        }
        for (request, size) in [(info(), MAX_FRAME + 1), (finalize(), i32::MAX as usize + 1)] {
            let error = truncated_reply(request, size).await;
            assert_eq!(
                error.to_string(),
                "application response exceeds frame limit"
            );
        }
    }

    #[tokio::test]
    async fn broken_frame_permanently_closes_the_application_transport() {
        let (client, mut server) = UnixStream::pair().unwrap();
        server.write_all(&[0x80; 5]).await.unwrap();
        let mut application = Application {
            connection: Connection {
                stream: client,
                failed: false,
            },
            socket: PathBuf::new(),
        };
        assert!(
            application
                .info(wire::RequestInfo::default())
                .await
                .unwrap_err()
                .to_string()
                .contains("invalid application response length")
        );
        assert!(
            application
                .info(wire::RequestInfo::default())
                .await
                .unwrap_err()
                .to_string()
                .contains("transport failed earlier")
        );
    }

    #[tokio::test]
    async fn admission_continues_after_the_application_closes_its_stream() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("app.sock");
        let listener = tokio::net::UnixListener::bind(&path).unwrap();
        // Each stream answers one check. The bytes `bad` close it instead.
        async fn answer(stream: UnixStream) -> Result<()> {
            let mut peer = Connection {
                stream,
                failed: false,
            };
            for _ in 0..2 {
                let mut frame = vec![0; peer.read_length(MAX_FRAME).await?];
                peer.stream.read_exact(&mut frame).await?;
                let value = match wire::Request::decode(&frame[..])?.value {
                    Some(request::Value::Open(open)) => response::Value::Open(open),
                    Some(request::Value::CheckTx(check)) if check.tx != b"bad" => {
                        response::Value::CheckTx(wire::ResponseCheckTx::default())
                    }
                    _ => break,
                };
                let reply = wire::Response { value: Some(value) };
                let reply = reply.encode_length_delimited_to_vec();
                peer.stream.write_all(&reply).await?;
            }
            Ok(())
        }
        tokio::spawn(async move {
            while let Ok((stream, _)) = listener.accept().await {
                tokio::spawn(answer(stream));
            }
        });
        let mut admission = Application::connect(&path)
            .await
            .unwrap()
            .admission()
            .await
            .unwrap();
        for tx in [b"one", b"two", b"bad", b"six", b"ten"] {
            let check = wire::RequestCheckTx {
                tx: tx.to_vec(),
                ..Default::default()
            };
            assert_eq!(admission.check_tx(check).await.is_ok(), tx != b"bad");
        }
    }

    async fn error_reply(error: &str) -> anyhow::Error {
        let (stream, mut server) = UnixStream::pair().unwrap();
        let mut connection = Connection {
            stream,
            failed: false,
        };
        let reply = wire::Response {
            value: Some(response::Value::Error(error.into())),
        };
        server
            .write_all(&reply.encode_length_delimited_to_vec())
            .await
            .unwrap();
        let request = request::Value::CommitBlock(wire::CommitBlock::default());
        connection.call(request).await.unwrap_err()
    }

    #[tokio::test]
    async fn an_application_protocol_stop_is_typed_and_other_refusals_are_not() {
        let stop = error_reply("protocol stop: the chain runs protocol 2 from height 9").await;
        assert_eq!(
            crate::protocol::stop_of(&stop).unwrap().0,
            "protocol stop: the chain runs protocol 2 from height 9"
        );
        let other = error_reply("wrong parent checkpoint").await;
        assert!(crate::protocol::stop_of(&other).is_none());
        assert_eq!(
            other.to_string(),
            "application rejected request: wrong parent checkpoint"
        );
    }

    #[tokio::test]
    async fn a_closed_application_connection_says_where_to_look() {
        let (stream, server) = UnixStream::pair().unwrap();
        drop(server);
        let mut connection = Connection {
            stream,
            failed: false,
        };
        let request = request::Value::CommitBlock(wire::CommitBlock::default());
        let error = connection.call(request).await.unwrap_err();
        assert!(
            format!("{error:#}").starts_with("the application closed its connection"),
            "{error:#}"
        );
    }

    #[test]
    fn decoder_borrows_contiguous_receipt_data() {
        let original = wire::ResponseFinalizeBlock {
            tx_results: vec![wire::ExecTxResult {
                data: Bytes::from_static(b"first receipt"),
                ..Default::default()
            }],
            ..Default::default()
        };
        let reply_body = original.encode_to_vec();
        let reply = wire::Response {
            value: Some(response::Value::FinalizeBlock(original)),
        };
        let payload = reply.encode_to_vec();
        let allocation = payload.as_ptr_range();
        let Some(response::Value::FinalizeBlock(decoded)) =
            Connection::decode_response(payload).unwrap().value
        else {
            panic!("expected a finalized block")
        };
        let data = &decoded.tx_results[0].data;
        assert_eq!(data.as_ref(), b"first receipt");
        assert!(allocation.contains(&data.as_ptr()));
        assert_eq!(decoded.encode_to_vec(), reply_body);
    }
}

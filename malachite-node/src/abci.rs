use std::io;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail, ensure};
use prost::Message;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;
use tokio::time::{sleep, timeout};

#[allow(dead_code)]
pub mod tendermint {
    pub mod abci {
        include!(concat!(env!("OUT_DIR"), "/tendermint.abci.rs"));
    }
    pub mod types {
        include!(concat!(env!("OUT_DIR"), "/tendermint.types.rs"));
    }
    pub mod crypto {
        include!(concat!(env!("OUT_DIR"), "/tendermint.crypto.rs"));
    }
}

mod xian {
    pub mod malachite {
        pub mod v1 {
            include!(concat!(env!("OUT_DIR"), "/xian.malachite.v1.rs"));
        }
    }
}

use native::{request, response};
pub use tendermint::abci as wire;
pub use xian::malachite::v1 as native;

const VERSION: u32 = 1;
const MAX_FRAME: usize = 96 * 1024 * 1024;
const OPEN_TIMEOUT: Duration = Duration::from_secs(5);
const READ_TIMEOUT: Duration = Duration::from_secs(10);

pub struct Application {
    connection: Connection,
    socket: PathBuf,
}

/// A dedicated stream with no consensus operations.
pub struct Admission(Connection);

pub struct ReadApplication {
    socket: PathBuf,
}

struct Connection {
    stream: UnixStream,
    failed: bool,
}

macro_rules! methods {
    ($($method:ident: $variant:ident ($request:ty) -> $response:ty),* $(,)?) => {
        $(
            pub async fn $method(&mut self, req: $request) -> Result<$response> {
                let started = Instant::now();
                match self.call(request::Value::$variant(req)).await? {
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
            Connection::open(stream, native::Role::Consensus),
        )
        .await
        .context("timed out negotiating the application consensus connection")??;
        Ok(Self {
            connection,
            socket: path.to_owned(),
        })
    }

    pub async fn admission(&self) -> Result<Admission> {
        let connection = timeout(OPEN_TIMEOUT, async {
            let stream = UnixStream::connect(&self.socket).await?;
            Connection::open(stream, native::Role::Admission).await
        })
        .await
        .context("timed out opening the application admission connection")??;
        Ok(Admission(connection))
    }

    pub fn reader(&self) -> ReadApplication {
        ReadApplication {
            socket: self.socket.clone(),
        }
    }

    pub async fn chain_info(&mut self, chain_id: &str) -> Result<native::ApplicationInfo> {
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
        checkpoint: native::Checkpoint,
        block_id: [u8; 32],
    ) -> Result<()> {
        let request = native::CommitBlock {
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
        info: Info(wire::RequestInfo) -> native::ApplicationInfo,
        init_chain: InitChain(wire::RequestInitChain) -> wire::ResponseInitChain,
        prepare_proposal: PrepareProposal(wire::RequestPrepareProposal) -> wire::ResponsePrepareProposal,
        process_proposal: ProcessProposal(wire::RequestProcessProposal) -> wire::ResponseProcessProposal,
        finalize_block: FinalizeBlock(native::FinalizeBlock) -> wire::ResponseFinalizeBlock,
        commit_block: CommitBlock(native::CommitBlock) -> native::Checkpoint,
        recheck_batch: RecheckBatch(native::RecheckBatch) -> native::RecheckResult,
    }
}

impl Admission {
    async fn call(&mut self, value: request::Value) -> Result<response::Value> {
        self.0.call(value).await
    }

    methods! {
        check_tx: CheckTx(wire::RequestCheckTx) -> wire::ResponseCheckTx,
    }
}

impl ReadApplication {
    async fn call(&self, value: request::Value) -> Result<response::Value> {
        timeout(READ_TIMEOUT, async {
            let stream = UnixStream::connect(&self.socket).await?;
            let mut connection = Connection::open(stream, native::Role::Read).await?;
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
    async fn open(stream: UnixStream, role: native::Role) -> Result<Self> {
        let mut connection = Self {
            stream,
            failed: false,
        };
        let open = native::Open {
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
        ensure!(!self.failed, "application transport failed earlier");
        let request = native::Request { value: Some(value) };
        ensure!(
            request.encoded_len() <= MAX_FRAME,
            "application request exceeds frame limit"
        );
        // A canceled exchange can leave an unread reply on the stream.
        self.failed = true;
        let envelope = self.exchange(request).await?;
        self.failed = false;
        match envelope.value {
            Some(response::Value::Error(error)) => {
                bail!("application rejected request: {error}")
            }
            Some(value) => Ok(value),
            None => bail!("application returned an empty envelope"),
        }
    }

    async fn exchange(&mut self, request: native::Request) -> Result<native::Response> {
        self.stream
            .write_all(&request.encode_length_delimited_to_vec())
            .await?;
        let size = self.read_length().await?;
        let mut payload = vec![0; size];
        self.stream.read_exact(&mut payload).await?;
        Ok(native::Response::decode(payload.as_slice())?)
    }

    async fn read_length(&mut self) -> Result<usize> {
        let mut length = 0;
        for shift in (0..35).step_by(7) {
            let byte = self.stream.read_u8().await?;
            length |= usize::from(byte & 0x7f) << shift;
            if byte < 0x80 {
                ensure!(
                    length <= MAX_FRAME,
                    "application response exceeds frame limit"
                );
                return Ok(length);
            }
        }
        bail!("invalid application response length");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn reads_length_delimited_response_from_one_persistent_connection() {
        let (client, mut server) = UnixStream::pair().unwrap();
        let server = tokio::spawn(async move {
            for height in [42, 43] {
                let size = server.read_u8().await.unwrap() as usize;
                let mut request = vec![0; size];
                server.read_exact(&mut request).await.unwrap();
                assert!(matches!(
                    native::Request::decode(request.as_slice()).unwrap().value,
                    Some(request::Value::Info(_))
                ));
                let response = native::Response {
                    value: Some(response::Value::Info(native::ApplicationInfo {
                        info: Some(wire::ResponseInfo {
                            data: "a".repeat(150),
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
        for height in [42, 43] {
            let response = application
                .info(wire::RequestInfo::default())
                .await
                .unwrap()
                .info
                .unwrap();
            assert_eq!(response.last_block_height, height);
            assert_eq!(response.data.len(), 150);
        }
        server.await.unwrap();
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
}

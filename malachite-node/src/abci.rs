use std::io;
use std::path::Path;
use std::time::Duration;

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

pub use tendermint::abci as wire;
use wire::{request, response};

const MAX_FRAME: usize = 96 * 1024 * 1024;

pub struct Application {
    stream: UnixStream,
    failed: bool,
}

macro_rules! methods {
    ($($method:ident: $variant:ident ($request:ident) -> $response:ident),* $(,)?) => {
        $(
            pub async fn $method(&mut self, req: wire::$request) -> Result<wire::$response> {
                match self.call(request::Value::$variant(req)).await? {
                    response::Value::$variant(value) => Ok(value),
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
        Ok(Self {
            stream,
            failed: false,
        })
    }

    async fn call(&mut self, value: request::Value) -> Result<response::Value> {
        ensure!(!self.failed, "application transport failed earlier");
        let request = wire::Request { value: Some(value) };
        ensure!(
            request.encoded_len() <= MAX_FRAME,
            "application request exceeds frame limit"
        );
        // A canceled exchange can leave an unread reply on the stream.
        self.failed = true;
        let envelope = self.exchange(request).await?;
        self.failed = false;
        match envelope.value {
            Some(response::Value::Exception(error)) => {
                bail!("application rejected request: {}", error.error)
            }
            Some(value) => Ok(value),
            None => bail!("application returned an empty envelope"),
        }
    }

    async fn exchange(&mut self, request: wire::Request) -> Result<wire::Response> {
        self.stream
            .write_all(&request.encode_length_delimited_to_vec())
            .await?;
        let size = self.read_length().await?;
        let mut payload = vec![0; size];
        self.stream.read_exact(&mut payload).await?;
        Ok(wire::Response::decode(payload.as_slice())?)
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

    methods! {
        info: Info(RequestInfo) -> ResponseInfo,
        init_chain: InitChain(RequestInitChain) -> ResponseInitChain,
        check_tx: CheckTx(RequestCheckTx) -> ResponseCheckTx,
        prepare_proposal: PrepareProposal(RequestPrepareProposal) -> ResponsePrepareProposal,
        process_proposal: ProcessProposal(RequestProcessProposal) -> ResponseProcessProposal,
        finalize_block: FinalizeBlock(RequestFinalizeBlock) -> ResponseFinalizeBlock,
        commit: Commit(RequestCommit) -> ResponseCommit,
        query: Query(RequestQuery) -> ResponseQuery,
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
                    wire::Request::decode(request.as_slice()).unwrap().value,
                    Some(request::Value::Info(_))
                ));
                let response = wire::Response {
                    value: Some(response::Value::Info(wire::ResponseInfo {
                        data: "a".repeat(150),
                        last_block_height: height,
                        ..Default::default()
                    })),
                };
                server
                    .write_all(&response.encode_length_delimited_to_vec())
                    .await
                    .unwrap();
            }
        });
        let mut application = Application {
            stream: client,
            failed: false,
        };
        for height in [42, 43] {
            let response = application
                .info(wire::RequestInfo::default())
                .await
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
            stream: client,
            failed: false,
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

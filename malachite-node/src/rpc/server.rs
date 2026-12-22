//! HTTP connections, and the share of the node one client can hold.
use std::io;
use std::pin::Pin;
use std::task::{Context, Poll};

use axum::body::{Body, Bytes, to_bytes};
use axum::extract::{DefaultBodyLimit, Request};
use axum::middleware::{Next, from_fn_with_state};
use axum::response::{IntoResponse, Response};
use hyper::server::conn::http1;
use hyper_util::rt::{TokioIo, TokioTimer};
use hyper_util::service::TowerToHyperService;
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::net::TcpStream;
use tokio::time::{Sleep, sleep};

use super::*;

/// Bodies up to this size do not count against `body_bytes`, so ordinary
/// transactions and status reads pass while large bodies are refused.
const SMALL_BODY: usize = 64 * 1024;

#[derive(Clone, Copy)]
pub(super) struct Limits {
    /// Further clients wait in the kernel's backlog and use no file handle.
    pub connections: usize,
    /// Large request and reply bodies held at the same time.
    pub body_bytes: usize,
    /// Longest wait for the next request head. It exceeds the 60 seconds that
    /// common proxies keep an idle connection, so the proxy closes first.
    pub idle: Duration,
    /// Longest time to receive one request body, and longest time a reply
    /// makes no progress.
    pub stall: Duration,
}

pub(super) const LIMITS: Limits = Limits {
    connections: 512,
    body_bytes: 256 * 1024 * 1024,
    idle: Duration::from_secs(75),
    stall: Duration::from_secs(30),
};

/// `LIMITS` for a process that may open `files` file handles. Clients get at
/// most half of them: consensus, the relay, the stores and the application
/// connections need the rest.
pub(super) fn client_limits(files: Option<u64>) -> Limits {
    let half = files.map_or(usize::MAX, |files| {
        usize::try_from(files / 2).unwrap_or(usize::MAX)
    });
    Limits {
        connections: LIMITS.connections.min(half),
        ..LIMITS
    }
}

pub(super) async fn serve(listener: TcpListener, router: Router, limits: Limits) -> io::Result<()> {
    let budget = Arc::new(Semaphore::new(limits.body_bytes));
    let router = router
        .layer(DefaultBodyLimit::disable())
        .layer(from_fn_with_state((budget, limits), bounded_bodies));
    let connections = Arc::new(Semaphore::new(limits.connections));
    loop {
        let permit = Arc::clone(&connections)
            .acquire_owned()
            .await
            .map_err(io::Error::other)?;
        let (stream, peer) = crate::gossip::accept(|cx| listener.poll_accept(cx)).await;
        let connection = Connection {
            stream,
            stall: limits.stall,
            stalled: None,
            _permit: permit,
        };
        let service = TowerToHyperService::new(router.clone());
        tokio::spawn(async move {
            let served = http1::Builder::new()
                .timer(TokioTimer::new())
                .header_read_timeout(limits.idle)
                .serve_connection(TokioIo::new(connection), service)
                .with_upgrades()
                .await;
            if let Err(error) = served {
                tracing::debug!(%peer, %error, "RPC connection ended");
            }
        });
    }
}

type Budget = (Arc<Semaphore>, Limits);

async fn bounded_bodies(
    State((budget, limits)): State<Budget>,
    request: Request,
    next: Next,
) -> Response {
    let (parts, body) = request.into_parts();
    let announced = HttpBody::size_hint(&body)
        .upper()
        .map_or(MAX_BODY_BYTES, |bytes| {
            usize::try_from(bytes).unwrap_or(usize::MAX)
        });
    if announced > MAX_BODY_BYTES {
        return refuse(StatusCode::PAYLOAD_TOO_LARGE, "request body is too large");
    }
    let Ok(_held) = reserve(&budget, limits, announced) else {
        return refuse(StatusCode::SERVICE_UNAVAILABLE, "too many large requests");
    };
    let body = if announced == 0 {
        body
    } else {
        match timeout(limits.stall, to_bytes(body, MAX_BODY_BYTES)).await {
            Ok(Ok(bytes)) => Body::from(bytes),
            Ok(Err(_)) => return refuse(StatusCode::BAD_REQUEST, "request body is unreadable"),
            Err(_) => return refuse(StatusCode::REQUEST_TIMEOUT, "request body was not received"),
        }
    };
    let (parts, body) = next
        .run(Request::from_parts(parts, body))
        .await
        .into_parts();
    let Some(length) = HttpBody::size_hint(&body)
        .exact()
        .and_then(|bytes| usize::try_from(bytes).ok())
        .filter(|bytes| *bytes > SMALL_BODY)
    else {
        return Response::from_parts(parts, body);
    };
    let Ok(permit) = reserve(&budget, limits, length) else {
        return refuse(StatusCode::SERVICE_UNAVAILABLE, "too many large replies");
    };
    match to_bytes(body, length).await {
        // The bytes own the permit: it returns once they are on the wire.
        Ok(bytes) => Response::from_parts(parts, Bytes::from_owner(Held(bytes, permit)).into()),
        Err(_) => refuse(StatusCode::INTERNAL_SERVER_ERROR, "reply is unreadable"),
    }
}

/// A body larger than the whole budget takes all of it, so it is still served.
fn reserve(
    budget: &Arc<Semaphore>,
    limits: Limits,
    bytes: usize,
) -> Result<Option<OwnedSemaphorePermit>, tokio::sync::TryAcquireError> {
    if bytes <= SMALL_BODY {
        return Ok(None);
    }
    let permits = u32::try_from(bytes.min(limits.body_bytes)).unwrap_or(u32::MAX);
    Arc::clone(budget).try_acquire_many_owned(permits).map(Some)
}

fn refuse(status: StatusCode, reason: &str) -> Response {
    RpcError {
        status,
        ..RpcError::new(-32600, "Invalid request", reason)
    }
    .reply(Value::Null)
    .into_response()
}

struct Held(Bytes, #[allow(dead_code)] Option<OwnedSemaphorePermit>);

impl AsRef<[u8]> for Held {
    fn as_ref(&self) -> &[u8] {
        &self.0
    }
}

/// Ends the connection of a client that stops reading its reply. Quiet reads
/// stay open: websockets and commit waiters are silent by design.
struct Connection {
    stream: TcpStream,
    stall: Duration,
    stalled: Option<Pin<Box<Sleep>>>,
    _permit: OwnedSemaphorePermit,
}

impl Connection {
    fn progress(
        &mut self,
        cx: &mut Context<'_>,
        write: Poll<io::Result<usize>>,
    ) -> Poll<io::Result<usize>> {
        if write.is_ready() {
            self.stalled = None;
            return write;
        }
        let stall = self.stall;
        self.stalled
            .get_or_insert_with(|| Box::pin(sleep(stall)))
            .as_mut()
            .poll(cx)
            .map(|()| Err(io::ErrorKind::TimedOut.into()))
    }
}

impl AsyncRead for Connection {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buffer: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_read(cx, buffer)
    }
}

impl AsyncWrite for Connection {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bytes: &[u8],
    ) -> Poll<io::Result<usize>> {
        let write = Pin::new(&mut self.stream).poll_write(cx, bytes);
        self.progress(cx, write)
    }

    fn poll_write_vectored(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buffers: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        let write = Pin::new(&mut self.stream).poll_write_vectored(cx, buffers);
        self.progress(cx, write)
    }

    fn is_write_vectored(&self) -> bool {
        self.stream.is_write_vectored()
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_flush(cx)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_shutdown(cx)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    const LARGE: usize = 32 * 1024 * 1024;

    async fn start(limits: Limits) -> std::net::SocketAddr {
        let router = Router::new()
            .route("/small", get(async || "ok"))
            .route("/large", get(async || vec![b'x'; LARGE]))
            .route("/echo", post(async |body: Bytes| body.len().to_string()));
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(serve(listener, router, limits));
        addr
    }

    async fn open(addr: std::net::SocketAddr, head: &str) -> TcpStream {
        let mut stream = TcpStream::connect(addr).await.unwrap();
        stream.write_all(head.as_bytes()).await.unwrap();
        stream
    }

    /// The status and body of a request that asks for the connection to close.
    async fn fetch(addr: std::net::SocketAddr, head: &str, body: &[u8]) -> (u16, String) {
        let mut stream = open(addr, head).await;
        // A refused request may be answered before its body is taken.
        let _ = stream.write_all(body).await;
        let mut reply = Vec::new();
        let _ = stream.read_to_end(&mut reply).await;
        let text = String::from_utf8(reply).unwrap();
        let status = text.split(' ').nth(1).unwrap().parse().unwrap();
        (status, text.split_once("\r\n\r\n").unwrap().1.to_owned())
    }

    const SMALL: &str = "GET /small HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n";
    const GET_LARGE: &str = "GET /large HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n";

    fn post_head(length: usize) -> String {
        format!(
            "POST /echo HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Length: {length}\r\n\r\n"
        )
    }

    async fn within<T>(seconds: u64, work: impl Future<Output = T>) -> T {
        timeout(Duration::from_secs(seconds), work)
            .await
            .expect("server did not answer in time")
    }

    #[tokio::test]
    async fn clients_over_the_connection_limit_wait_until_an_idle_one_is_closed() {
        let limits = Limits {
            connections: 2,
            idle: Duration::from_millis(600),
            ..LIMITS
        };
        let addr = start(limits).await;
        let begun = std::time::Instant::now();
        let mut silent = open(addr, "").await;
        let mut partial = open(addr, "GET /small HT").await;
        let waiting = tokio::spawn(fetch(addr, SMALL, b""));
        tokio::time::sleep(Duration::from_millis(200)).await;
        assert!(!waiting.is_finished(), "served over the connection limit");
        assert_eq!(within(5, waiting).await.unwrap(), (200, "ok".into()));
        assert!(begun.elapsed() >= limits.idle);
        for idle in [&mut silent, &mut partial] {
            within(5, idle.read_to_end(&mut Vec::new())).await.unwrap();
        }
    }

    #[test]
    fn clients_get_at_most_half_of_the_file_handles() {
        for (files, connections) in [
            (None, 512),
            (Some(u64::MAX), 512),
            (Some(1024), 512),
            (Some(256), 128),
        ] {
            assert_eq!(client_limits(files).connections, connections, "{files:?}");
        }
    }

    #[tokio::test]
    async fn an_answered_connection_is_closed_once_it_is_idle() {
        let addr = start(Limits {
            idle: Duration::from_millis(400),
            ..LIMITS
        })
        .await;
        let keep_alive = "GET /small HTTP/1.1\r\nHost: x\r\n\r\n";
        let mut client = open(addr, keep_alive).await;
        let mut reply = [0; 512];
        for _ in 0..3 {
            let size = within(5, client.read(&mut reply)).await.unwrap();
            assert!(reply[..size].ends_with(b"ok"));
            tokio::time::sleep(Duration::from_millis(200)).await;
            client.write_all(keep_alive.as_bytes()).await.unwrap();
        }
        let mut rest = Vec::new();
        within(5, client.read_to_end(&mut rest)).await.unwrap();
        assert!(rest.ends_with(b"ok"), "the last request was not answered");
    }

    #[tokio::test]
    async fn an_unread_reply_holds_the_byte_budget_until_the_client_stalls() {
        let addr = start(Limits {
            body_bytes: LARGE + 1,
            stall: Duration::from_millis(1500),
            ..LIMITS
        })
        .await;
        let mut slow = open(addr, GET_LARGE).await;
        // The first bytes prove that this reply holds its budget.
        slow.read_exact(&mut [0; 16]).await.unwrap();
        let (status, reply) = within(5, fetch(addr, GET_LARGE, b"")).await;
        assert_eq!(status, 503, "{reply}");
        assert_eq!(within(5, fetch(addr, SMALL, b"")).await, (200, "ok".into()));

        tokio::time::sleep(Duration::from_millis(2000)).await;
        let (status, reply) = within(5, fetch(addr, GET_LARGE, b"")).await;
        assert_eq!((status, reply.len()), (200, LARGE));
        let mut rest = Vec::new();
        let _ = within(5, slow.read_to_end(&mut rest)).await;
        assert!(rest.len() < LARGE, "a stalled reply was still delivered");
    }

    #[tokio::test]
    async fn a_reply_larger_than_the_budget_is_served_alone() {
        let addr = start(Limits {
            body_bytes: LARGE / 2,
            ..LIMITS
        })
        .await;
        for _ in 0..2 {
            let (status, reply) = within(5, fetch(addr, GET_LARGE, b"")).await;
            assert_eq!((status, reply.len()), (200, LARGE));
        }
    }

    #[tokio::test]
    async fn an_unfinished_request_body_holds_the_byte_budget_until_its_deadline() {
        let addr = start(Limits {
            body_bytes: MAX_BODY_BYTES,
            stall: Duration::from_millis(800),
            ..LIMITS
        })
        .await;
        let mut slow = open(addr, &post_head(MAX_BODY_BYTES)).await;
        tokio::time::sleep(Duration::from_millis(200)).await;
        let body = vec![b'x'; SMALL_BODY + 1];
        let large = post_head(body.len());
        assert_eq!(within(5, fetch(addr, &large, &body)).await.0, 503);
        let small = within(5, fetch(addr, &post_head(SMALL_BODY), &body[1..])).await;
        assert_eq!(small, (200, SMALL_BODY.to_string()));

        let mut refused = String::new();
        within(5, slow.read_to_string(&mut refused)).await.unwrap();
        assert!(refused.starts_with("HTTP/1.1 408 "), "{refused}");
        assert_eq!(within(5, fetch(addr, &large, &body)).await.0, 200);
    }

    #[tokio::test]
    async fn a_request_body_over_the_limit_is_refused_before_it_is_read() {
        let addr = start(LIMITS).await;
        let over = within(5, fetch(addr, &post_head(MAX_BODY_BYTES + 1), b"")).await;
        assert_eq!(over.0, 413);
        let body = vec![b'x'; MAX_BODY_BYTES];
        let full = within(5, fetch(addr, &post_head(MAX_BODY_BYTES), &body)).await;
        assert_eq!(full, (200, MAX_BODY_BYTES.to_string()));

        let chunk = format!("{:x}\r\n", MAX_BODY_BYTES + 1);
        let head = "POST /echo HTTP/1.1\r\nHost: x\r\nConnection: close\r\nTransfer-Encoding: chunked\r\n\r\n";
        let mut chunked = chunk.into_bytes();
        chunked.extend(vec![b'x'; MAX_BODY_BYTES + 1]);
        chunked.extend(b"\r\n0\r\n\r\n");
        assert_ne!(within(5, fetch(addr, head, &chunked)).await.0, 200);
    }
}

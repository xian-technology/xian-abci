use std::collections::BTreeSet;
use std::future::{Future, poll_fn};
use std::io;
use std::net::SocketAddr;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::{Duration, Instant};

use bytes::Bytes;
use futures_util::future::Fuse;
use tokio::io::{AsyncReadExt, AsyncWriteExt, BufWriter};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{Semaphore, SemaphorePermit, broadcast};
use tokio::task::JoinSet;
use tokio::time::{sleep, timeout};

use crate::compact::{Cache, Key, MIN_BODY, Pull};
use crate::peer_tls::Link;
use crate::store::tx_hash;
const ANNOUNCE: u32 = u32::MAX;

#[derive(Clone)]
pub struct Relay {
    transport: Link,
    cache: Cache,
}
impl Relay {
    pub fn new(transport: Link, cache: Cache) -> Self {
        Self { transport, cache }
    }
}

#[cfg(test)]
impl<T: Into<Link>> From<T> for Relay {
    fn from(link: T) -> Self {
        Self::new(link.into(), Cache::default())
    }
}

const PROTOCOL: &[u8; 8] = b"XIANTX02";
const HELLO_SIZE: usize = PROTOCOL.len() + 32;
const ADDITIONAL_INBOUND_CONNECTIONS: usize = 16;
const MAX_INBOUND_FRAMES: usize = 16;
const MAX_OUTBOUND_SNAPSHOTS: usize = 8;
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);
const IO_TIMEOUT: Duration = Duration::from_secs(30);
const RETRY_DELAY: Duration = Duration::from_millis(500);
const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(10);
const RELAY_BUFFER: usize = 16 * 1024;
const MAX_BATCH_FRAMES: usize = 16;
const LIVE_FRAMES_PER_SAMPLE: usize = 1024;
const PERF_TARGET: &str = "xian_malachite::perf";

/// Only the authenticated roster can identify an inbound relay's return
/// address. Never accept this routing hint from the wire or the RPC client.
#[derive(Clone, Debug)]
pub struct RelayTx {
    pub raw: Bytes,
    source: Option<SocketAddr>,
}

impl From<Bytes> for RelayTx {
    fn from(raw: Bytes) -> Self {
        Self { raw, source: None }
    }
}

/// Relay admitted transactions to static peers and feed received transactions
/// into local admission. A bounded broadcast queue decouples admission from
/// slow peers. After an interrupted stream, send the current pending queue
/// before live traffic to recover transactions still eligible for inclusion.
pub async fn run<Snapshot, Submit, Submission>(
    listener: TcpListener,
    peers: Vec<SocketAddr>,
    link: Relay,
    outbound: broadcast::Sender<RelayTx>,
    max_tx_bytes: usize,
    snapshot: Snapshot,
    submit: Submit,
) -> io::Result<()>
where
    Snapshot: Fn() -> Vec<Bytes> + Send + Sync + 'static,
    Submit: Fn(RelayTx) -> Submission + Send + Sync + 'static,
    Submission: Future<Output = ()> + Send + 'static,
{
    let max_tx_bytes = u32::try_from(max_tx_bytes)
        .map_err(|_| io::Error::other("transaction size exceeds gossip frame range"))?;
    let snapshot = Arc::new(snapshot);
    let submit = Arc::new(submit);
    let peers: BTreeSet<_> = peers.into_iter().collect();
    let permits = Arc::new(Semaphore::new(
        link.transport.inbound_peers(peers.len()) + ADDITIONAL_INBOUND_CONNECTIONS,
    ));
    let frame_budget = Arc::new(Semaphore::new(MAX_INBOUND_FRAMES));
    let snapshot_budget = Arc::new(Semaphore::new(MAX_OUTBOUND_SNAPSHOTS));
    let mut tasks = JoinSet::new();
    for peer in peers {
        tasks.spawn(relay_peer(
            peer,
            link.clone(),
            outbound.clone(),
            snapshot.clone(),
            snapshot_budget.clone(),
        ));
    }

    loop {
        tokio::select! {
            (stream, peer) = accept(|cx| listener.poll_accept(cx)) => {
                let Ok(permit) = permits.clone().try_acquire_owned() else {
                    continue;
                };
                let link = link.clone();
                let submit = submit.clone();
                let frame_budget = frame_budget.clone();
                tasks.spawn(async move {
                    let _permit = permit;
                    if let Err(error) = receive_peer(stream, link, max_tx_bytes, &frame_budget, &*submit).await {
                        tracing::debug!(%peer, %error, "Transaction stream ended");
                    }
                });
            }
            result = tasks.join_next(), if !tasks.is_empty() => {
                if let Some(result) = result {
                    result.map_err(io::Error::other)?;
                }
            }
        }
    }
}

/// The next connection of a listener. A client can cause every accept error, by
/// using up file handles or resetting early, so none of them may end the process.
pub(crate) async fn accept<T>(
    mut listener: impl FnMut(&mut Context<'_>) -> Poll<io::Result<T>>,
) -> T {
    loop {
        match poll_fn(&mut listener).await {
            Ok(connection) => return connection,
            Err(error) => tracing::warn!(%error, "Could not accept a connection"),
        }
        sleep(RETRY_DELAY).await;
    }
}

async fn relay_peer(
    peer: SocketAddr,
    link: Relay,
    outbound: broadcast::Sender<RelayTx>,
    snapshot: Arc<impl Fn() -> Vec<Bytes>>,
    snapshot_budget: Arc<Semaphore>,
) {
    loop {
        if let Err(error) = send_to_peer(peer, &link, &outbound, &*snapshot, &snapshot_budget).await
        {
            tracing::debug!(%peer, %error, "Retrying transaction stream");
        }
        sleep(RETRY_DELAY).await;
    }
}

async fn send_to_peer(
    peer: SocketAddr,
    link: &Relay,
    outbound: &broadcast::Sender<RelayTx>,
    snapshot: &impl Fn() -> Vec<Bytes>,
    snapshot_budget: &Semaphore,
) -> io::Result<()> {
    let mut stream = timeout(HANDSHAKE_TIMEOUT, connect_peer(peer, &link.transport)).await??;
    // Slow peers may otherwise pin different generations of the pending
    // queue. Reserve a snapshot slot only after the handshake succeeds.
    let permit = snapshot_budget.acquire().await.map_err(io::Error::other)?;

    // Subscribe before reading the snapshot so submissions during the
    // snapshot are retained. The receiving queue handles duplicates.
    let receiver = outbound.subscribe();
    let pending = snapshot();
    let snapshot_start = Instant::now();
    for tx in &pending {
        if tx.len() >= MIN_BODY {
            link.cache.remember(tx.clone());
        }
    }
    let frames = pending.len();
    let bytes = if tracing::enabled!(target: PERF_TARGET, tracing::Level::DEBUG) {
        pending.iter().map(Bytes::len).sum::<usize>()
    } else {
        0
    };
    timeout(IO_TIMEOUT, send_snapshot(&mut stream, pending)).await??;
    tracing::debug!(target: PERF_TARGET, %peer, frames, bytes,
        elapsed_ms = snapshot_start.elapsed().as_secs_f64() * 1000.0, "relay snapshot sent");
    drop(permit);
    let (mut requests, mut writer) = tokio::io::split(stream);
    serve_live(peer, &mut writer, receiver, &mut requests, &link.cache).await
}

async fn send_snapshot(
    stream: &mut (impl AsyncWriteExt + Unpin),
    pending: Vec<Bytes>,
) -> io::Result<()> {
    if pending.is_empty() {
        return Ok(());
    }
    let mut writer = BufWriter::with_capacity(RELAY_BUFFER, stream);
    for tx in pending {
        offer(&mut writer, &tx).await?;
    }
    writer.flush().await
}

async fn connect_peer(
    peer: SocketAddr,
    link: &Link,
) -> io::Result<impl AsyncReadExt + AsyncWriteExt + Unpin> {
    let stream = TcpStream::connect(peer).await?;
    stream.set_nodelay(true)?;
    // The receiver has nothing to say, so only the kernel notices that it is gone.
    // By default it waits for minutes, also after the network is back.
    #[cfg(target_os = "linux")]
    rustix::net::sockopt::set_tcp_user_timeout(&stream, IO_TIMEOUT.as_millis() as u32)?;
    let mut stream = link.connect(stream, peer).await?;
    write_hello(&mut stream, link.domain).await?;
    read_hello(&mut stream, link.domain).await?;
    Ok(stream)
}

async fn next_for_peer(
    peer: SocketAddr,
    receiver: &mut broadcast::Receiver<RelayTx>,
) -> Result<Bytes, broadcast::error::RecvError> {
    loop {
        let tx = receiver.recv().await?;
        if tx.source != Some(peer) {
            return Ok(tx.raw);
        }
    }
}

async fn serve_live(
    peer: SocketAddr,
    stream: &mut (impl AsyncWriteExt + Unpin),
    mut receiver: broadcast::Receiver<RelayTx>,
    requests: &mut (impl AsyncReadExt + Unpin),
    cache: &Cache,
) -> io::Result<()> {
    let report_traffic = tracing::enabled!(target: PERF_TARGET, tracing::Level::DEBUG);
    let mut sample_start = Instant::now();
    let mut frames = 0;
    let mut bytes = 0;
    let mut writer = BufWriter::with_capacity(RELAY_BUFFER, stream);
    loop {
        // A single-byte read is cancellation safe. Once started, finish the ID
        // before selecting on the live queue again.
        let mut key = [0; 32];
        let event = tokio::select! {
            first=requests.read(&mut key[..1])=>{
                if first?==0{return Ok(())}
                timeout(IO_TIMEOUT,requests.read_exact(&mut key[1..])).await??;
                if let Some(tx)=cache.serve(&key){
                    timeout(IO_TIMEOUT, send_body(&mut writer,&tx)).await??;
                }
                continue
            }
            event=timeout(HEARTBEAT_INTERVAL,next_for_peer(peer,&mut receiver))=>event,
        };
        let tx = match event {
            Ok(Ok(tx)) => tx,
            Ok(Err(error)) => return Err(relay_error(peer, error)),
            Err(_) => Bytes::new(),
        };
        let (count, size) = timeout(
            IO_TIMEOUT,
            write_batch(&mut writer, peer, tx, &mut receiver),
        )
        .await??;
        if report_traffic {
            frames += count;
            bytes += size;
            if frames >= LIVE_FRAMES_PER_SAMPLE {
                tracing::debug!(target: PERF_TARGET, %peer, frames, bytes,
                    elapsed_ms = sample_start.elapsed().as_secs_f64() * 1000.0, "relay live frames sent");
                sample_start = Instant::now();
                frames = 0;
                bytes = 0;
            }
        }
    }
}

fn relay_error(peer: SocketAddr, error: broadcast::error::RecvError) -> io::Error {
    if let broadcast::error::RecvError::Lagged(skipped) = error {
        tracing::debug!(target: PERF_TARGET, %peer, skipped, "relay live queue lagged");
    }
    io::Error::other(error)
}

fn queued(
    peer: SocketAddr,
    receiver: &mut broadcast::Receiver<RelayTx>,
) -> io::Result<Option<RelayTx>> {
    use broadcast::error::{RecvError, TryRecvError};
    match receiver.try_recv() {
        Ok(tx) => Ok(Some(tx)),
        Err(TryRecvError::Empty | TryRecvError::Closed) => Ok(None),
        Err(TryRecvError::Lagged(n)) => Err(relay_error(peer, RecvError::Lagged(n))),
    }
}

// Combine only ready frames. Never wait for another transaction or let a
// continuously busy queue delay flushing. Large payloads bypass BufWriter.
async fn write_batch(
    stream: &mut (impl AsyncWriteExt + Unpin),
    peer: SocketAddr,
    first: Bytes,
    receiver: &mut broadcast::Receiver<RelayTx>,
) -> io::Result<(usize, usize)> {
    offer(stream, &first).await?;
    let mut count = 1;
    let mut bytes = first.len();
    for _ in 1..MAX_BATCH_FRAMES {
        if bytes >= RELAY_BUFFER {
            break;
        }
        let Some(tx) = queued(peer, receiver)? else {
            break;
        };
        if tx.source == Some(peer) {
            continue;
        }
        offer(stream, &tx.raw).await?;
        count += 1;
        bytes += tx.raw.len();
    }
    stream.flush().await?;
    Ok((count, bytes))
}

async fn receive_peer<F: Future<Output = ()>>(
    stream: TcpStream,
    link: Relay,
    max_tx_bytes: u32,
    frame_budget: &Semaphore,
    submit: &impl Fn(RelayTx) -> F,
) -> io::Result<()> {
    let (stream, authenticated) = timeout(HANDSHAKE_TIMEOUT, async {
        let (mut stream, permit) = link.transport.accept(stream).await?;
        read_hello(&mut stream, link.transport.domain).await?;
        write_hello(&mut stream, link.transport.domain).await?;
        Ok::<_, io::Error>((stream, permit))
    })
    .await??;

    let (mut reader, mut writer) = tokio::io::split(stream);
    let source = authenticated.as_ref().map(|(addr, _)| *addr);
    receive_stream(
        &mut reader,
        &mut writer,
        source,
        &link.cache,
        max_tx_bytes,
        frame_budget,
        submit,
    )
    .await
}

// Keep the frame permit through admission, including on disconnect.
async fn submit_frame<F: Future<Output = ()>>(
    frame: InboundFrame<'_>,
    source: Option<SocketAddr>,
    submit: &impl Fn(RelayTx) -> F,
) {
    submit(RelayTx {
        raw: frame.tx,
        source,
    })
    .await;
}

async fn receive_stream<F: Future<Output = ()>>(
    reader: &mut (impl AsyncReadExt + Unpin),
    writer: &mut (impl AsyncWriteExt + Unpin),
    source: Option<SocketAddr>,
    cache: &Cache,
    max_tx_bytes: u32,
    frame_budget: &Semaphore,
    submit: &impl Fn(RelayTx) -> F,
) -> io::Result<()> {
    use futures_util::FutureExt;

    let (pull, requests) = cache.subscribe();
    let send = send_requests(writer, requests).fuse();
    tokio::pin!(send);
    let mut frame = next_frame(
        send.as_mut(),
        reader,
        cache,
        &pull,
        max_tx_bytes,
        frame_budget,
    )
    .await?;
    loop {
        // Keep reading announcements and make the next requested body available
        // for block reconstruction while admission is busy. Submit in stream
        // order. Both bodies count toward the shared frame budget.
        let admit = submit_frame(frame, source, submit);
        tokio::pin!(admit);
        let early = {
            let next = next_frame(
                send.as_mut(),
                reader,
                cache,
                &pull,
                max_tx_bytes,
                frame_budget,
            );
            tokio::pin!(next);
            tokio::select! {
                biased;
                () = &mut admit => Ok(next.await),
                next = &mut next => Err(next),
            }
        };
        frame = match early {
            Ok(next) => next?,
            // Proposal pulls must not wait for an unrelated admission.
            Err(next) => {
                let written = write_while(admit, send.as_mut()).await;
                let frame = next?;
                if let Err(error) = written {
                    // This complete frame may already be in the body cache,
                    // so another announcement will not fetch it again.
                    submit_frame(frame, source, submit).await;
                    return Err(error);
                }
                frame
            }
        };
    }
}

// A failed request writer can stop the next read, but must never cancel
// an ABCI exchange already using the shared admission connection.
async fn next_frame<'a, S: Future<Output = io::Result<()>>>(
    mut send: Pin<&mut Fuse<S>>,
    reader: &mut (impl AsyncReadExt + Unpin),
    cache: &Cache,
    pull: &Pull,
    max_tx_bytes: u32,
    frame_budget: &'a Semaphore,
) -> io::Result<InboundFrame<'a>> {
    let next = tokio::select! {
        result = send.as_mut() => {
            result?;
            Err(io::Error::from(io::ErrorKind::BrokenPipe))
        }
        body = next_body(reader, cache, pull, max_tx_bytes, frame_budget) => body,
    };
    if next.is_err() {
        // Close the request queue now so a new stream can retry even
        // while we wait for the preceding admission to finish.
        send.set(Fuse::terminated());
    }
    next
}

// Keep writing pull requests until the admission finishes. A writer
// failure ends the stream only after that admission.
async fn write_while<S: Future<Output = io::Result<()>>>(
    mut admit: Pin<&mut impl Future<Output = ()>>,
    send: Pin<&mut Fuse<S>>,
) -> io::Result<()> {
    let written = tokio::select! {
        biased;
        () = &mut admit => return Ok(()),
        result = send => result.and(Err(io::Error::from(io::ErrorKind::BrokenPipe))),
    };
    admit.await;
    written
}

async fn send_requests(
    writer: &mut (impl AsyncWriteExt + Unpin),
    mut requests: tokio::sync::mpsc::Receiver<Key>,
) -> io::Result<()> {
    while let Some(key) = requests.recv().await {
        timeout(IO_TIMEOUT, async {
            writer.write_all(&key).await?;
            writer.flush().await
        })
        .await??;
    }
    Ok(())
}

async fn next_body<'a>(
    reader: &mut (impl AsyncReadExt + Unpin),
    cache: &Cache,
    pull: &Pull,
    max_tx_bytes: u32,
    frame_budget: &'a Semaphore,
) -> io::Result<InboundFrame<'a>> {
    loop {
        let Some(frame) =
            timeout(IO_TIMEOUT, read_frame(reader, max_tx_bytes, frame_budget)).await??
        else {
            continue;
        };
        if let Some(key) = frame.announcement() {
            if cache.claim(key, pull) {
                pull.send(key).await.map_err(io::Error::other)?;
            }
        } else if frame.tx.len() < MIN_BODY || cache.receive(frame.tx.clone()) {
            return Ok(frame);
        }
    }
}

async fn write_hello(
    stream: &mut (impl AsyncWriteExt + Unpin),
    domain: [u8; 32],
) -> io::Result<()> {
    let mut hello = [0; HELLO_SIZE];
    hello[..PROTOCOL.len()].copy_from_slice(PROTOCOL);
    hello[PROTOCOL.len()..].copy_from_slice(&domain);
    stream.write_all(&hello).await?;
    stream.flush().await
}

async fn read_hello(stream: &mut (impl AsyncReadExt + Unpin), domain: [u8; 32]) -> io::Result<()> {
    let mut hello = [0; HELLO_SIZE];
    stream.read_exact(&mut hello).await?;
    if &hello[..PROTOCOL.len()] != PROTOCOL || hello[PROTOCOL.len()..] != domain {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "transaction relay protocol or chain mismatch",
        ));
    }
    Ok(())
}

async fn offer(stream: &mut (impl AsyncWriteExt + Unpin), tx: &[u8]) -> io::Result<()> {
    if tx.len() < MIN_BODY {
        return write_frame(stream, tx).await;
    }
    stream.write_u32(ANNOUNCE).await?;
    stream.write_all(&tx_hash(tx)).await
}

async fn send_body(stream: &mut (impl AsyncWriteExt + Unpin), tx: &[u8]) -> io::Result<()> {
    write_frame(stream, tx).await?;
    stream.flush().await
}

async fn write_frame(stream: &mut (impl AsyncWriteExt + Unpin), tx: &[u8]) -> io::Result<()> {
    let len = u32::try_from(tx.len())
        .map_err(|_| io::Error::other("transaction exceeds gossip frame range"))?;
    stream.write_u32(len).await?;
    stream.write_all(tx).await
}

#[derive(Debug)]
struct InboundFrame<'a> {
    announcement: bool,
    tx: Bytes,
    _permit: SemaphorePermit<'a>,
}

impl InboundFrame<'_> {
    fn announcement(&self) -> Option<Key> {
        self.announcement
            .then(|| Key::try_from(self.tx.as_ref()).expect("fixed announcement"))
    }
}
async fn read_frame<'a>(
    stream: &mut (impl AsyncReadExt + Unpin),
    max_tx_bytes: u32,
    frame_budget: &'a Semaphore,
) -> io::Result<Option<InboundFrame<'a>>> {
    let header = stream.read_u32().await?;
    let announcement = header == ANNOUNCE;
    let len = if announcement { 32 } else { header };
    if header == 0 {
        return Ok(None);
    }
    if len > max_tx_bytes {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "oversized transaction frame",
        ));
    }
    // Connections waiting for a header hold no permits. Body buffers remain
    // bounded while frames are being read or waiting for local admission.
    let permit = frame_budget.acquire().await.map_err(io::Error::other)?;
    let mut tx = vec![0; len as usize];
    stream.read_exact(&mut tx).await?;
    Ok(Some(InboundFrame {
        announcement,
        tx: Bytes::from(tx),
        _permit: permit,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};
    use tokio::{io::duplex, sync::mpsc};

    #[tokio::test]
    async fn relay_snapshot_to_a_healthy_peer_does_not_wait_for_another_handshake() -> io::Result<()>
    {
        let stalled_listener = TcpListener::bind("127.0.0.1:0").await?;
        let stalled_addr = stalled_listener.local_addr()?;
        let healthy_listener = TcpListener::bind("127.0.0.1:0").await?;
        let healthy_addr = healthy_listener.local_addr()?;
        let domain = [8; 32];
        let budget = Arc::new(Semaphore::new(1));
        let mut tasks = JoinSet::new();
        let connect = |peer, budget: Arc<Semaphore>| async move {
            let (outbound, _) = broadcast::channel(8);
            send_to_peer(
                peer,
                &domain.into(),
                &outbound,
                &|| vec![Bytes::from_static(b"pending")],
                &budget,
            )
            .await
        };
        tasks.spawn(connect(stalled_addr, budget.clone()));
        let (mut stalled_stream, _) = stalled_listener.accept().await?;
        read_hello(&mut stalled_stream, domain).await?;

        tasks.spawn(connect(healthy_addr, budget));
        let received = timeout(Duration::from_secs(2), async {
            let (mut stream, _) = healthy_listener.accept().await?;
            read_hello(&mut stream, domain).await?;
            write_hello(&mut stream, domain).await?;
            let inbound = Semaphore::new(1);
            let frame = read_frame(&mut stream, 128, &inbound).await?;
            Ok::<_, io::Error>(frame.map(|frame| frame.tx))
        })
        .await??;
        assert_eq!(received, Some(Bytes::from_static(b"pending")));
        Ok(())
    }

    #[tokio::test]
    async fn relay_survives_a_failing_listener() -> io::Result<()> {
        // A readable socket that does not listen: every accept on it fails.
        let peers = TcpListener::bind("127.0.0.1:0").await?;
        let mut client = TcpStream::connect(peers.local_addr()?).await?;
        client.write_all(b"x").await?;
        let connected = std::os::fd::OwnedFd::from(peers.accept().await?.0.into_std()?);
        let listener = TcpListener::from_std(connected.into())?;
        timeout(Duration::from_secs(1), listener.accept())
            .await?
            .expect_err("a connected socket accepts nothing");
        let (outbound, _) = broadcast::channel(1);
        let relay = run(
            listener,
            vec![],
            Relay::from([8; 32]),
            outbound,
            128,
            Vec::new,
            |_| async {},
        );
        assert!(
            timeout(Duration::from_secs(1), relay).await.is_err(),
            "an accept error ended the relay"
        );
        Ok(())
    }

    #[tokio::test]
    async fn relay_sends_snapshot_and_new_transactions() -> io::Result<()> {
        let local = "127.0.0.1:0";
        use crate::peer_tls::tests::relay;
        let first = TcpListener::bind(local).await?;
        let second = TcpListener::bind(local).await?;
        let second_addr = second.local_addr()?;
        let (first_bus, _) = broadcast::channel(8);
        let (second_bus, _) = broadcast::channel(8);
        let (delivered, mut messages) = mpsc::channel(2);
        let first_addr = first.local_addr()?;
        let second_task = tokio::spawn(run(
            second,
            vec![],
            relay(2, 1, first.local_addr()?).into(),
            second_bus,
            160_000,
            Vec::new,
            move |tx| {
                let delivered = delivered.clone();
                async move {
                    assert_eq!(tx.source, Some(first_addr));
                    delivered.send(tx.raw).await.unwrap()
                }
            },
        ));
        let store = Cache::default();
        let first_task = tokio::spawn(run(
            first,
            vec![second_addr],
            Relay::new(relay(1, 2, second_addr), store.clone()),
            first_bus.clone(),
            128,
            || vec![Bytes::from_static(b"pending")],
            |_| async {},
        ));
        assert_eq!(
            timeout(Duration::from_secs(3), messages.recv())
                .await
                .unwrap(),
            Some(Bytes::from_static(b"pending")),
        );
        first_bus.send(Bytes::new().into()).unwrap();
        first_bus.send(Bytes::from_static(b"new").into()).unwrap();
        assert_eq!(
            timeout(Duration::from_secs(3), messages.recv())
                .await
                .unwrap(),
            Some(Bytes::from_static(b"new")),
        );
        let mut raw = vec![42; 97_241];
        raw[..5].copy_from_slice(b"XMP1\x02");
        let body = Bytes::from(raw);
        store.remember(body.clone());
        for _ in 0..2 {
            first_bus.send(body.clone().into()).unwrap();
        }
        assert_eq!(
            timeout(Duration::from_secs(3), messages.recv())
                .await
                .unwrap(),
            Some(body)
        );
        assert!(
            timeout(Duration::from_millis(100), messages.recv())
                .await
                .is_err()
        );
        first_task.abort();
        second_task.abort();
        Ok(())
    }

    #[tokio::test]
    async fn a_reconnect_can_retry_before_an_earlier_admission_finishes() {
        let (mut client, mut reader) = duplex(1024);
        let (mut writer, mut reverse) = duplex(64);
        let budget = Semaphore::new(2);
        let cache = Cache::default();
        let resume = tokio::sync::Notify::new();
        let submit = |_: RelayTx| resume.notified();
        let connection = receive_stream(
            &mut reader,
            &mut writer,
            None,
            &cache,
            1024,
            &budget,
            &submit,
        );
        let exercise = async {
            write_frame(&mut client, b"first").await.unwrap();
            offer(&mut client, &[21; MIN_BODY]).await.unwrap();
            let mut key = [0; 32];
            reverse.read_exact(&mut key).await.unwrap();
            let (new, _requests) = cache.subscribe();
            assert!(!cache.claim(key, &new));
            client.shutdown().await.unwrap();
            while !cache.claim(key, &new) {
                tokio::task::yield_now().await;
            }
            assert_eq!(budget.available_permits(), 1);
            resume.notify_one();
        };
        let run = async { tokio::join!(connection, exercise) };
        let (result, _) = timeout(Duration::from_secs(2), run).await.unwrap();
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::UnexpectedEof);
        assert_eq!(budget.available_permits(), 2);
    }

    #[tokio::test]
    async fn failed_pull_writer_finishes_an_inflight_admission() {
        let (mut client, mut reader) = duplex(1024);
        let (mut writer, mut reverse) = duplex(1);
        let budget = Semaphore::new(2);
        let cache = Cache::default();
        let resume = tokio::sync::Notify::new();
        let (progress, mut observed) = mpsc::channel(2);
        let submit = |_: RelayTx| async {
            progress.send("started").await.unwrap();
            resume.notified().await;
            progress.send("finished").await.unwrap();
        };
        let connection = receive_stream(
            &mut reader,
            &mut writer,
            None,
            &cache,
            1024,
            &budget,
            &submit,
        );
        let exercise = async {
            write_frame(&mut client, b"first").await.unwrap();
            assert_eq!(observed.recv().await, Some("started"));
            offer(&mut client, &[19; MIN_BODY]).await.unwrap();
            reverse.read_u8().await.unwrap();
            drop(reverse);
            tokio::task::yield_now().await;
            resume.notify_one();
        };
        let run = async { tokio::join!(biased; connection, exercise) };
        let (result, _) = timeout(Duration::from_secs(2), run).await.unwrap();
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::BrokenPipe);
        assert_eq!(observed.try_recv().unwrap(), "finished");
        assert_eq!(budget.available_permits(), 2);
    }

    #[tokio::test]
    async fn a_broken_pull_writer_still_submits_the_cached_lookahead_body_in_order() {
        let (mut client, mut reader) = duplex(1024);
        let (mut writer, mut reverse) = duplex(1);
        let budget = Semaphore::new(2);
        let cache = Cache::default();
        let resume = tokio::sync::Notify::new();
        let (progress, mut observed) = mpsc::channel(2);
        let source = Some(SocketAddr::from(([127, 0, 0, 1], 1234)));
        let submit = |tx: RelayTx| {
            assert_eq!(tx.source, source);
            let budget = &budget;
            let progress = &progress;
            let resume = &resume;
            async move {
                if tx.raw == b"first"[..] {
                    resume.notified().await;
                } else {
                    assert_eq!(budget.available_permits(), 1);
                }
                progress.send(tx.raw).await.unwrap();
            }
        };
        let connection = receive_stream(
            &mut reader,
            &mut writer,
            source,
            &cache,
            1024,
            &budget,
            &submit,
        );
        let body = Bytes::from(vec![17; MIN_BODY]);
        let key = tx_hash(&body);
        let exercise = async {
            write_frame(&mut client, b"first").await.unwrap();
            offer(&mut client, &body).await.unwrap();
            let mut request = [0; 32];
            reverse.read_exact(&mut request).await.unwrap();
            assert_eq!(request, key);
            // Stall a subsequent request while the first reply arrives.
            let later = [19; MIN_BODY];
            offer(&mut client, &later).await.unwrap();
            reverse.read_u8().await.unwrap();
            write_frame(&mut client, &body).await.unwrap();
            while cache.get(&key).is_none() {
                tokio::task::yield_now().await;
            }
            assert_eq!(budget.available_permits(), 0);
            drop(reverse);
            let (retry, _requests) = cache.subscribe();
            while !cache.claim(tx_hash(&later), &retry) {
                tokio::task::yield_now().await;
            }
            assert!(observed.try_recv().is_err());
            resume.notify_one();
        };
        let run = async { tokio::join!(biased; connection, exercise) };
        let (result, _) = timeout(Duration::from_secs(2), run).await.unwrap();
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::BrokenPipe);
        assert_eq!(observed.try_recv().unwrap(), b"first"[..]);
        assert_eq!(observed.try_recv().unwrap(), body);
        assert_eq!(budget.available_permits(), 2);
    }

    #[tokio::test]
    async fn a_busy_admission_does_not_hold_up_a_proposal_body_pull() {
        let (mut client, mut reader) = duplex(4096);
        let cache = Cache::default();
        let (mut writer, mut requests) = duplex(64);
        let budget = Semaphore::new(2);
        let first = Bytes::from_static(b"first");
        let original = crate::consensus::BlockValue {
            height: 1,
            time_nanos: 1,
            proposer: crate::consensus::Address([1; 20]),
            previous_app_hash: vec![0; 32],
            txs: vec![vec![44; 20_000]],
            previous_commit: None,
            evidence: vec![],
        }
        .encode()
        .unwrap();
        let id = crate::consensus::BlockId::from_block_bytes(&original);
        let proposal = Cache::default().compact(&original, id).unwrap();
        let missing = tx_hash(&[44; 20_000]);
        let resume = tokio::sync::Notify::new();
        let (admitted, mut received) = mpsc::channel(2);
        let submit = |tx: RelayTx| async {
            let wait = tx.raw == first;
            admitted.send(tx.raw).await.unwrap();
            if wait {
                resume.notified().await;
            }
        };
        let connection = receive_stream(
            &mut reader,
            &mut writer,
            None,
            &cache,
            1024,
            &budget,
            &submit,
        );
        let exercise = async {
            write_frame(&mut client, &first).await.unwrap();
            assert_eq!(received.recv().await, Some(first.clone()));
            // The look-ahead frame is read while the first admission waits.
            write_frame(&mut client, b"second").await.unwrap();
            while budget.available_permits() != 0 {
                tokio::task::yield_now().await;
            }
            // A compact proposal now needs a body only this peer can serve.
            let mut requested = [0; 32];
            let pull = timeout(
                Duration::from_millis(500),
                requests.read_exact(&mut requested),
            );
            let (pulled, _) = tokio::join!(pull, cache.expand(&proposal, id, 30_000));
            pulled
                .expect("proposal pull waited for an unrelated admission")
                .unwrap();
            assert_eq!(requested, missing);
            resume.notify_one();
            assert_eq!(received.recv().await, Some(Bytes::from_static(b"second")));
        };
        tokio::select! {
            result = connection => panic!("relay terminated early: {result:?}"),
            result = timeout(Duration::from_secs(2), exercise) => result.unwrap(),
        }
    }

    #[tokio::test]
    async fn a_busy_admission_does_not_hold_up_the_next_requested_body() {
        let (mut client, mut reader) = duplex(4096);
        let cache = Cache::default();
        let (mut writer, mut requests) = duplex(64);
        let budget = Semaphore::new(2);
        let first = Bytes::from_static(b"first");
        let body = Bytes::from(vec![37; MIN_BODY]);
        let key = tx_hash(&body);
        let resume = tokio::sync::Notify::new();
        let (admitted, mut received) = mpsc::channel(2);
        let submit = |tx: RelayTx| async {
            let wait = tx.raw == first;
            admitted.send(tx.raw).await.unwrap();
            if wait {
                resume.notified().await;
            }
        };
        let connection = receive_stream(
            &mut reader,
            &mut writer,
            None,
            &cache,
            1024,
            &budget,
            &submit,
        );
        let exercise = async {
            write_frame(&mut client, &first).await.unwrap();
            assert_eq!(received.recv().await, Some(first.clone()));
            offer(&mut client, &body).await.unwrap();
            let mut requested = [0; 32];
            requests.read_exact(&mut requested).await.unwrap();
            assert_eq!(requested, key);
            send_body(&mut client, &body).await.unwrap();
            while cache.get(&key).is_none() {
                tokio::task::yield_now().await;
            }
            assert_eq!(budget.available_permits(), 0);
            assert!(cache.serve(&key).is_none());
            assert!(received.try_recv().is_err());
            resume.notify_one();
            assert_eq!(received.recv().await, Some(body));
        };
        tokio::select! {
            result = connection => panic!("relay terminated early: {result:?}"),
            result = timeout(Duration::from_secs(2), exercise) => result.expect("body stalled behind admission"),
        }
        assert_eq!(budget.available_permits(), 2);
    }

    #[tokio::test]
    async fn relay_recovers_an_interrupted_body_pull_on_the_next_snapshot() -> io::Result<()> {
        let listener = TcpListener::bind("127.0.0.1:0").await?;
        let domain = [8; 32];
        let link = Relay::from(domain);
        let body = Bytes::from(vec![42; MIN_BODY]);
        let (delivered, mut messages) = mpsc::channel(2);
        for interrupted in [true, false] {
            let sender = async {
                let mut stream = TcpStream::connect(listener.local_addr()?).await?;
                write_hello(&mut stream, domain).await?;
                read_hello(&mut stream, domain).await?;
                send_snapshot(&mut stream, vec![body.clone()]).await?;
                let mut key = [0; 32];
                stream.read_exact(&mut key).await?;
                assert_eq!(key, tx_hash(&body));
                if !interrupted {
                    send_body(&mut stream, &body).await?;
                }
                Ok::<_, io::Error>(())
            };
            let receiver = async {
                let (stream, _) = listener.accept().await?;
                let err = receive_peer(stream, link.clone(), 1024, &Semaphore::new(1), &|tx| {
                    let delivered = delivered.clone();
                    async move { delivered.send(tx.raw).await.unwrap() }
                })
                .await
                .unwrap_err();
                assert_eq!(err.kind(), io::ErrorKind::UnexpectedEof);
                Ok::<_, io::Error>(())
            };
            timeout(Duration::from_secs(2), async {
                tokio::try_join!(sender, receiver)
            })
            .await
            .expect("a disconnected stream must not suppress the next snapshot")?;
            assert_eq!(
                messages.try_recv().ok(),
                (!interrupted).then(|| body.clone())
            );
        }
        Ok(())
    }

    #[tokio::test]
    async fn relay_recovers_pending_transactions_when_a_live_receiver_lags() -> io::Result<()> {
        let listener = TcpListener::bind("127.0.0.1:0").await?;
        let peer = listener.local_addr()?;
        let domain = [8; 32];
        let (bus, _) = broadcast::channel(2);
        let frame_budget = Semaphore::new(1);
        let first = AtomicBool::new(true);
        let snapshot = {
            let bus = bus.clone();
            Arc::new(move || {
                if first.swap(false, Ordering::Relaxed) {
                    for _ in 0..3 {
                        bus.send(Bytes::from_static(b"pending").into()).unwrap();
                    }
                    return vec![Bytes::from_static(b"initial snapshot")];
                }
                vec![Bytes::from_static(b"updated snapshot")]
            })
        };
        let task = tokio::spawn(relay_peer(
            peer,
            domain.into(),
            bus,
            snapshot,
            Arc::new(Semaphore::new(1)),
        ));
        timeout(Duration::from_secs(3), async {
            for expected in [b"initial snapshot".as_slice(), b"updated snapshot"] {
                let (mut stream, _) = listener.accept().await.unwrap();
                read_hello(&mut stream, domain).await.unwrap();
                write_hello(&mut stream, domain).await.unwrap();
                let frame = read_frame(&mut stream, 128, &frame_budget)
                    .await
                    .unwrap()
                    .unwrap();
                assert_eq!(frame.tx, expected);
            }
        })
        .await
        .expect("lagged relay must reconnect and send a new snapshot");
        task.abort();
        Ok(())
    }

    #[tokio::test]
    async fn wrong_chain_is_rejected_before_receiving_payload() {
        let (mut client, mut server) = duplex(128);
        let client_send = async {
            write_hello(&mut client, [1; 32]).await.unwrap();
            write_frame(&mut client, b"transaction").await.unwrap();
        };
        let server_recv = async {
            assert_eq!(
                read_hello(&mut server, [2; 32]).await.unwrap_err().kind(),
                io::ErrorKind::InvalidData
            );
        };
        tokio::join!(client_send, server_recv);
    }

    #[tokio::test]
    async fn wrong_protocol_is_rejected_even_for_the_same_chain() {
        let (mut client, mut server) = duplex(128);
        let domain = [1; 32];
        client.write_all(b"XIANTX01").await.unwrap();
        client.write_all(&domain).await.unwrap();
        assert_eq!(
            read_hello(&mut server, domain).await.unwrap_err().kind(),
            io::ErrorKind::InvalidData,
        );
    }

    #[tokio::test]
    async fn oversized_frame_is_rejected_from_its_header() {
        let (mut client, mut server) = duplex(32);
        client.write_u32(65).await.unwrap();
        let frame_budget = Semaphore::new(1);
        let err = timeout(
            Duration::from_secs(1),
            read_frame(&mut server, 64, &frame_budget),
        )
        .await
        .expect("an oversized frame must not wait for its body")
        .unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
    }

    #[tokio::test]
    async fn maximum_sized_frame_is_read_in_full() {
        let (mut client, mut server) = duplex(8);
        write_frame(&mut client, b"abcd").await.unwrap();
        let frame_budget = Semaphore::new(1);
        let frame = read_frame(&mut server, 4, &frame_budget)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(frame.tx, &b"abcd"[..]);
    }

    #[tokio::test]
    async fn partial_writes_preserve_heartbeat_and_transaction_boundaries() -> io::Result<()> {
        let (mut client, mut server) = duplex(3);
        let budget = Semaphore::new(1);
        let send = async {
            write_frame(&mut client, b"").await?;
            write_frame(&mut client, b"abcd").await
        };
        let receive = async {
            assert!(read_frame(&mut server, 4, &budget).await?.is_none());
            let frame = read_frame(&mut server, 4, &budget).await?.unwrap();
            assert_eq!(frame.tx, &b"abcd"[..]);
            Ok(())
        };
        timeout(Duration::from_secs(1), async {
            tokio::try_join!(send, receive)
        })
        .await??;
        Ok(())
    }

    #[tokio::test]
    async fn decoded_frame_holds_its_buffer_permit_until_consumed() {
        let (mut client, mut server) = duplex(8);
        let budget = Semaphore::new(1);
        write_frame(&mut client, b"abcd").await.unwrap();
        let frame = read_frame(&mut server, 4, &budget).await.unwrap().unwrap();
        assert_eq!(budget.available_permits(), 0);
        drop(frame);
        assert_eq!(budget.available_permits(), 1);
    }

    #[tokio::test]
    async fn big_frames_announce_before_sending_bytes() {
        let mut sink = Sink::default();
        let data = vec![42; 500];
        send_snapshot(&mut sink, vec![data.clone().into()])
            .await
            .unwrap();
        assert_eq!(sink.bytes.len(), 36);
        assert_eq!(sink.bytes[4..], crate::store::tx_hash(&data));
    }
    async fn send_live(
        peer: SocketAddr,
        stream: &mut Sink,
        rx: broadcast::Receiver<RelayTx>,
    ) -> io::Result<()> {
        let (_hold, mut requests) = duplex(32);
        serve_live(peer, stream, rx, &mut requests, &Cache::default()).await
    }

    #[derive(Default)]
    struct Sink {
        bytes: Vec<u8>,
        writes: usize,
        flushes: usize,
    }

    impl tokio::io::AsyncWrite for Sink {
        fn poll_write(
            mut self: std::pin::Pin<&mut Self>,
            _: &mut std::task::Context<'_>,
            buf: &[u8],
        ) -> std::task::Poll<io::Result<usize>> {
            self.writes += 1;
            self.bytes.extend_from_slice(buf);
            std::task::Poll::Ready(Ok(buf.len()))
        }
        fn poll_flush(
            mut self: std::pin::Pin<&mut Self>,
            _: &mut std::task::Context<'_>,
        ) -> std::task::Poll<io::Result<()>> {
            self.flushes += 1;
            std::task::Poll::Ready(Ok(()))
        }
        fn poll_shutdown(
            self: std::pin::Pin<&mut Self>,
            _: &mut std::task::Context<'_>,
        ) -> std::task::Poll<io::Result<()>> {
            std::task::Poll::Ready(Ok(()))
        }
    }

    #[tokio::test]
    async fn relay_coalesces_snapshot_without_changing_frames() -> io::Result<()> {
        let mut sink = Sink::default();
        send_snapshot(
            &mut sink,
            vec![Bytes::from_static(b"ac"), Bytes::from_static(b"de")],
        )
        .await?;
        assert_eq!(sink.bytes, b"\0\0\0\x02ac\0\0\0\x02de");
        assert_eq!((sink.writes, sink.flushes), (1, 1));
        Ok(())
    }

    #[tokio::test]
    async fn relay_coalesces_ready_live_frames_without_waiting() {
        let mut sink = Sink::default();
        let (bus, rx) = broadcast::channel(8);
        for payload in [b"ab", b"cd"] {
            bus.send(Bytes::from_static(payload).into()).unwrap();
        }
        drop(bus);
        let peer = "127.0.0.1:23456".parse().unwrap();
        let ended = timeout(Duration::from_secs(1), send_live(peer, &mut sink, rx))
            .await
            .unwrap();
        assert!(ended.is_err());
        assert_eq!(sink.bytes, b"\0\0\0\x02ab\0\0\0\x02cd");
        assert_eq!((sink.writes, sink.flushes), (1, 1));
    }

    #[tokio::test]
    async fn relay_never_echoes_live_frames_to_their_authenticated_source() {
        let peer = "127.0.0.1:23456".parse().unwrap();
        let other = "127.0.0.1:23457".parse().unwrap();
        let (bus, rx) = broadcast::channel(8);
        for source in [Some(peer), None, Some(peer), Some(other)] {
            bus.send(RelayTx {
                raw: Bytes::from_static(b"x"),
                source,
            })
            .unwrap();
        }
        drop(bus);
        let mut sink = Sink::default();
        send_live(peer, &mut sink, rx).await.unwrap_err();
        assert_eq!(sink.bytes, b"\0\0\0\x01x\0\0\0\x01x");
    }

    #[tokio::test]
    async fn bounded_batches_preserve_large_payloads_and_heartbeats() {
        let peer = "127.0.0.1:23456".parse().unwrap();
        let (bus, rx) = broadcast::channel(64);
        let mut expected = Vec::new();
        for size in std::iter::repeat_n(1, MAX_BATCH_FRAMES + 1).chain([0, RELAY_BUFFER + 1, 2]) {
            let tx = Bytes::from(vec![42; size]);
            if size >= MIN_BODY {
                expected.extend_from_slice(&ANNOUNCE.to_be_bytes());
                expected.extend_from_slice(&tx_hash(&tx));
            } else {
                expected.extend_from_slice(&(size as u32).to_be_bytes());
                expected.extend_from_slice(&tx);
            }
            bus.send(tx.into()).unwrap();
        }
        drop(bus);
        let mut sink = Sink::default();
        send_live(peer, &mut sink, rx).await.unwrap_err();
        assert_eq!(sink.bytes, expected);
        assert!(sink.flushes >= 3);
    }
}

use std::collections::BTreeSet;
use std::future::Future;
use std::io;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::{Duration, Instant};

use bytes::{Buf, Bytes};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{Semaphore, SemaphorePermit, broadcast};
use tokio::task::JoinSet;
use tokio::time::{sleep, timeout};

use crate::peer_tls::Link;

const PROTOCOL: &[u8; 8] = b"XIANTX01";
const HELLO_SIZE: usize = PROTOCOL.len() + 32;
const ADDITIONAL_INBOUND_CONNECTIONS: usize = 16;
const MAX_INBOUND_FRAMES: usize = 16;
const MAX_OUTBOUND_SNAPSHOTS: usize = 8;
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);
const IO_TIMEOUT: Duration = Duration::from_secs(30);
const RETRY_DELAY: Duration = Duration::from_millis(500);
const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(10);
const LIVE_FRAMES_PER_SAMPLE: usize = 1024;
const PERF_TARGET: &str = "xian_malachite::perf";

/// Relay admitted transactions to static peers and feed received transactions
/// into local admission. A bounded broadcast queue decouples admission from
/// slow peers. After an interrupted stream, send the current pending queue
/// before live traffic to recover transactions still eligible for inclusion.
pub async fn run<Snapshot, Submit, Submission>(
    listener: TcpListener,
    peers: Vec<SocketAddr>,
    link: Link,
    outbound: broadcast::Sender<Bytes>,
    max_tx_bytes: usize,
    snapshot: Snapshot,
    submit: Submit,
) -> io::Result<()>
where
    Snapshot: Fn() -> Vec<Bytes> + Send + Sync + 'static,
    Submit: Fn(Bytes) -> Submission + Send + Sync + 'static,
    Submission: Future<Output = ()> + Send + 'static,
{
    let max_tx_bytes = u32::try_from(max_tx_bytes)
        .map_err(|_| io::Error::other("transaction size exceeds gossip frame range"))?;
    let snapshot = Arc::new(snapshot);
    let submit = Arc::new(submit);
    let peers: BTreeSet<_> = peers.into_iter().collect();
    let permits = Arc::new(Semaphore::new(
        link.inbound_peers(peers.len()) + ADDITIONAL_INBOUND_CONNECTIONS,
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
            result = listener.accept() => {
                let (stream, peer) = result?;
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

async fn relay_peer(
    peer: SocketAddr,
    link: Link,
    outbound: broadcast::Sender<Bytes>,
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
    link: &Link,
    outbound: &broadcast::Sender<Bytes>,
    snapshot: &impl Fn() -> Vec<Bytes>,
    snapshot_budget: &Semaphore,
) -> io::Result<()> {
    let mut stream = timeout(HANDSHAKE_TIMEOUT, connect_peer(peer, link)).await??;
    // Slow peers may otherwise pin different generations of the pending
    // queue. Reserve a snapshot slot only after the handshake succeeds.
    let permit = snapshot_budget.acquire().await.map_err(io::Error::other)?;

    // Subscribe before reading the snapshot so submissions during the
    // snapshot are retained. The receiving queue handles duplicates.
    let receiver = outbound.subscribe();
    let pending = snapshot();
    let snapshot_start = Instant::now();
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
    send_live(peer, &mut stream, receiver).await
}

async fn send_snapshot(
    stream: &mut (impl AsyncWriteExt + Unpin),
    pending: Vec<Bytes>,
) -> io::Result<()> {
    for tx in pending {
        write_frame(stream, &tx).await?;
    }
    Ok(())
}

async fn connect_peer(
    peer: SocketAddr,
    link: &Link,
) -> io::Result<impl AsyncReadExt + AsyncWriteExt + Unpin> {
    let stream = TcpStream::connect(peer).await?;
    stream.set_nodelay(true)?;
    let mut stream = link.connect(stream, peer).await?;
    write_hello(&mut stream, link.domain).await?;
    read_hello(&mut stream, link.domain).await?;
    Ok(stream)
}

async fn send_live(
    peer: SocketAddr,
    stream: &mut (impl AsyncWriteExt + Unpin),
    mut receiver: broadcast::Receiver<Bytes>,
) -> io::Result<()> {
    let report_traffic = tracing::enabled!(target: PERF_TARGET, tracing::Level::DEBUG);
    let mut sample_start = Instant::now();
    let mut frames = 0;
    let mut bytes = 0;
    loop {
        let tx = match timeout(HEARTBEAT_INTERVAL, receiver.recv()).await {
            Ok(Ok(tx)) => tx,
            Ok(Err(broadcast::error::RecvError::Lagged(skipped))) => {
                tracing::debug!(target: PERF_TARGET, %peer, skipped, "relay live queue lagged");
                return Err(io::Error::other(broadcast::error::RecvError::Lagged(
                    skipped,
                )));
            }
            Ok(Err(error)) => return Err(io::Error::other(error)),
            Err(_) => Bytes::new(),
        };
        send_frame(stream, &tx).await?;
        if report_traffic {
            frames += 1;
            bytes += tx.len();
            if frames == LIVE_FRAMES_PER_SAMPLE {
                tracing::debug!(target: PERF_TARGET, %peer, frames, bytes,
                    elapsed_ms = sample_start.elapsed().as_secs_f64() * 1000.0, "relay live frames sent");
                sample_start = Instant::now();
                frames = 0;
                bytes = 0;
            }
        }
    }
}

async fn send_frame(stream: &mut (impl AsyncWriteExt + Unpin), tx: &[u8]) -> io::Result<()> {
    timeout(IO_TIMEOUT, write_frame(stream, tx)).await?
}

async fn receive_peer<F: Future<Output = ()>>(
    stream: TcpStream,
    link: Link,
    max_tx_bytes: u32,
    frame_budget: &Semaphore,
    submit: &impl Fn(Bytes) -> F,
) -> io::Result<()> {
    let (mut stream, _peer_permit) = timeout(HANDSHAKE_TIMEOUT, async {
        let (mut stream, permit) = link.accept(stream).await?;
        read_hello(&mut stream, link.domain).await?;
        write_hello(&mut stream, link.domain).await?;
        Ok::<_, io::Error>((stream, permit))
    })
    .await??;

    loop {
        if let Some(frame) = timeout(
            IO_TIMEOUT,
            read_frame(&mut stream, max_tx_bytes, frame_budget),
        )
        .await??
        {
            submit(frame.tx).await;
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

async fn write_frame(stream: &mut (impl AsyncWriteExt + Unpin), tx: &[u8]) -> io::Result<()> {
    let len = u32::try_from(tx.len())
        .map_err(|_| io::Error::other("transaction exceeds gossip frame range"))?;
    let header = len.to_be_bytes();
    // Let TCP write the header and body together without allocating a contiguous buffer.
    stream
        .write_all_buf(&mut Buf::chain(header.as_slice(), tx))
        .await?;
    stream.flush().await
}

#[derive(Debug)]
struct InboundFrame<'a> {
    tx: Bytes,
    _permit: SemaphorePermit<'a>,
}

async fn read_frame<'a>(
    stream: &mut (impl AsyncReadExt + Unpin),
    max_tx_bytes: u32,
    frame_budget: &'a Semaphore,
) -> io::Result<Option<InboundFrame<'a>>> {
    let len = stream.read_u32().await?;
    if len == 0 {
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
    async fn relay_sends_snapshot_and_new_transactions() -> io::Result<()> {
        let local = "127.0.0.1:0";
        use crate::peer_tls::tests::relay;
        let first = TcpListener::bind(local).await?;
        let second = TcpListener::bind(local).await?;
        let second_addr = second.local_addr()?;
        let (first_bus, _) = broadcast::channel(8);
        let (second_bus, _) = broadcast::channel(8);
        let (delivered, mut messages) = mpsc::channel(2);
        let second_task = tokio::spawn(run(
            second,
            vec![],
            relay(2, 1, first.local_addr()?),
            second_bus,
            128,
            Vec::new,
            move |tx| {
                let delivered = delivered.clone();
                async move { delivered.send(tx).await.unwrap() }
            },
        ));
        let first_task = tokio::spawn(run(
            first,
            vec![second_addr],
            relay(1, 2, second_addr),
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
        first_bus.send(Bytes::new()).unwrap();
        first_bus.send(Bytes::from_static(b"new")).unwrap();
        assert_eq!(
            timeout(Duration::from_secs(3), messages.recv())
                .await
                .unwrap(),
            Some(Bytes::from_static(b"new")),
        );
        first_task.abort();
        second_task.abort();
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
                        bus.send(Bytes::from_static(b"pending")).unwrap();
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
        client.write_all(b"XIANTX02").await.unwrap();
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
}

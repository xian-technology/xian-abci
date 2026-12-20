//! Optional admission socket for private, two-stream qualification.

use super::{MAX_FRAME, Reply, Request, Role, handshake, reject, requests, send};
use anyhow::Result;
use std::{
    io,
    net::Shutdown,
    os::unix::net::{UnixListener, UnixStream},
    sync::{
        Mutex,
        mpsc::{SyncSender, sync_channel},
    },
    thread,
    time::Duration,
};

const ADMISSION_LIMIT: usize = 11 * 1024 * 1024;
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);
// Bound threads for incomplete handshakes. Only one can hold the admission slot.
const MAX_SECONDARY_WORKERS: usize = 8;

fn accept_consensus(listener: &UnixListener) -> Result<UnixStream> {
    loop {
        let (mut stream, _) = listener.accept()?;
        stream.set_read_timeout(Some(HANDSHAKE_TIMEOUT))?;
        if let Ok(hello) = handshake(
            &mut stream,
            Role::Consensus,
            "admission connection unavailable",
        ) {
            stream.set_read_timeout(None)?;
            send(&mut stream, Reply::Open(hello))?;
            return Ok(stream);
        }
    }
}

// The replica owns thread-local VM data. Hand decoded requests to its
// owner and keep all potentially blocking wire I/O off that thread.
pub fn serve_pair(
    listener: UnixListener,
    mut handle: impl FnMut(Request) -> Result<Reply>,
) -> Result<()> {
    type Call = (Request, SyncSender<Result<Reply>>);
    thread::scope(|scope| {
        let (dispatch, incoming) = sync_channel::<Call>(0);
        let sockets = scope.spawn(move || {
            serve_streams(listener, |request| {
                let (respond, reply) = sync_channel(0);
                dispatch.send((request, respond))?;
                reply.recv()?
            })
        });
        // The socket thread drops the last sender when consensus disconnects.
        for (request, response) in incoming {
            let _ = response.send(handle(request));
        }
        sockets.join().expect("socket thread panicked")
    })
}

fn serve_streams(
    listener: UnixListener,
    handle: impl Fn(Request) -> Result<Reply> + Sync,
) -> Result<()> {
    let consensus = accept_consensus(&listener)?;
    listener.set_nonblocking(true)?;
    let stop = consensus.try_clone()?;
    thread::scope(|scope| {
        let primary = scope.spawn(|| {
            requests(consensus, MAX_FRAME, |request| {
                if matches!(request, Request::Open(_) | Request::Query(_)) {
                    return Ok(Reply::Error(
                        "operation is unavailable on the consensus connection".into(),
                    ));
                }
                handle(request)
            })
        });
        let result = listen(listener, &handle, || primary.is_finished());
        // Also interrupt a blocked consensus read if the listener itself failed.
        let _ = stop.shutdown(Shutdown::Both);
        result?;
        primary.join().expect("consensus thread panicked")
    })
}

fn poll(listener: &UnixListener) -> io::Result<Option<UnixStream>> {
    match listener.accept() {
        Ok((stream, _)) => {
            stream.set_nonblocking(false)?;
            Ok(Some(stream))
        }
        Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
            thread::sleep(Duration::from_millis(5));
            Ok(None)
        }
        Err(e) if e.kind() == io::ErrorKind::Interrupted => Ok(None),
        Err(e) => Err(e),
    }
}

// A stalled handshake must not delay writer shutdown or a new connection.
fn listen(
    listener: UnixListener,
    handle: &(impl Fn(Request) -> Result<Reply> + Sync),
    done: impl Fn() -> bool,
) -> io::Result<()> {
    let gate = &Mutex::new(());
    thread::scope(|scope| {
        let mut workers: Vec<(UnixStream, thread::ScopedJoinHandle<'_, ()>)> = Vec::new();
        let result = (|| {
            while !done() {
                workers.retain(|(_, worker)| !worker.is_finished());
                if let Some(stream) = poll(&listener)?
                    && workers.len() < MAX_SECONDARY_WORKERS
                {
                    let socket = stream.try_clone()?;
                    let worker = scope.spawn(move || {
                        // Secondary I/O errors only terminate this stream.
                        let _ = secondary(stream, gate, handle);
                    });
                    workers.push((socket, worker));
                }
            }
            Ok(())
        })();
        for (stream, _) in workers {
            let _ = stream.shutdown(Shutdown::Both);
        }
        result
    })
}

fn secondary(
    mut stream: UnixStream,
    gate: &Mutex<()>,
    handle: impl Fn(Request) -> Result<Reply>,
) -> Result<()> {
    stream.set_read_timeout(Some(HANDSHAKE_TIMEOUT))?;
    let hello = handshake(
        &mut stream,
        Role::Admission,
        "consensus connection unavailable",
    )?;
    stream.set_read_timeout(None)?;
    let Ok(_active) = gate.try_lock() else {
        reject(
            &mut stream,
            &anyhow::anyhow!("admission connection unavailable"),
        );
        return Ok(());
    };
    send(&mut stream, Reply::Open(hello))?;
    requests(stream, ADMISSION_LIMIT, |request| match request {
        Request::CheckTx(_) => handle(request),
        _ => Ok(Reply::Error(
            "operation is unavailable on the admission connection".into(),
        )),
    })
}

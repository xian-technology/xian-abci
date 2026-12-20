use super::*;
use crate::wire::{self, Open, Role};
use prost::Message;
use std::io::{self, Cursor};

#[derive(Default)]
struct Socket {
    input: Cursor<Vec<u8>>,
    output: Vec<u8>,
    writes: Vec<usize>,
    disconnect: Option<usize>,
}

impl Read for Socket {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        // Split multi-byte frame prefixes and bodies across reads.
        let len = buf.len().min(1);
        self.input.read(&mut buf[..len])
    }
}

impl Write for Socket {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.writes.push(buf.len());
        if self.disconnect == Some(self.writes.len()) {
            return Err(io::ErrorKind::BrokenPipe.into());
        }
        self.output.extend_from_slice(buf);
        Ok(buf.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn open() -> Open {
    Open {
        version: 1,
        role: Role::Consensus.into(),
    }
}

impl Socket {
    fn send(&mut self, request: Request) {
        wire::Request {
            value: Some(request),
        }
        .encode_length_delimited(self.input.get_mut())
        .unwrap();
    }
    fn opened() -> Self {
        let mut socket = Self::default();
        socket.send(Request::Open(open()));
        socket
    }
    fn replies(&self) -> Vec<Reply> {
        let mut bytes = &self.output[..];
        let mut replies = Vec::new();
        while !bytes.is_empty() {
            replies.push(
                wire::Response::decode_length_delimited(&mut bytes)
                    .unwrap()
                    .value
                    .unwrap(),
            );
        }
        replies
    }
}

#[test]
fn handshake_requires_a_v1_consensus_open() {
    for invalid in [
        Request::Info(Default::default()),
        Request::Open(Open {
            version: 2,
            ..open()
        }),
        Request::Open(Open {
            role: Role::Admission.into(),
            ..open()
        }),
        Request::Open(Open {
            role: Role::Read.into(),
            ..open()
        }),
    ] {
        let mut socket = Socket::default();
        socket.send(invalid);
        assert!(serve(&mut socket, |_| unreachable!()).is_err());
        assert!(matches!(socket.replies().as_slice(), [Reply::Error(_)]));
    }
}

#[test]
fn session_dispatches_complete_frames_until_clean_eof() {
    let mut socket = Socket::opened();
    let request = Request::Info(wire::RequestInfo {
        version: "a".repeat(123),
    });
    socket.send(request.clone());
    // Exactly 128 bytes, so the frame prefix begins with 0x80.
    assert!(
        socket
            .input
            .get_ref()
            .windows(2)
            .any(|bytes| bytes == [128, 1])
    );
    socket.send(request.clone());
    let mut n = 0;
    serve(&mut socket, |received| {
        assert_eq!(received, request);
        n += 1;
        Ok(Reply::Info(wire::ApplicationInfo {
            time_nanos: n,
            ..Default::default()
        }))
    })
    .unwrap();
    assert_eq!(
        socket.replies(),
        [
            Reply::Open(open()),
            Reply::Info(wire::ApplicationInfo {
                time_nanos: 1,
                ..Default::default()
            }),
            Reply::Info(wire::ApplicationInfo {
                time_nanos: 2,
                ..Default::default()
            }),
        ]
    );
}

#[test]
fn protocol_and_application_errors_are_terminal() {
    for invalid in [
        Request::Open(open()),
        Request::Query(Default::default()),
        Request::Info(Default::default()),
    ] {
        let mut socket = Socket::opened();
        socket.send(invalid);
        socket.send(Request::CommitBlock(Default::default()));
        assert!(
            serve(&mut socket, |request| {
                assert!(matches!(request, Request::Info(_)));
                anyhow::bail!("wrong parent")
            })
            .is_err()
        );
        assert!(matches!(
            socket.replies().as_slice(),
            [Reply::Open(_), Reply::Error(_)]
        ));
    }
}

#[test]
fn rejects_partial_invalid_empty_and_oversized_requests() {
    let mut oversized = vec![];
    prost::encode_length_delimiter(96 * 1024 * 1024 + 1, &mut oversized).unwrap();
    for bytes in [
        vec![0x80],
        vec![0x80; 10],
        vec![3, 1],
        vec![1, 0xff],
        vec![0],
        oversized,
    ] {
        let mut socket = Socket::opened();
        socket.input.get_mut().extend(bytes);
        assert!(serve(&mut socket, |_| unreachable!()).is_err());
        assert!(matches!(
            socket.replies().as_slice(),
            [Reply::Open(_), Reply::Error(_)]
        ));
    }
}

fn finalized() -> Reply {
    Reply::FinalizeBlock(wire::ResponseFinalizeBlock {
        events: vec![
            wire::Event::default(),
            wire::Event {
                r#type: "a".into(),
                ..Default::default()
            },
        ],
        tx_results: vec![
            wire::ExecTxResult {
                data: vec![123; 128 * 1024 + 7].into(),
                gas_used: 55,
                ..Default::default()
            };
            3
        ],
        validator_updates: vec![wire::ValidatorUpdate {
            power: 3,
            ..Default::default()
        }],
        consensus_param_updates: Some(Default::default()),
        app_hash: vec![42; 32],
    })
}

#[test]
fn streamed_frames_are_byte_exact_and_bounded() {
    for reply in [finalized(), Reply::FinalizeBlock(Default::default())] {
        let mut socket = Socket::opened();
        socket.send(Request::FinalizeBlock(Default::default()));
        serve(&mut socket, |_| Ok(reply.clone())).unwrap();
        let mut expected = Vec::new();
        for response in [Reply::Open(open()), reply] {
            wire::Response {
                value: Some(response),
            }
            .encode_length_delimited(&mut expected)
            .unwrap();
        }
        assert_eq!(socket.output.len(), expected.len());
        assert!(socket.output == expected);
        assert!(socket.writes.iter().all(|len| *len <= 64 * 1024));
    }
}

#[test]
fn a_partial_response_must_never_be_followed_by_an_error_frame() {
    let mut socket = Socket::opened();
    socket.send(Request::FinalizeBlock(Default::default()));
    socket.send(Request::CommitBlock(Default::default()));
    socket.disconnect = Some(3);
    assert!(
        serve(&mut socket, |request| {
            assert!(matches!(request, Request::FinalizeBlock(_)));
            Ok(finalized())
        })
        .is_err()
    );
    assert_eq!(socket.writes.len(), 3);
    assert_eq!(socket.writes[1], 64 * 1024);
}

#[test]
fn response_limits_apply_before_the_first_write() {
    // All receipts share one byte array while their encoded size exceeds 2 GiB.
    let mut socket = Socket::opened();
    socket.send(Request::FinalizeBlock(Default::default()));
    let result = serve(&mut socket, |_| {
        Ok(Reply::FinalizeBlock(wire::ResponseFinalizeBlock {
            tx_results: vec![
                wire::ExecTxResult {
                    data: vec![0; 1 << 20].into(),
                    ..Default::default()
                };
                2048
            ],
            ..Default::default()
        }))
    });
    assert!(result.unwrap_err().to_string().contains("exceeds"));
    assert!(matches!(
        socket.replies().as_slice(),
        [Reply::Open(_), Reply::Error(_)]
    ));
}

#[test]
fn handshake_size_limit_is_inclusive() {
    for size in [64, 65] {
        let mut frame = wire::Request {
            value: Some(Request::Open(open())),
        }
        .encode_to_vec();
        // Unknown padding field within the protobuf request.
        frame.extend([0x0a, (size - frame.len() - 2) as u8]);
        frame.resize(size, 0);
        let mut socket = Socket::default();
        socket.input.get_mut().push(size as u8);
        socket.input.get_mut().extend(frame);
        let result = serve(&mut socket, |_| unreachable!());
        assert_eq!(result.is_ok(), size == 64);
    }
}

#[test]
fn frame_limits_are_inclusive_and_specific_to_finalize() {
    for (value, maximum) in [
        (Reply::FinalizeBlock(Default::default()), i32::MAX as usize),
        (Reply::Info(Default::default()), 96 * 1024 * 1024),
        (Reply::Error("rejected".into()), 96 * 1024 * 1024),
    ] {
        let response = wire::Response { value: Some(value) };
        assert!(fits(maximum, &response));
        assert!(!fits(maximum + 1, &response));
    }
}

#[test]
fn entries_release_full_chunks_before_the_block_is_complete() {
    let entry = wire::ExecTxResult {
        data: vec![1; 42 * 1024].into(),
        ..Default::default()
    };
    let mut socket = Socket::default();
    let mut pending = Vec::new();
    write_entries(&mut socket, &mut pending, 2, vec![entry; 3]).unwrap();
    assert_eq!(socket.writes, [64 * 1024]);
    assert!(pending.len() < 64 * 1024);
    assert!(!pending.is_empty());
}

use std::{
    os::unix::net::{UnixListener, UnixStream},
    time::Duration,
};

fn serve_accepting(
    listener: UnixListener,
    handle: impl FnMut(Request) -> Result<Dispatch>,
) -> Result<()> {
    serve_pair(listener, |_| Ok(Default::default()), handle)
}

fn send_request(peer: &mut UnixStream, op: Request) {
    peer.write_all(&wire::Request { value: Some(op) }.encode_length_delimited_to_vec())
        .unwrap();
}

fn exchange(peer: &mut UnixStream, op: Request) -> Reply {
    send_request(peer, op);
    response(peer)
}

fn response(peer: &mut UnixStream) -> Reply {
    let mut frame = vec![0; read_size(peer).unwrap().unwrap()];
    peer.read_exact(&mut frame).unwrap();
    wire::Response::decode(frame.as_slice())
        .unwrap()
        .value
        .unwrap()
}

fn connected(path: &std::path::Path) -> UnixStream {
    let stream = UnixStream::connect(path).unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(3)))
        .unwrap();
    stream
}

fn opened(path: &std::path::Path, role: Role) -> UnixStream {
    let mut stream = connected(path);
    let hello = Open {
        role: role.into(),
        ..open()
    };
    assert_eq!(
        exchange(&mut stream, Request::Open(hello)),
        Reply::Open(hello)
    );
    stream
}

#[test]
fn secondary_limit_and_partial_handshake_do_not_affect_consensus() {
    let dir = tempfile::tempdir_in("/tmp").unwrap();
    let path = dir.path().join("app.sock");
    let listener = UnixListener::bind(&path).unwrap();
    let server = std::thread::spawn(|| {
        serve_accepting(listener, |request| match request {
            Request::Info(_) => Ok(Dispatch::Ready(Reply::Info(Default::default()))),
            _ => unreachable!(),
        })
    });
    let mut primary = opened(&path, Role::Consensus);
    let mut pending = connected(&path);
    pending.write_all(&[0x80]).unwrap();
    let mut secondary = opened(&path, Role::Admission);
    assert_eq!(
        exchange(&mut secondary, Request::CheckTx(Default::default())),
        Reply::CheckTx(Default::default())
    );
    let mut prefix = vec![];
    encode_length_delimiter(11 * 1024 * 1024 + 1, &mut prefix).unwrap();
    secondary.write_all(&prefix).unwrap();
    assert!(matches!(response(&mut secondary), Reply::Error(_)));
    assert!(matches!(
        exchange(&mut primary, Request::Query(Default::default())),
        Reply::Error(_)
    ));
    assert_eq!(
        exchange(&mut primary, Request::Info(Default::default())),
        Reply::Info(Default::default())
    );
    drop(primary);
    assert_eq!(pending.read(&mut [0]).unwrap(), 0);
    server.join().unwrap().unwrap();
}

#[test]
fn readers_are_one_shot_with_a_bounded_frame_and_close_on_consensus_loss() {
    let dir = tempfile::tempdir_in("/tmp").unwrap();
    let path = dir.path().join("app.sock");
    let listener = UnixListener::bind(&path).unwrap();
    let server = std::thread::spawn(|| {
        serve_accepting(listener, |request| match request {
            Request::Info(_) => Ok(Dispatch::Ready(Reply::Info(Default::default()))),
            Request::Query(_) => Ok(Dispatch::Ready(Reply::Query(Default::default()))),
            _ => unreachable!(),
        })
    });
    let mut pending = connected(&path);
    pending.write_all(&[0x80]).unwrap();
    let mut early = opened(&path, Role::Read);
    assert_eq!(
        exchange(&mut early, Request::Info(Default::default())),
        Reply::Info(Default::default())
    );
    assert_eq!(early.read(&mut [0]).unwrap(), 0);
    let primary = opened(&path, Role::Consensus);
    let mut read = opened(&path, Role::Read);
    let mut prefix = vec![];
    encode_length_delimiter(11 * 1024 * 1024 + 1, &mut prefix).unwrap();
    read.write_all(&prefix).unwrap();
    assert_eq!(read.read(&mut [0]).unwrap(), 0);
    let mut read = opened(&path, Role::Read);
    assert_eq!(
        exchange(&mut read, Request::Query(Default::default())),
        Reply::Query(Default::default())
    );
    assert_eq!(read.read(&mut [0]).unwrap(), 0);
    let mut empty = opened(&path, Role::Read);
    empty.write_all(&[0]).unwrap();
    assert_eq!(
        response(&mut empty),
        Reply::Error("operation is unavailable on the read connection".into())
    );
    let mut idle = opened(&path, Role::Read);
    drop(primary);
    assert_eq!(idle.read(&mut [0]).unwrap(), 0);
    server.join().unwrap().unwrap();
}

#[test]
fn a_deferred_reader_does_not_hold_the_owner() {
    use std::sync::mpsc::channel;

    let dir = tempfile::tempdir_in("/tmp").unwrap();
    let path = dir.path().join("app.sock");
    let listener = UnixListener::bind(&path).unwrap();
    let (started, waiting) = channel();
    let (release, continue_read) = channel();
    let server = std::thread::spawn(move || {
        let mut signal = Some((started, continue_read));
        serve_accepting(listener, |request| match request {
            Request::Info(_) => Ok(Dispatch::Ready(Reply::Info(Default::default()))),
            Request::Query(_) => {
                let (started, continue_read) = signal.take().unwrap();
                Ok(Dispatch::Later(Box::new(move || {
                    started.send(())?;
                    continue_read.recv_timeout(Duration::from_secs(5))?;
                    Ok(Reply::Query(Default::default()))
                })))
            }
            _ => unreachable!(),
        })
    });
    let mut primary = opened(&path, Role::Consensus);
    let mut reader = opened(&path, Role::Read);
    let query =
        std::thread::spawn(move || exchange(&mut reader, Request::Query(Default::default())));
    waiting.recv_timeout(Duration::from_secs(3)).unwrap();
    assert_eq!(
        exchange(&mut primary, Request::Info(Default::default())),
        Reply::Info(Default::default())
    );
    release.send(()).unwrap();
    assert_eq!(query.join().unwrap(), Reply::Query(Default::default()));
    drop(primary);
    server.join().unwrap().unwrap();
}

#[test]
fn admission_progresses_while_the_owner_is_busy() {
    use std::sync::mpsc::channel;

    let dir = tempfile::tempdir_in("/tmp").unwrap();
    let path = dir.path().join("app.sock");
    let listener = UnixListener::bind(&path).unwrap();
    let (started, waiting) = channel();
    let (release, resume) = channel();
    let server = std::thread::spawn(move || {
        serve_accepting(listener, |request| {
            started.send(())?;
            resume.recv_timeout(Duration::from_secs(5))?;
            Ok(Dispatch::Ready(match request {
                Request::Query(_) => Reply::Query(Default::default()),
                Request::FinalizeBlock(_) => Reply::FinalizeBlock(Default::default()),
                _ => unreachable!(),
            }))
        })
    });
    let mut primary = opened(&path, Role::Consensus);
    let mut admission = opened(&path, Role::Admission);
    let mut reader = opened(&path, Role::Read);
    for (peer, request, expected) in [
        (
            &mut reader,
            Request::Query(Default::default()),
            Reply::Query(Default::default()),
        ),
        (
            &mut primary,
            Request::FinalizeBlock(Default::default()),
            Reply::FinalizeBlock(Default::default()),
        ),
    ] {
        send_request(peer, request);
        waiting.recv_timeout(Duration::from_secs(3)).unwrap();
        assert_eq!(
            exchange(&mut admission, Request::CheckTx(Default::default())),
            Reply::CheckTx(Default::default())
        );
        release.send(()).unwrap();
        assert_eq!(response(peer), expected);
    }
    drop(primary);
    server.join().unwrap().unwrap();
}

#[test]
fn admission_cannot_observe_a_partially_published_parent() {
    use std::sync::mpsc::{RecvTimeoutError, channel};

    let dir = tempfile::tempdir_in("/tmp").unwrap();
    let path = dir.path().join("app.sock");
    let listener = UnixListener::bind(&path).unwrap();
    let (started, waiting) = channel();
    let (release, resume) = channel();
    let (checked, seen) = channel();
    let server = std::thread::spawn(move || {
        serve_pair(
            listener,
            |tx| {
                checked.send(tx.to_vec())?;
                Ok(Default::default())
            },
            |request| {
                started.send(())?;
                resume.recv_timeout(Duration::from_secs(5))?;
                Ok(Dispatch::Ready(match request {
                    Request::InitChain(_) => Reply::InitChain(Default::default()),
                    Request::CommitBlock(_) => Reply::CommitBlock(Default::default()),
                    _ => unreachable!(),
                }))
            },
        )
    });
    let mut primary = opened(&path, Role::Consensus);
    let mut admission = opened(&path, Role::Admission);
    for op in [
        Request::InitChain(Default::default()),
        Request::CommitBlock(Default::default()),
    ] {
        send_request(&mut primary, op);
        waiting.recv_timeout(Duration::from_secs(3)).unwrap();
        send_request(
            &mut admission,
            Request::CheckTx(wire::RequestCheckTx {
                tx: vec![1, 2, 3],
                ..Default::default()
            }),
        );
        assert_eq!(
            seen.recv_timeout(Duration::from_millis(100)),
            Err(RecvTimeoutError::Timeout)
        );
        release.send(()).unwrap();
        let _ = response(&mut primary);
        assert_eq!(
            seen.recv_timeout(Duration::from_secs(3)).unwrap(),
            [1, 2, 3]
        );
        assert_eq!(response(&mut admission), Reply::CheckTx(Default::default()));
    }
    drop(primary);
    server.join().unwrap().unwrap();
}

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

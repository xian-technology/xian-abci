//! The native child serves only pay verification on its private stream.
use std::io::Write;
use std::process::{Command, Stdio};

#[test]
fn isolated_worker_rejects_malformed_records_without_losing_framing() {
    let mut child = Command::new(env!("CARGO_BIN_EXE_xian-replay"))
        .arg("--private-payment-worker")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut input = child.stdin.take().unwrap();
    for _ in 0..2 {
        input.write_all(&[1; 32]).unwrap();
        for field in [b"test".as_slice(), b"invalid", b""] {
            input
                .write_all(&(field.len() as u32).to_le_bytes())
                .unwrap();
            input.write_all(field).unwrap();
        }
    }
    drop(input);
    let output = child.wait_with_output().unwrap();
    assert!(output.status.success());
    assert_eq!(output.stdout, [0; 8]);
}

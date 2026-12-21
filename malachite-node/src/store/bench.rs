//! Store cost per block row at realistic sizes. Run in release mode:
//! `cargo test --release --locked block_row_costs -- --ignored --nocapture`.

use std::time::{Duration, Instant};

use bytes::Bytes;

use super::{ChainState, Store, decided};
use crate::consensus::{PrivateKey, Validator, ValidatorSet};

fn validators() -> ValidatorSet {
    ValidatorSet::new(
        (1..=5u8)
            .map(|seed| Validator::new(PrivateKey::from([seed; 32]).public_key(), 1))
            .collect(),
    )
    .unwrap()
}

fn genesis() -> ChainState {
    ChainState {
        domain: [3; 32],
        height: 0,
        time_nanos: 10,
        hash: None,
        app_hash: vec![0; 32],
        earliest: None,
        last_validators: None,
        certificate: Bytes::new(),
        current_validators: validators(),
        next_validators: validators(),
    }
}

fn median(mut samples: Vec<Duration>) -> Duration {
    samples.sort_unstable();
    samples[samples.len() / 2]
}

/// Writes `blocks` rows of `txs` transactions of `tx_bytes` each (with a
/// `result_bytes` execution result per transaction), then reads each back.
fn measure(label: &str, blocks: u64, txs: usize, tx_bytes: usize, result_bytes: usize) {
    let directory = tempfile::tempdir().unwrap();
    let store = Store::open(directory.path()).unwrap();
    let mut state = genesis();
    store.init(&state).unwrap();
    let (mut writes, mut reads) = (Vec::new(), Vec::new());
    let mut row_bytes = 0;
    for height in 1..=blocks {
        let raw: Vec<Vec<u8>> = (0..txs)
            .map(|index| {
                let mut tx = vec![height as u8; tx_bytes];
                tx[..8].copy_from_slice(&(index as u64).to_le_bytes());
                tx
            })
            .collect();
        let mut decision = decided(height, 10 + height, state.hash, raw.clone(), validators());
        decision.response = vec![7; 64 + txs * result_bytes];
        row_bytes = postcard::experimental::serialized_size(&decision).unwrap();
        let started = Instant::now();
        store.stage(&decision, &raw).unwrap();
        state = store.complete(&state, &decision, &[]).unwrap();
        writes.push(started.elapsed());
    }
    for height in 1..=blocks {
        let started = Instant::now();
        assert!(store.block(height).unwrap().is_some());
        reads.push(started.elapsed());
    }
    println!(
        "{label}: row {row_bytes} B, write median {:?}, read median {:?}",
        median(writes),
        median(reads)
    );
}

#[test]
#[ignore = "release-mode measurement"]
fn block_row_costs() {
    for _ in 0..3 {
        measure("empty", 300, 0, 0, 0);
        measure("1k txs", 100, 1_000, 400, 250);
        measure("max block", 20, 8_192, 1_016, 300);
    }
}

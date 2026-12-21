use std::time::Duration;

use anyhow::{Context, Result, ensure};

use super::{BLOCKS, ChainState, EvidenceLimits, RetentionPolicy, Store};
use crate::abci::ReadApplication;
use crate::backend::Backend;
use crate::consensus::{BlockValue, MAX_BLOCK_TXS};
use crate::store::{Reader, tx_hash};

// Limit each writer turn by block count, encoded decision bytes and tx keys.
// One large but valid block must always fit. Leave whole-file compaction to
// stopped replicas. redb reuses freed pages during subsequent writes.
const MAX_BLOCKS: u64 = 64;
const MAX_BATCH_BYTES: usize = 16 * 1024 * 1024;

pub async fn maintain_history(
    backend: Backend,
    reader: ReadApplication,
    keep: Option<u64>,
) -> Result<()> {
    let Some(keep) = keep else {
        return std::future::pending().await;
    };
    let idle = Duration::from_secs(2);
    let mut pause = idle;
    loop {
        tokio::time::sleep(pause).await;
        pause = idle;
        if backend.store().published_height() <= keep {
            continue;
        }
        let result = maintain_once(backend.clone(), &reader, keep).await;
        match result {
            Err(error) => tracing::warn!(%error, "history maintenance deferred"),
            Ok(0) => (),
            Ok(removed) => {
                tracing::info!(removed, "pruned expired history");
                // Additional backlog may remain. Yield between writer turns.
                pause = Duration::from_millis(100);
            }
        }
    }
}

async fn maintain_once(backend: Backend, reader: &ReadApplication, keep: u64) -> Result<u64> {
    let policy = RetentionPolicy::read(reader).await?;
    tokio::task::spawn_blocking(move || backend.store().prune_batch(keep, policy)).await?
}

impl Store {
    pub(in crate::store) fn prune_batch(&self, keep: u64, policy: RetentionPolicy) -> Result<u64> {
        Reader::Prune.observe(self.prune_expired(keep, policy))
    }

    fn prune_expired(&self, keep: u64, policy: RetentionPolicy) -> Result<u64> {
        let (state, floor) = self.state_and_floor()?;
        let state = state.context("store not initialized")?;
        policy.verify(&state)?;
        let end = policy
            .ceiling()
            .min(state.height.saturating_sub(keep - 1))
            .min(floor.saturating_add(MAX_BLOCKS));
        if end <= floor {
            return Ok(0);
        }

        // Decode and hash before acquiring the writer. apply_prune rejects a
        // new or pending decision if consensus advanced while we planned.
        let (retain, keys) = self.plan_batch(floor, end, &state, &policy.evidence)?;
        if retain == floor {
            return Ok(0);
        }
        self.apply_prune(retain, &state, &policy.evidence, Some(&keys))
    }

    fn plan_batch(
        &self,
        floor: u64,
        end: u64,
        state: &ChainState,
        limits: &EvidenceLimits,
    ) -> Result<(u64, Vec<[u8; 32]>)> {
        let read = self.0.begin_read()?;
        let blocks = read.open_table(BLOCKS)?;
        let mut keys = Vec::new();
        let mut bytes = 0;
        let mut retain = floor;
        for height in floor..end {
            let row = blocks.get(height)?.context("missing block")?;
            if !fits_byte_budget(bytes, row.value().len()) {
                break;
            }
            let decision = crate::store::decode_decision(row.value(), height)?;
            if !append_keys(&mut keys, decision, limits, state)? {
                break;
            }
            bytes += row.value().len();
            retain += 1;
        }
        Ok((retain, keys))
    }
}

fn fits_byte_budget(used: usize, next: usize) -> bool {
    used == 0 || used.saturating_add(next) <= MAX_BATCH_BYTES
}

fn append_keys(
    keys: &mut Vec<[u8; 32]>,
    decision: super::Decision,
    limits: &EvidenceLimits,
    state: &ChainState,
) -> Result<bool> {
    if !limits.expired(state, &decision) {
        return Ok(false);
    }
    let block = BlockValue::decode(&decision.value)?;
    ensure!(
        block.height == decision.height,
        "stored block height mismatch"
    );
    if keys.len() + block.txs.len() > MAX_BLOCK_TXS {
        return Ok(false);
    }
    keys.extend(block.txs.iter().map(|tx| tx_hash(tx)));
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn one_large_block_can_always_make_progress() {
        assert!(fits_byte_budget(0, MAX_BATCH_BYTES + 1));
        assert!(fits_byte_budget(1, MAX_BATCH_BYTES - 1));
        assert!(!fits_byte_budget(1, MAX_BATCH_BYTES));
        assert!(!fits_byte_budget(MAX_BATCH_BYTES + 1, 1));
    }
}

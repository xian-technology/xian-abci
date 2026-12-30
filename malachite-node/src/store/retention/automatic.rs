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

// Committed rows are immutable. Track the newest suffix that fits, independent
// of the actual floor (which evidence or the index can hold back). Rebuild
// lazily on restart, without store migrations or work on the consensus writer.
#[derive(Clone, Copy)]
struct HistoryWindow {
    limit: u64,
    // Only this task removes rows online. Track the actual floor separately
    // from the target so a deferred prune is retried even at an idle head.
    floor: u64,
    first: u64,
    last: u64,
    bytes: u64,
}

impl HistoryWindow {
    fn new(limit: u64) -> Self {
        Self {
            limit,
            floor: 1,
            first: 1,
            last: 0,
            bytes: 0,
        }
    }

    fn keep_for(&self, height: u64, minimum: u64) -> u64 {
        // Count any newer, unmeasured blocks as protected too.
        minimum.max(height.saturating_sub(self.first - 1))
    }

    fn needs_policy(&self, head: u64, minimum: u64) -> bool {
        self.first > self.floor && head.saturating_sub(self.floor) >= minimum
    }

    async fn scan(&mut self, source: Backend) -> Result<bool> {
        let head = source.store().published_height();
        if self.next_height(head).is_none() {
            return Ok(false);
        }
        let mut current = *self;
        let (updated, more) = tokio::task::spawn_blocking(move || {
            let more = current.advance(source.store())?;
            Ok::<_, anyhow::Error>((current, more))
        })
        .await??;
        *self = updated;
        Ok(more)
    }

    // Read a bounded number of rows in a short-lived snapshot. Even a
    // partially measured window can only underestimate how much to remove.
    fn advance(&mut self, store: &Store) -> Result<bool> {
        let head = store.published_height();
        let read = store.0.begin_read()?;
        let blocks = read.open_table(BLOCKS)?;
        if self.last == 0 {
            self.floor = crate::store::history_floor(&blocks)?;
            self.first = self.floor;
            self.last = self.first - 1;
        }
        self.measure(head, |height| {
            Ok(blocks
                .get(height)?
                .context("missing history row")?
                .value()
                .len())
        })
    }

    fn next_height(&self, head: u64) -> Option<u64> {
        if self.bytes > self.limit {
            Some(self.first)
        } else if self.last < head {
            Some(self.last + 1)
        } else {
            None
        }
    }

    fn measure(&mut self, head: u64, row_size: impl Fn(u64) -> Result<usize>) -> Result<bool> {
        let mut scanned = 0;
        for _ in 0..4096 {
            let Some(height) = self.next_height(head) else {
                return Ok(false);
            };
            let size = row_size(height)?;
            if !fits_byte_budget(scanned, size) {
                break;
            }
            self.include_or_drop(height, size as u64)?;
            scanned += size;
            if scanned >= MAX_BATCH_BYTES {
                break;
            }
        }
        Ok(self.next_height(head).is_some())
    }

    fn include_or_drop(&mut self, height: u64, size: u64) -> Result<()> {
        if height > self.last {
            self.bytes = self
                .bytes
                .checked_add(size)
                .context("history size overflow")?;
            self.last = height;
        } else {
            self.bytes = self
                .bytes
                .checked_sub(size)
                .context("history size changed")?;
            self.first += 1;
        }
        Ok(())
    }
}

pub async fn maintain_history(
    backend: Backend,
    reader: ReadApplication,
    limits: Option<super::Limits>,
) -> Result<()> {
    let Some(limits) = limits else {
        return std::future::pending().await;
    };
    let keep = limits.keep_blocks;
    let mut window = limits.max_history_bytes.map(HistoryWindow::new);
    let idle = Duration::from_secs(2);
    let mut pause = idle;
    loop {
        tokio::time::sleep(pause).await;
        pause = idle;
        if backend.store().published_height() <= keep {
            continue;
        }
        let result = maintain_once(
            backend.clone(),
            RetentionPolicy::read(&reader),
            keep,
            &mut window,
        )
        .await;
        match result {
            Err(error) => tracing::warn!(%error, "history maintenance deferred"),
            Ok((0, false)) => (),
            Ok((removed, _)) => {
                if removed > 0 {
                    tracing::info!(removed, "pruned expired history");
                }
                // Yield between bounded scan or writer turns.
                pause = Duration::from_millis(100);
            }
        }
    }
}

async fn maintain_once(
    backend: Backend,
    policy: impl Future<Output = Result<RetentionPolicy>>,
    minimum: u64,
    window: &mut Option<HistoryWindow>,
) -> Result<(u64, bool)> {
    let mut scanning = false;
    if let Some(current) = window {
        scanning = current.scan(backend.clone()).await?;
        if !current.needs_policy(backend.store().published_height(), minimum) {
            return Ok((0, scanning));
        }
    }
    let policy = policy.await?;
    let keep = window.map_or(minimum, |w| w.keep_for(policy.height, minimum));
    let removed =
        tokio::task::spawn_blocking(move || backend.store().prune_batch(keep, policy)).await??;
    if let Some(current) = window {
        current.floor += removed;
    }
    Ok((removed, scanning))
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
    use crate::store::sealed;
    use crate::store::tests::{decided, policy, validator_history};

    #[tokio::test]
    async fn history_budget_only_queries_policy_for_removable_rows() {
        let (backend, _, _home) = crate::backend::tests::scripted_backend(Default::default()).await;
        let unavailable = || async { anyhow::bail!("policy unavailable") };
        let store = backend.store();
        let mut state = crate::store::tests::genesis();
        store.init(&state).unwrap();
        for height in 1..=4 {
            let block = decided(height, 10 + height * 10, state.hash, vec![]);
            store.stage(&block, &[]).unwrap();
            state = store.complete(&state, &block, &[]).unwrap();
        }
        let mut window = Some(HistoryWindow::new(1_000_000_000));
        let pass = maintain_once(backend.clone(), unavailable(), 2, &mut window).await;
        assert_eq!(pass.unwrap(), (0, false));

        // A failed policy read must be retried even with no new commits.
        let mut window = Some(HistoryWindow::new(1));
        assert!(
            maintain_once(backend.clone(), unavailable(), 2, &mut window)
                .await
                .is_err()
        );
        // Evidence, an unverified index and a lagging index can all defer work.
        for (index, age, removed) in [
            (None, 50, 0),
            (Some(0), 1, 0),
            (Some(2), 1, 1),
            (None, 1, 1),
        ] {
            let read = async { Ok(policy(&state, index, age)) };
            let pass = maintain_once(backend.clone(), read, 2, &mut window).await;
            assert_eq!(pass.unwrap(), (removed, false));
        }
        assert_eq!(store.history_floor().unwrap(), 3);
        // The configured minimum protects the rest, including after a restart.
        for mut remaining in [window, Some(HistoryWindow::new(1))] {
            let pass = maintain_once(backend.clone(), unavailable(), 2, &mut remaining).await;
            assert_eq!(pass.unwrap(), (0, false));
        }

        // Count-only pruning still uses the policy and the same minimum.
        let next = decided(5, 60, state.hash, vec![]);
        store.stage(&next, &[]).unwrap();
        let state = store.complete(&state, &next, &[]).unwrap();
        let read = async { Ok(policy(&state, None, 1)) };
        let pass = maintain_once(backend, read, 2, &mut None).await;
        assert_eq!(pass.unwrap(), (1, false));
    }

    #[tokio::test]
    async fn history_budget_restart_scans_multiple_batches_without_policy_reads() {
        const ROWS: u64 = 8_193;
        let (backend, _, _home) = crate::backend::tests::scripted_backend(Default::default()).await;
        let store = backend.store();
        // Only row lengths are measured. Populate three scan passes in one write.
        let write = store.0.begin_write().unwrap();
        let row = sealed(&decided(1, 20, None, vec![]));
        {
            let mut blocks = write.open_table(BLOCKS).unwrap();
            for height in 1..=ROWS {
                blocks.insert(height, row.as_slice()).unwrap();
            }
        }
        write.commit().unwrap();
        store.1.send_replace(ROWS);
        let mut window = Some(HistoryWindow::new(ROWS * row.len() as u64));
        for more in [true, true, false, false] {
            let read = async { panic!("no pruning candidate at or below budget") };
            let pass = maintain_once(backend.clone(), read, 2, &mut window).await;
            assert_eq!(pass.unwrap(), (0, more));
        }
        assert_eq!(window.unwrap().last, ROWS);
    }

    #[test]
    fn one_large_block_can_always_make_progress() {
        assert!(fits_byte_budget(0, MAX_BATCH_BYTES + 1));
        assert!(fits_byte_budget(1, MAX_BATCH_BYTES - 1));
        assert!(!fits_byte_budget(1, MAX_BATCH_BYTES));
        assert!(!fits_byte_budget(MAX_BATCH_BYTES + 1, 1));
    }

    #[test]
    fn history_budget_resumes_across_batches_without_recounting_the_tail() {
        let mut window = HistoryWindow::new(1_000_000_000);
        // Each row fills a scan pass. Four exactly fit the configured GB.
        let row = |_| Ok(250_000_000);
        for _ in 0..3 {
            assert!(window.measure(4, row).unwrap());
            assert_eq!(window.keep_for(4, 2), 4);
        }
        assert!(!window.measure(4, row).unwrap());
        assert!(!window.measure(4, |_| panic!("already measured")).unwrap());
        assert!(window.measure(5, row).unwrap());
        assert_eq!(window.keep_for(5, 2), 5);
        assert!(!window.measure(5, row).unwrap());
        assert_eq!(window.keep_for(5, 2), 4);
        // Unmeasured blocks cannot move the planned cutoff.
        assert_eq!(window.keep_for(8, 2), 7);
    }

    #[test]
    fn history_budget_counts_committed_rows_and_prunes_only_the_excess() {
        let dir = tempfile::tempdir().unwrap();
        let (store, state) = validator_history(dir.path(), 6);
        let size = |h| sealed(&store.block(h).unwrap().unwrap()).len() as u64;
        let total = (1..=6).map(size).sum::<u64>();
        let mut exact = HistoryWindow::new(total);
        assert!(!exact.advance(&store).unwrap());
        assert_eq!(exact.keep_for(6, 2), 6);
        let mut window = HistoryWindow::new(total - size(1) - 1);
        assert!(!window.advance(&store).unwrap());
        let prune = |minimum, indexed, age| {
            store
                .prune_batch(window.keep_for(6, minimum), policy(&state, indexed, age))
                .unwrap()
        };
        assert_eq!(prune(2, None, 50), 0);
        assert_eq!(prune(2, Some(0), 1), 0);
        assert_eq!(prune(5, None, 1), 1);
        assert_eq!(prune(2, Some(2), 1), 0);
        assert_eq!(prune(2, None, 1), 1);
        assert_eq!(prune(2, None, 1), 0);
        assert_eq!(store.history_floor().unwrap(), 3);
        assert!(store.transaction(&tx_hash(&[2])).unwrap().is_none());
        assert!(store.transaction(&tx_hash(&[3])).unwrap().is_some());
        let next = decided(7, 80, state.hash, vec![vec![7; 4096]]);
        store.stage(&next, &[vec![7; 4096]]).unwrap();
        assert!(!window.advance(&store).unwrap());
        assert_eq!(window.keep_for(6, 2), 4);
        store.complete(&state, &next, &[]).unwrap();
        assert!(!window.advance(&store).unwrap());
        assert_eq!(window.keep_for(7, 2), 2);
        drop(store);
        let store = Store::open(dir.path()).unwrap();
        let mut restarted = HistoryWindow::new(total);
        assert!(!restarted.advance(&store).unwrap());
        assert_eq!(restarted.keep_for(7, 2), 2);
    }
}

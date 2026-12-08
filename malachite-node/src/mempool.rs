use std::collections::{BTreeMap, HashMap, hash_map::Entry};
use std::ops::Bound::{Excluded, Unbounded};
use std::time::{Duration, Instant};

use bytes::Bytes;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Insert {
    Accepted,
    Duplicate,
    Full,
}

struct Pending {
    tx: Bytes,
    received: Instant,
}

/// In-memory queue of admitted transactions, interpreted against the application
/// state by the caller. The ordered index owns arrival order, and the reverse
/// index permits immediate removal without scanning or leaving tombstones.
pub struct Pool {
    ordered: BTreeMap<u64, Pending>,
    positions: HashMap<Bytes, u64>,
    next_position: u64,
    rechecked_through: Option<u64>,
    bytes: usize,
    max_count: usize,
    max_bytes: usize,
    ttl: Duration,
}

impl Pool {
    pub fn new(max_count: usize, max_bytes: usize, ttl: Duration) -> Self {
        Self {
            ordered: BTreeMap::new(),
            positions: HashMap::new(),
            next_position: 0,
            rechecked_through: None,
            bytes: 0,
            max_count,
            max_bytes,
            ttl,
        }
    }

    pub(crate) fn len(&self) -> usize {
        self.ordered.len()
    }

    pub fn bytes(&self) -> usize {
        self.bytes
    }

    pub fn contains(&self, tx: &[u8]) -> bool {
        self.positions.contains_key(tx)
    }

    pub fn can_fit(&self, size: usize) -> bool {
        self.len() < self.max_count && size <= self.max_bytes - self.bytes
    }

    pub fn insert(&mut self, tx: Bytes, now: Instant) -> Insert {
        self.expire(now);
        let can_fit = self.can_fit(tx.len());
        let Entry::Vacant(reverse_entry) = self.positions.entry(tx.clone()) else {
            return Insert::Duplicate;
        };
        if !can_fit {
            return Insert::Full;
        }

        let position = self.next_position;
        self.next_position += 1;
        self.bytes += tx.len();
        reverse_entry.insert(position);
        self.ordered.insert(position, Pending { tx, received: now });
        Insert::Accepted
    }

    /// Take a bounded FIFO selection, skipping individual transactions that
    /// cannot fit in the remaining budget.
    pub fn candidates(&self, max_bytes: usize) -> Vec<Bytes> {
        let mut remaining = max_bytes;
        let mut selected = Vec::new();
        for entry in self.ordered.values() {
            if remaining == 0 {
                break;
            }
            if entry.tx.len() <= remaining {
                remaining -= entry.tx.len();
                selected.push(entry.tx.clone());
            }
        }
        selected
    }

    pub fn first(&self, limit: usize) -> Vec<Bytes> {
        self.ordered
            .values()
            .take(limit)
            .map(|entry| entry.tx.clone())
            .collect()
    }

    /// Walk past previously selected entries and wrap once. The sequence
    /// cursor survives removal of an entry and keeps proposal order intact.
    pub fn recheck_candidates(&mut self, limit: usize) -> Vec<Bytes> {
        let limit = limit.min(self.len());
        let start = self.rechecked_through.map_or(Unbounded, Excluded);
        let ordered = self.ordered.range((start, Unbounded)).chain(&self.ordered);
        let mut selected = Vec::with_capacity(limit);
        for (&position, pending) in ordered.take(limit) {
            selected.push(pending.tx.clone());
            self.rechecked_through = Some(position);
        }
        selected
    }

    pub fn remove(&mut self, tx: &[u8]) {
        if let Some(position) = self.positions.remove(tx) {
            let removed = self.ordered.remove(&position).expect("indexed queue entry");
            self.bytes -= removed.tx.len();
        }
    }

    pub fn remove_committed(&mut self, txs: &[Vec<u8>]) {
        for tx in txs {
            self.remove(tx);
        }
    }

    /// Calls to insert and expire use monotonic observation times from the
    /// queue's single writer, so expired entries form a prefix.
    pub fn expire(&mut self, now: Instant) {
        while let Some((_, entry)) = self.ordered.first_key_value() {
            if now.duration_since(entry.received) < self.ttl {
                break;
            }
            let (_, entry) = self.ordered.pop_first().expect("observed queue entry");
            self.positions.remove(entry.tx.as_ref());
            self.bytes -= entry.tx.len();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn queue_is_bounded_and_preserves_arrival_order() {
        let now = Instant::now();
        let mut pool = Pool::new(2, 5, Duration::from_secs(10));
        assert_eq!(
            pool.insert(Bytes::from_static(b"ab"), now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"ab"), now),
            Insert::Duplicate
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"cde"), now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"cde"), now),
            Insert::Duplicate
        );
        assert_eq!(pool.insert(Bytes::from_static(b"f"), now), Insert::Full);
        assert_eq!(
            pool.candidates(5),
            [Bytes::from_static(b"ab"), Bytes::from_static(b"cde")]
        );
        assert_eq!(pool.len(), 2);
        assert_eq!(pool.bytes(), 5);
        pool.remove_committed(&[b"ab".to_vec()]);
        assert!(!pool.contains(b"ab"));
        assert_eq!(pool.insert(Bytes::from_static(b"f"), now), Insert::Accepted);
        pool.expire(now + Duration::from_secs(10));
        assert!(pool.candidates(5).is_empty());
        assert_eq!(pool.len(), 0);
        assert_eq!(pool.bytes(), 0);
    }

    #[test]
    fn bytes_and_count_are_independent_limits() {
        let now = Instant::now();
        let mut pool = Pool::new(3, 5, Duration::from_secs(10));
        assert_eq!(
            pool.insert(Bytes::from_static(b"abcd"), now),
            Insert::Accepted
        );
        assert_eq!(pool.insert(Bytes::from_static(b"ef"), now), Insert::Full);
        assert_eq!(pool.insert(Bytes::from_static(b"e"), now), Insert::Accepted);

        let mut pool = Pool::new(1, 5, Duration::from_secs(10));
        assert_eq!(pool.insert(Bytes::from_static(b"a"), now), Insert::Accepted);
        assert_eq!(pool.insert(Bytes::from_static(b"b"), now), Insert::Full);
    }

    #[test]
    fn reaping_budget_skips_large_entries_without_removal() {
        let now = Instant::now();
        let mut pool = Pool::new(4, 16, Duration::from_secs(10));
        for tx in [b"too long".as_slice(), b"a", b"bc", b"d"] {
            assert_eq!(pool.insert(Bytes::from_static(tx), now), Insert::Accepted);
        }
        assert_eq!(
            pool.candidates(3),
            [Bytes::from_static(b"a"), Bytes::from_static(b"bc")]
        );
        assert!(pool.candidates(0).is_empty());
        assert_eq!(pool.len(), 4);
    }

    #[test]
    fn expiry_preserves_unexpired_entries_and_allows_readmission() {
        let now = Instant::now();
        let ttl = Duration::from_secs(10);
        let mut pool = Pool::new(2, 2, ttl);
        assert_eq!(pool.insert(Bytes::from_static(b"a"), now), Insert::Accepted);
        assert_eq!(
            pool.insert(Bytes::from_static(b"b"), now + Duration::from_secs(1)),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"a"), now + ttl),
            Insert::Accepted
        );
        pool.remove_committed(&[b"z".to_vec()]);
        assert_eq!(
            pool.candidates(2),
            [Bytes::from_static(b"b"), Bytes::from_static(b"a")]
        );
        assert_eq!(pool.bytes(), 2);
    }

    #[test]
    fn rechecks_rotate_past_still_valid_entries_without_changing_proposal_order() {
        let now = Instant::now();
        let mut pool = Pool::new(4, 4, Duration::from_secs(10));
        let txs = [b"a", b"b", b"c", b"d"].map(|tx| Bytes::from_static(tx));
        for tx in &txs {
            assert_eq!(pool.insert(tx.clone(), now), Insert::Accepted);
        }

        assert_eq!(pool.recheck_candidates(2), txs[..2]);
        assert!(pool.recheck_candidates(0).is_empty());
        assert_eq!(pool.recheck_candidates(1), txs[2..3]);
        assert_eq!(
            pool.recheck_candidates(10),
            [
                txs[3].clone(),
                txs[0].clone(),
                txs[1].clone(),
                txs[2].clone()
            ]
        );
        assert_eq!(pool.candidates(4), txs);
    }

    #[test]
    fn rechecks_continue_after_removing_the_cursor_and_refilling_capacity() {
        let now = Instant::now();
        let mut pool = Pool::new(3, 3, Duration::from_secs(10));
        let [a, b, c, d, e] = [b"a", b"b", b"c", b"d", b"e"].map(|tx| Bytes::from_static(tx));
        for tx in [&a, &b, &c] {
            assert_eq!(pool.insert(tx.clone(), now), Insert::Accepted);
        }
        assert_eq!(pool.recheck_candidates(2), [a.clone(), b.clone()]);
        pool.remove_committed(&[b.to_vec()]);
        assert_eq!(pool.insert(d.clone(), now), Insert::Accepted);
        assert_eq!(pool.insert(e.clone(), now), Insert::Full);
        assert_eq!(pool.recheck_candidates(2), [c.clone(), d.clone()]);
        assert_eq!(pool.recheck_candidates(2), [a, c]);
        pool.expire(now + Duration::from_secs(10));
        assert!(pool.recheck_candidates(3).is_empty());
        assert_eq!(
            pool.insert(e.clone(), now + Duration::from_secs(10)),
            Insert::Accepted
        );
        assert_eq!(pool.recheck_candidates(3), [e]);
    }
}

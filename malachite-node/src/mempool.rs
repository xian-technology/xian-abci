use std::collections::{BTreeMap, HashMap, hash_map::Entry};
use std::ops::Bound::{Excluded, Unbounded};
use std::time::{Duration, Instant};

use bytes::Bytes;

use crate::store::TransactionIndex;

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Insert {
    Accepted,
    Duplicate,
    /// Another pending transaction holds this sender and nonce.
    Conflict(Bytes),
    Full,
}

/// The sender and nonce the application reported for an admitted transaction.
#[derive(Clone, Debug, Eq, Hash, PartialEq)]
pub struct NonceSlot {
    pub sender: String,
    pub nonce: u64,
}

struct Pending {
    tx: Bytes,
    received: Instant,
    slot: Option<NonceSlot>,
}

impl Pending {
    /// Whether a proposal may only take this candidate directly after its
    /// sender's previous nonce: a lower nonce is pending here, or one may
    /// still be in transit during `grace` after arrival.
    fn waits(&self, lowest: &HashMap<&str, u64>, now: Instant, grace: Duration) -> bool {
        self.slot.as_ref().is_some_and(|slot| {
            lowest
                .get(slot.sender.as_str())
                .is_some_and(|&low| slot.nonce > low)
                || now.duration_since(self.received) < grace
        })
    }
}

/// In-memory queue of admitted transactions, interpreted against the application
/// state by the caller. The ordered index owns arrival order, and the reverse
/// index permits immediate removal without scanning or leaving tombstones.
/// Mempool policy, not a consensus rule: one pending transaction per sender
/// and nonce, so a client learns at once that its nonce is taken.
pub struct Pool {
    ordered: BTreeMap<u64, Pending>,
    positions: HashMap<Bytes, u64>,
    slots: HashMap<NonceSlot, u64>,
    next_position: u64,
    rechecked_through: Option<u64>,
    bytes: usize,
    max_count: usize,
    max_bytes: usize,
    recent: [TransactionIndex; 2],
    ttl: Duration,
}

impl Pool {
    pub fn new(max_count: usize, max_bytes: usize, ttl: Duration) -> Self {
        Self {
            ordered: BTreeMap::new(),
            positions: HashMap::new(),
            slots: HashMap::new(),
            next_position: 0,
            rechecked_through: None,
            bytes: 0,
            max_count,
            recent: Default::default(),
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

    pub fn insert(&mut self, tx: Bytes, slot: Option<NonceSlot>, now: Instant) -> Insert {
        self.expire(now);
        let can_fit = self.can_fit(tx.len());
        let Entry::Vacant(reverse_entry) = self.positions.entry(tx.clone()) else {
            return Insert::Duplicate;
        };
        if let Some(position) = slot.as_ref().and_then(|slot| self.slots.get(slot)) {
            return Insert::Conflict(self.ordered[position].tx.clone());
        }
        if !can_fit {
            return Insert::Full;
        }

        let position = self.next_position;
        self.next_position += 1;
        self.bytes += tx.len();
        reverse_entry.insert(position);
        if let Some(slot) = &slot {
            self.slots.insert(slot.clone(), position);
        }
        self.ordered.insert(
            position,
            Pending {
                tx,
                received: now,
                slot,
            },
        );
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

    /// Candidates for a local proposal and whether each must not skip a
    /// nonce. Selection is FIFO within `max_bytes`, but each sender's
    /// positions take that sender's transactions in nonce order, the order
    /// the sender signed and block validation requires. So later nonces that
    /// arrived first never crowd out the nonce they wait for, and a sender
    /// whose next nonce does not fit adds nothing more. A candidate waits
    /// while a lower nonce from its sender is pending here, and for `grace`
    /// after arrival for one that may still be in transit.
    pub fn proposal(
        &self,
        max_bytes: usize,
        now: Instant,
        grace: Duration,
    ) -> (Vec<Bytes>, Vec<bool>) {
        let mut queues = HashMap::<&str, BTreeMap<u64, &Pending>>::new();
        for entry in self.ordered.values() {
            if let Some(slot) = &entry.slot {
                queues
                    .entry(&slot.sender)
                    .or_default()
                    .insert(slot.nonce, entry);
            }
        }
        let lowest: HashMap<&str, u64> = queues
            .iter()
            .filter_map(|(&sender, queue)| Some((sender, *queue.first_key_value()?.0)))
            .collect();
        let selected = self.nonce_ordered(max_bytes, queues);
        let hold = selected
            .iter()
            .map(|entry| entry.waits(&lowest, now, grace))
            .collect();
        (
            selected.into_iter().map(|entry| entry.tx.clone()).collect(),
            hold,
        )
    }

    /// FIFO within `max_bytes`, where a sender's position takes the lowest
    /// nonce left in its queue. A sender whose next nonce does not fit
    /// gets no further positions.
    fn nonce_ordered<'a>(
        &'a self,
        max_bytes: usize,
        mut queues: HashMap<&'a str, BTreeMap<u64, &'a Pending>>,
    ) -> Vec<&'a Pending> {
        let mut remaining = max_bytes;
        let mut selected = Vec::new();
        for entry in self.ordered.values() {
            if remaining == 0 {
                break;
            }
            let mut queue = entry
                .slot
                .as_ref()
                .and_then(|slot| queues.get_mut(slot.sender.as_str()));
            let Some(entry) = (match &mut queue {
                Some(queue) => queue.pop_first().map(|(_, next)| next),
                None => Some(entry),
            }) else {
                continue;
            };
            if entry.tx.len() <= remaining {
                remaining -= entry.tx.len();
                selected.push(entry);
            } else if let Some(queue) = queue {
                queue.clear();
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
            self.release(removed);
        }
    }

    fn release(&mut self, removed: Pending) {
        self.bytes -= removed.tx.len();
        if let Some(slot) = removed.slot {
            self.slots.remove(&slot);
        }
    }

    /// Only relay admission consults this window. RPC submissions still
    /// receive the application's live result, including nonce errors.
    pub fn recently_committed(&self, hash: &[u8; 32]) -> bool {
        self.recent.iter().any(|block| block.contains(hash))
    }

    pub fn remove_committed(&mut self, txs: &[Vec<u8>], index: TransactionIndex) {
        self.recent.rotate_right(1);
        self.recent[0] = index;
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
            self.release(entry);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn finish(pool: &mut Pool, txs: &[Vec<u8>]) {
        pool.remove_committed(txs, TransactionIndex::new(txs));
    }

    #[test]
    fn delayed_relays_are_filtered_even_for_transactions_missing_locally() {
        let mut pool = Pool::new(4, 1024, Duration::from_secs(10));
        let hash = crate::store::tx_hash(b"prior");
        assert!(!pool.recently_committed(&hash));
        finish(&mut pool, &[b"prior".to_vec()]);
        assert!(pool.recently_committed(&hash));
        assert!(!pool.recently_committed(&crate::store::tx_hash(b"other")));
        assert!(!pool.contains(b"prior"));
        finish(&mut pool, &[]);
        assert!(pool.recently_committed(&hash));
        finish(&mut pool, &[]);
        assert!(!pool.recently_committed(&hash));
    }

    #[test]
    fn queue_is_bounded_and_preserves_arrival_order() {
        let now = Instant::now();
        let mut pool = Pool::new(2, 5, Duration::from_secs(10));
        assert_eq!(
            pool.insert(Bytes::from_static(b"ab"), None, now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"ab"), None, now),
            Insert::Duplicate
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"cde"), None, now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"cde"), None, now),
            Insert::Duplicate
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"f"), None, now),
            Insert::Full
        );
        assert_eq!(
            pool.candidates(5),
            [Bytes::from_static(b"ab"), Bytes::from_static(b"cde")]
        );
        assert_eq!(pool.len(), 2);
        assert_eq!(pool.bytes(), 5);
        finish(&mut pool, &[b"ab".to_vec()]);
        assert!(!pool.contains(b"ab"));
        assert_eq!(
            pool.insert(Bytes::from_static(b"f"), None, now),
            Insert::Accepted
        );
        pool.expire(now + Duration::from_secs(10));
        assert!(pool.candidates(5).is_empty());
        assert_eq!(pool.len(), 0);
        assert_eq!(pool.bytes(), 0);
    }

    #[test]
    fn proposals_order_each_sender_by_nonce_and_hold_possible_gaps() {
        let now = Instant::now();
        let grace = Duration::from_secs(3);
        let mut pool = Pool::new(8, 64, Duration::from_secs(300));
        let [a7, b9, a5, p, a6] =
            ["a7", "b9", "a5", "p", "a6"].map(|tx| Bytes::from_static(tx.as_bytes()));
        for (tx, slot) in [
            (&a7, slot("a", 7)),
            (&b9, slot("b", 9)),
            (&a5, slot("a", 5)),
            (&p, None),
            (&a6, slot("a", 6)),
        ] {
            assert_eq!(pool.insert(tx.clone(), slot, now), Insert::Accepted);
        }
        // Sender a keeps its positions 0, 2 and 4; others never move.
        let order = vec![a5.clone(), b9.clone(), a6.clone(), p.clone(), a7.clone()];
        // Fresh: any sender may still be missing a nonce in transit.
        assert_eq!(
            pool.proposal(64, now, grace),
            (order.clone(), vec![true, true, true, false, true])
        );
        // Settled: only a nonce above one pending here keeps waiting.
        assert_eq!(
            pool.proposal(64, now + grace, grace),
            (order, vec![false, false, true, false, true])
        );
        // Within the byte budget a sender's positions take its lowest nonces.
        assert_eq!(
            pool.proposal(6, now + grace, grace),
            (
                vec![a5.clone(), b9.clone(), a6.clone()],
                vec![false, false, true]
            )
        );
        finish(&mut pool, &[a5.to_vec(), a6.to_vec()]);
        assert_eq!(
            pool.proposal(64, now + grace, grace),
            (vec![a7, b9, p], vec![false, false, false])
        );
    }

    #[test]
    fn held_later_nonces_never_crowd_a_senders_lowest_nonce_out_of_the_proposal() {
        // Large later nonces arrive first and fill the byte window; the
        // missing nonce follows within the grace period. Every windowed
        // transaction is then held behind a nonce the window left out, so
        // no proposer could include anything that arrived after them.
        let now = Instant::now();
        let grace = Duration::from_secs(3);
        let mut pool = Pool::new(8, 64, Duration::from_secs(300));
        let [s1, s2, s0, v0, s3] =
            [&b"s1---"[..], b"s2---", b"0", b"v", b"3"].map(Bytes::from_static);
        for (tx, slot) in [
            (&s1, slot("s", 1)),
            (&s2, slot("s", 2)),
            (&s0, slot("s", 0)),
            (&v0, slot("v", 0)),
            // Never selected: it could only follow s2, which does not fit.
            (&s3, slot("s", 3)),
        ] {
            assert_eq!(pool.insert(tx.clone(), slot, now), Insert::Accepted);
        }
        assert_eq!(
            pool.proposal(10, now + grace, grace),
            (vec![s0, s1, v0], vec![false, true, false])
        );
    }

    fn slot(sender: &str, nonce: u64) -> Option<NonceSlot> {
        Some(NonceSlot {
            sender: sender.into(),
            nonce,
        })
    }

    #[test]
    fn a_pending_sender_nonce_refuses_other_transactions_until_it_leaves() {
        let now = Instant::now();
        let ttl = Duration::from_secs(10);
        let mut pool = Pool::new(8, 64, ttl);
        let [a, b, c, d] = [b"a", b"b", b"c", b"d"].map(|tx| Bytes::from_static(tx));
        assert_eq!(
            pool.insert(a.clone(), slot("alice", 5), now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(a.clone(), slot("alice", 5), now),
            Insert::Duplicate
        );
        assert_eq!(
            pool.insert(b.clone(), slot("alice", 5), now),
            Insert::Conflict(a.clone())
        );
        assert!(!pool.contains(&b));
        // Other nonces, other senders and transactions without an identity pass.
        assert_eq!(
            pool.insert(c.clone(), slot("alice", 6), now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(d.clone(), slot("bob", 5), now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"e"), None, now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"f"), None, now),
            Insert::Accepted
        );

        // Commit, recheck removal and expiry each release the slot.
        finish(&mut pool, &[a.to_vec()]);
        assert_eq!(
            pool.insert(b.clone(), slot("alice", 5), now),
            Insert::Accepted
        );
        pool.remove(&b);
        assert_eq!(
            pool.insert(a.clone(), slot("alice", 5), now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(b.clone(), slot("alice", 6), now),
            Insert::Conflict(c.clone())
        );
        pool.expire(now + ttl);
        assert_eq!(pool.len(), 0);
        assert_eq!(
            pool.insert(b.clone(), slot("alice", 6), now + ttl),
            Insert::Accepted
        );
        assert_eq!(pool.bytes(), 1);
    }

    #[test]
    fn bytes_and_count_are_independent_limits() {
        let now = Instant::now();
        let mut pool = Pool::new(3, 5, Duration::from_secs(10));
        assert_eq!(
            pool.insert(Bytes::from_static(b"abcd"), None, now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"ef"), None, now),
            Insert::Full
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"e"), None, now),
            Insert::Accepted
        );

        let mut pool = Pool::new(1, 5, Duration::from_secs(10));
        assert_eq!(
            pool.insert(Bytes::from_static(b"a"), None, now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"b"), None, now),
            Insert::Full
        );
    }

    #[test]
    fn reaping_budget_skips_large_entries_without_removal() {
        let now = Instant::now();
        let mut pool = Pool::new(4, 16, Duration::from_secs(10));
        for tx in [b"too long".as_slice(), b"a", b"bc", b"d"] {
            assert_eq!(
                pool.insert(Bytes::from_static(tx), None, now),
                Insert::Accepted
            );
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
        assert_eq!(
            pool.insert(Bytes::from_static(b"a"), None, now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"b"), None, now + Duration::from_secs(1)),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"a"), None, now + ttl),
            Insert::Accepted
        );
        finish(&mut pool, &[b"z".to_vec()]);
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
            assert_eq!(pool.insert(tx.clone(), None, now), Insert::Accepted);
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
            assert_eq!(pool.insert(tx.clone(), None, now), Insert::Accepted);
        }
        assert_eq!(pool.recheck_candidates(2), [a.clone(), b.clone()]);
        finish(&mut pool, &[b.to_vec()]);
        assert_eq!(pool.insert(d.clone(), None, now), Insert::Accepted);
        assert_eq!(pool.insert(e.clone(), None, now), Insert::Full);
        assert_eq!(pool.recheck_candidates(2), [c.clone(), d.clone()]);
        assert_eq!(pool.recheck_candidates(2), [a, c]);
        pool.expire(now + Duration::from_secs(10));
        assert!(pool.recheck_candidates(3).is_empty());
        assert_eq!(
            pool.insert(e.clone(), None, now + Duration::from_secs(10)),
            Insert::Accepted
        );
        assert_eq!(pool.recheck_candidates(3), [e]);
    }
}

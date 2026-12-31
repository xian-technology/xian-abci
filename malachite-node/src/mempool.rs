use std::collections::{BTreeMap, HashMap, btree_map::Values, hash_map::Entry};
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
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct NonceSlot {
    pub sender: String,
    pub nonce: u64,
}

struct Pending {
    tx: Bytes,
    received: Instant,
    slot: Option<NonceSlot>,
}

/// The pending transactions of one sender.
#[derive(Default)]
struct Held {
    /// Queue position by nonce.
    nonces: BTreeMap<u64, u64>,
    bytes: usize,
}

/// In-memory queue of admitted transactions, interpreted against the application
/// state by the caller. The ordered index owns arrival order, and the reverse
/// index permits immediate removal without scanning or leaving tombstones.
/// Mempool policy, not a consensus rule: one pending transaction per sender
/// and nonce, so a client learns at once that its nonce is taken. Once the
/// pool is half full, each sender is held to its share, so that a few senders
/// cannot keep everyone else out.
pub struct Pool {
    ordered: BTreeMap<u64, Pending>,
    positions: HashMap<Bytes, u64>,
    senders: HashMap<String, Held>,
    next_position: u64,
    rechecked_through: Option<u64>,
    recheck_end: u64,
    bytes: usize,
    max_count: usize,
    max_bytes: usize,
    sender_count: usize,
    sender_bytes: usize,
    recent: [TransactionIndex; 2],
    ttl: Duration,
}

impl Pool {
    pub fn new(max_count: usize, max_bytes: usize, ttl: Duration) -> Self {
        Self {
            ordered: BTreeMap::new(),
            positions: HashMap::new(),
            senders: HashMap::new(),
            next_position: 0,
            rechecked_through: None,
            recheck_end: 0,
            bytes: 0,
            max_count,
            recent: Default::default(),
            max_bytes,
            sender_count: max_count,
            sender_bytes: max_bytes,
            ttl,
        }
    }

    /// Set the share of one sender in a pool that is at least half full.
    pub fn limit_senders(mut self, count: usize, bytes: usize) -> Self {
        self.sender_count = count;
        self.sender_bytes = bytes;
        self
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

    /// One pending transaction always passes, whatever its size.
    fn exceeds_share(&self, held: &Held, size: usize) -> bool {
        let half_full = self.len() * 2 >= self.max_count || self.bytes * 2 >= self.max_bytes;
        half_full
            && !held.nonces.is_empty()
            && (held.nonces.len() >= self.sender_count || held.bytes + size > self.sender_bytes)
    }

    pub fn insert(&mut self, tx: Bytes, slot: Option<NonceSlot>, now: Instant) -> Insert {
        self.expire(now);
        if self.contains(&tx) {
            return Insert::Duplicate;
        }
        let held = slot
            .as_ref()
            .and_then(|slot| self.senders.get(&slot.sender));
        if let (Some(slot), Some(held)) = (&slot, held)
            && let Some(position) = held.nonces.get(&slot.nonce)
        {
            return Insert::Conflict(self.ordered[position].tx.clone());
        }
        if !self.can_fit(tx.len()) || held.is_some_and(|held| self.exceeds_share(held, tx.len())) {
            return Insert::Full;
        }

        let position = self.next_position;
        self.next_position += 1;
        self.bytes += tx.len();
        self.positions.insert(tx.clone(), position);
        if let Some(slot) = &slot {
            let held = self.senders.entry(slot.sender.clone()).or_default();
            held.nonces.insert(slot.nonce, position);
            held.bytes += tx.len();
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
        let mut queues = HashMap::new();
        let mut selected = Vec::new();
        let mut hold = Vec::new();
        let mut remaining = max_bytes;
        for entry in self.ordered.values() {
            if remaining == 0 {
                break;
            }
            let Some((next, later)) = self.proposal_entry(entry, &mut queues, remaining) else {
                continue;
            };
            if next.tx.len() <= remaining {
                remaining -= next.tx.len();
                selected.push(next.tx.clone());
                hold.push(
                    later || (next.slot.is_some() && now.duration_since(next.received) < grace),
                );
            }
        }
        (selected, hold)
    }

    /// Reuse the sender's nonce index and open a cursor only when needed.
    /// After its first candidate, every sender must wait for the lower nonce.
    fn proposal_entry<'a>(
        &'a self,
        entry: &'a Pending,
        queues: &mut HashMap<&'a str, Values<'a, u64, u64>>,
        remaining: usize,
    ) -> Option<(&'a Pending, bool)> {
        let Some(slot) = &entry.slot else {
            return Some((entry, false));
        };
        let nonces = &self.senders[&slot.sender].nonces;
        if nonces.len() == 1 {
            return Some((entry, false));
        }
        let (cursor, later) = match queues.entry(&slot.sender) {
            Entry::Vacant(first) => (first.insert(nonces.values()), false),
            Entry::Occupied(previous) => (previous.into_mut(), true),
        };
        let next = &self.ordered[cursor.next()?];
        if next.tx.len() > remaining {
            // No later nonce can pass this transaction.
            *cursor = Values::default();
            return None;
        }
        Some((next, later))
    }

    pub fn first(&self, limit: usize) -> Vec<Bytes> {
        self.ordered
            .values()
            .take(limit)
            .map(|entry| entry.tx.clone())
            .collect()
    }

    /// Walk past previously selected entries and wrap once. Remember where
    /// each rotation ends so steady arrivals cannot postpone older entries
    /// forever. Finish the batch even if it runs past that position.
    pub fn recheck_candidates(&mut self, limit: usize) -> Vec<Bytes> {
        let limit = limit.min(self.len());
        let start = self.rechecked_through.map_or(Unbounded, Excluded);
        let ordered = self.ordered.range((start, Unbounded)).chain(&self.ordered);
        let mut selected = Vec::with_capacity(limit);
        for (&position, pending) in ordered.take(limit) {
            if self.rechecked_through.is_none_or(|last| position <= last) {
                self.recheck_end = self.next_position;
            }
            selected.push(pending.tx.clone());
            self.rechecked_through = Some(position);
        }
        if self
            .rechecked_through
            .is_some_and(|last| last + 1 >= self.recheck_end)
        {
            self.rechecked_through = None;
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
        if let Some(slot) = removed.slot
            && let Entry::Occupied(mut held) = self.senders.entry(slot.sender)
        {
            held.get_mut().nonces.remove(&slot.nonce);
            held.get_mut().bytes -= removed.tx.len();
            if held.get().nonces.is_empty() {
                held.remove();
            }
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
    fn a_short_proposal_uses_the_nonce_and_arrival_time_of_a_late_predecessor() {
        let now = Instant::now();
        let mut pool = Pool::new(8192, 1 << 20, TTL);
        let early = Bytes::from_static(b"8");
        let late = Bytes::from_static(b"7");
        assert_eq!(
            pool.insert(early.clone(), slot("a", 8), now),
            Insert::Accepted
        );
        for i in 0..8190 {
            let sender = format!("other-{i}");
            let tx = Bytes::copy_from_slice(sender.as_bytes());
            assert_eq!(pool.insert(tx, slot(&sender, 0), now), Insert::Accepted);
        }
        let arrival = now + GRACE;
        assert_eq!(
            pool.insert(late.clone(), slot("a", 7), arrival),
            Insert::Accepted
        );
        assert_eq!(
            pool.proposal(1, arrival, GRACE),
            (vec![late.clone()], vec![true])
        );
        assert_eq!(
            pool.proposal(1, arrival + GRACE, GRACE),
            (vec![late.clone()], vec![false])
        );
        pool.remove(&late);
        assert_eq!(
            pool.proposal(1, arrival + GRACE, GRACE),
            (vec![early], vec![false])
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
    fn once_half_full_each_sender_keeps_only_its_share() {
        let now = Instant::now();
        let ttl = Duration::from_secs(10);
        let mut pool = Pool::new(8, 800, ttl).limit_senders(2, 100);
        let mut add = |name: &str, nonce, size: usize| {
            let tx = Bytes::from(format!("{name}{nonce}") + &"x".repeat(size - 2));
            pool.insert(tx, slot(name, nonce), now)
        };
        // A quiet node takes a whole batch.
        for nonce in 0..4 {
            assert_eq!(add("a", nonce, 10), Insert::Accepted);
        }
        assert_eq!(add("a", 4, 10), Insert::Full);
        assert_eq!(add("b", 0, 10), Insert::Accepted);
        assert_eq!(add("b", 1, 10), Insert::Accepted);
        assert_eq!(add("b", 2, 10), Insert::Full);
        // Leaving transactions free the sender's share again.
        for nonce in 0..3 {
            pool.remove(format!("a{nonce}xxxxxxxx").as_bytes());
        }
        assert_eq!(
            pool.insert(Bytes::from_static(b"c"), None, now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"a4"), slot("a", 4), now),
            Insert::Accepted
        );
        assert_eq!(
            pool.insert(Bytes::from_static(b"a5"), slot("a", 5), now),
            Insert::Full
        );
    }

    #[test]
    fn a_half_full_pool_also_shares_its_bytes() {
        let now = Instant::now();
        let mut pool = Pool::new(100, 800, Duration::from_secs(10)).limit_senders(50, 100);
        let mut add = |name: &str, nonce, size: usize| {
            let tx = Bytes::from(format!("{name}{nonce}") + &"x".repeat(size - 2));
            pool.insert(tx, slot(name, nonce), now)
        };
        assert_eq!(add("a", 0, 399), Insert::Accepted);
        assert_eq!(add("a", 1, 2), Insert::Accepted);
        assert_eq!(add("a", 2, 2), Insert::Full);
        // One large transaction always passes, a second one must fit the share.
        assert_eq!(add("b", 0, 150), Insert::Accepted);
        assert_eq!(add("b", 1, 2), Insert::Full);
        assert_eq!(add("c", 0, 60), Insert::Accepted);
        assert_eq!(add("c", 1, 41), Insert::Full);
        assert_eq!(add("c", 1, 40), Insert::Accepted);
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
    fn arrivals_after_a_complete_recheck_wait_for_the_older_pending_entries() {
        let now = Instant::now();
        let mut pool = Pool::new(4, 4, TTL);
        let [a, b, c] = [b"a", b"b", b"c"].map(|tx| Bytes::from_static(tx));
        for tx in [&a, &b] {
            assert_eq!(pool.insert(tx.clone(), None, now), Insert::Accepted);
        }
        assert_eq!(pool.recheck_candidates(2), [a.clone(), b.clone()]);
        assert_eq!(pool.insert(c, None, now), Insert::Accepted);
        assert_eq!(pool.recheck_candidates(2), [a, b]);
    }

    #[test]
    fn steady_commits_and_refills_cannot_starve_an_older_transaction_of_rechecks() {
        let now = Instant::now();
        let mut pool = Pool::new(17, 1024, TTL);
        let old = Bytes::from_static(b"older");
        assert_eq!(
            pool.insert(old.clone(), slot("a", 3), now),
            Insert::Accepted
        );
        let mut checked = 0;
        // Every block consumes and replaces a full recheck batch. A different
        // transaction may have spent a's nonce since the previous recheck.
        for block in 0..8 {
            let mut committed = Vec::new();
            for sender in 0..16 {
                let tx = vec![block, sender];
                let slot = slot(&format!("other-{sender}"), u64::from(block));
                assert_eq!(
                    pool.insert(Bytes::copy_from_slice(&tx), slot, now),
                    Insert::Accepted
                );
                committed.push(tx);
            }
            let batch = pool.recheck_candidates(16);
            assert_eq!(batch.len(), 16);
            checked += usize::from(batch.contains(&old));
            finish(&mut pool, &committed);
        }
        assert!(
            checked > 1,
            "the older transaction was checked only on entry"
        );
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

    /// Repeatable pseudo-random numbers (xorshift64).
    struct Random(u64);

    impl Random {
        fn below(&mut self, end: u64) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0 % end
        }
    }

    /// The pool's rules over one plain list in arrival order.
    #[derive(Default)]
    struct Model {
        entries: Vec<(Bytes, Option<NonceSlot>, Instant)>,
        recent: [Vec<Bytes>; 2],
    }

    const COUNT: usize = 24;
    const BYTES: usize = 160;
    const SHARE: (usize, usize) = (4, 40);
    const TTL: Duration = Duration::from_secs(40);
    const GRACE: Duration = Duration::from_secs(3);

    impl Model {
        fn bytes(&self) -> usize {
            self.entries.iter().map(|(tx, ..)| tx.len()).sum()
        }

        fn expire(&mut self, now: Instant) {
            self.entries.retain(|(_, _, at)| now - *at < TTL);
        }

        fn insert(&mut self, tx: &Bytes, slot: &Option<NonceSlot>, now: Instant) -> Insert {
            self.expire(now);
            if self.entries.iter().any(|(held, ..)| held == tx) {
                return Insert::Duplicate;
            }
            let taken =
                |held: &&(Bytes, Option<NonceSlot>, Instant)| slot.is_some() && held.1 == *slot;
            if let Some((held, ..)) = self.entries.iter().find(taken) {
                return Insert::Conflict(held.clone());
            }
            if self.entries.len() == COUNT || self.bytes() + tx.len() > BYTES {
                return Insert::Full;
            }
            if let Some(slot) = slot
                && (self.entries.len() * 2 >= COUNT || self.bytes() * 2 >= BYTES)
            {
                let own = self
                    .entries
                    .iter()
                    .filter(|(_, held, _)| held.as_ref().is_some_and(|s| s.sender == slot.sender));
                let sizes: Vec<_> = own.map(|(held, ..)| held.len()).collect();
                let bytes = sizes.iter().sum::<usize>() + tx.len();
                if !sizes.is_empty() && (sizes.len() >= SHARE.0 || bytes > SHARE.1) {
                    return Insert::Full;
                }
            }
            self.entries.push((tx.clone(), slot.clone(), now));
            Insert::Accepted
        }

        fn remove(&mut self, gone: &[Vec<u8>]) {
            self.entries
                .retain(|(tx, ..)| !gone.iter().any(|gone| gone == tx));
        }

        /// Every position takes its sender's lowest unused nonce.
        fn proposal(&self, max_bytes: usize, now: Instant) -> (Vec<Bytes>, Vec<bool>) {
            let nonces = |sender: &str| {
                let mut own: Vec<_> = self
                    .entries
                    .iter()
                    .filter(|(_, slot, _)| slot.as_ref().is_some_and(|s| s.sender == sender))
                    .collect();
                own.sort_by_key(|(_, slot, _)| slot.as_ref().unwrap().nonce);
                own
            };
            let mut used = HashMap::<String, usize>::new();
            let (mut txs, mut hold, mut left) = (vec![], vec![], max_bytes);
            for entry in &self.entries {
                let Some(slot) = &entry.1 else {
                    if entry.0.len() <= left {
                        left -= entry.0.len();
                        txs.push(entry.0.clone());
                        hold.push(false);
                    }
                    continue;
                };
                let own = nonces(&slot.sender);
                let next = used.entry(slot.sender.clone()).or_default();
                let Some((tx, _, at)) = own.get(*next) else {
                    continue;
                };
                if tx.len() > left {
                    *next = usize::MAX;
                    continue;
                }
                left -= tx.len();
                txs.push(tx.clone());
                hold.push(*next > 0 || now - *at < GRACE);
                *next += 1;
            }
            (txs, hold)
        }
    }

    /// The pool answers like the model and its three indexes stay in step.
    fn assert_same(pool: &Pool, model: &Model, now: Instant, budget: usize) {
        let held: Vec<_> = model.entries.iter().map(|(tx, ..)| tx.clone()).collect();
        assert_eq!(pool.first(usize::MAX), held);
        assert_eq!((pool.len(), pool.bytes()), (held.len(), model.bytes()));
        assert_eq!(pool.positions.len(), held.len());
        let slots = model.entries.iter().filter(|(_, slot, _)| slot.is_some());
        assert_eq!(
            pool.senders
                .values()
                .map(|own| own.nonces.len())
                .sum::<usize>(),
            slots.count()
        );
        assert!(pool.senders.values().all(|own| !own.nonces.is_empty()));
        assert_eq!(
            pool.proposal(budget, now, GRACE),
            model.proposal(budget, now)
        );
        let relayed = pool.candidates(budget);
        assert!(relayed.iter().map(Bytes::len).sum::<usize>() <= budget);
    }

    #[test]
    fn long_random_histories_match_a_plain_list_and_account_every_byte() {
        for seed in 1..=60 {
            let mut random = Random(0x9e37_79b9_7f4a_7c15_u64.wrapping_mul(seed));
            let mut pool = Pool::new(COUNT, BYTES, TTL).limit_senders(SHARE.0, SHARE.1);
            let mut model = Model::default();
            let mut now = Instant::now();
            // Every transaction that stays pending is rechecked within one
            // rotation, however many arrive or leave around it.
            let mut unchecked = HashMap::<Bytes, usize>::new();
            for _ in 0..1500 {
                match random.below(10) {
                    0..=5 => {
                        let nonce = random.below(9);
                        let sender = random.below(5);
                        let slot = (sender > 0).then(|| NonceSlot {
                            sender: format!("s{sender}"),
                            nonce,
                        });
                        let size = 3 + random.below(20) as usize;
                        let tx = format!("{sender}{nonce}{}", random.below(3)) + &"x".repeat(size);
                        let tx = Bytes::from(tx);
                        let fits = model.bytes() + tx.len() <= BYTES;
                        assert_eq!(pool.can_fit(tx.len()), fits && model.entries.len() < COUNT);
                        let expected = model.insert(&tx, &slot, now);
                        assert_eq!(pool.insert(tx.clone(), slot.clone(), now), expected);
                        // The admission path drops a holder that is no longer
                        // valid and inserts the newcomer in its place.
                        if let Insert::Conflict(holder) = expected
                            && random.below(2) == 0
                        {
                            pool.remove(&holder);
                            model.remove(&[holder.to_vec()]);
                            let expected = model.insert(&tx, &slot, now);
                            assert_eq!(pool.insert(tx, slot, now), expected);
                        }
                    }
                    6 => {
                        now += Duration::from_millis(random.below(12_000));
                        pool.expire(now);
                        model.expire(now);
                    }
                    7 | 8 => {
                        let mut block: Vec<_> = pool
                            .proposal(random.below(90) as usize, now, GRACE)
                            .0
                            .iter()
                            .map(|tx| tx.to_vec())
                            .collect();
                        block.push(format!("elsewhere{}", random.below(9)).into_bytes());
                        finish(&mut pool, &block);
                        model.remove(&block);
                        model.recent.rotate_right(1);
                        model.recent[0] = block.into_iter().map(Bytes::from).collect();
                        for tx in model.recent.iter().flatten() {
                            assert!(pool.recently_committed(&crate::store::tx_hash(tx)));
                            assert!(!pool.contains(tx) || model.recent[1].contains(tx));
                        }
                    }
                    _ => {
                        let limit = 1 + random.below(6) as usize;
                        let checked = pool.recheck_candidates(limit);
                        assert_eq!(checked.len(), limit.min(model.entries.len()));
                        unchecked.retain(|tx, _| pool.contains(tx) && !checked.contains(tx));
                        for (tx, ..) in &model.entries {
                            if !checked.contains(tx) {
                                let passed = unchecked.entry(tx.clone()).or_default();
                                *passed += limit;
                                assert!(
                                    *passed < 2 * COUNT + 6,
                                    "a transaction is never rechecked"
                                );
                            }
                        }
                        let refused: Vec<_> = checked
                            .iter()
                            .filter(|_| random.below(3) == 0)
                            .map(|tx| tx.to_vec())
                            .collect();
                        for tx in &refused {
                            pool.remove(tx);
                        }
                        model.remove(&refused);
                    }
                }
                let budget = random.below(200) as usize;
                assert_same(&pool, &model, now, budget);
            }
        }
    }
}

//! Transport hints only. Nothing here substitutes for block or transaction validation.
use crate::backend::MAX_PENDING_BYTES;
use crate::consensus::{BlockId, BlockValue, MAX_BLOCK_TXS};
use crate::store::tx_hash;
use bytes::Bytes;
use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};
use tokio::sync::{Notify, mpsc};

pub type Key = [u8; 32];
// Weak references to this wrapper release the channel allocation on close.
// Tokio's WeakSender would retain it until every outstanding claim expires.
pub type Pull = Arc<mpsc::Sender<Key>>;
// Canonical blocks begin with the consensus codec version, never this tag.
const TAG: &[u8; 4] = b"XC01";
const HEADER: usize = TAG.len() + 32;
pub const MIN_BODY: usize = 256;
const MAX_KEYS: usize = 4 * MAX_BLOCK_TXS;
const RETRY: Duration = Duration::from_millis(300);

pub fn is_compact(data: &[u8]) -> bool {
    data.starts_with(TAG) && data.len() > HEADER
}

pub fn identifier(data: &[u8]) -> BlockId {
    if is_compact(data) {
        BlockId(data[TAG.len()..HEADER].try_into().expect("fixed ID"))
    } else {
        BlockId::from_block_bytes(data)
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Source {
    Announcement,
    Proposal,
}

// A reconnect may replay the pending snapshot within the duplicate window.
// Remember which stream owns the pull without keeping its queue alive.
struct Request {
    source: Source,
    started: Instant,
    link: Weak<mpsc::Sender<Key>>,
}

impl Request {
    fn new(started: Instant, link: &Pull, source: Source) -> Self {
        Self {
            source,
            started,
            link: Arc::downgrade(link),
        }
    }

    fn active(&self, now: Instant) -> bool {
        now.duration_since(self.started) < Duration::from_secs(5)
            && self.link.upgrade().is_some_and(|link| !link.is_closed())
    }
}

#[derive(Default)]
struct State {
    bodies: HashMap<Key, Bytes>,
    shareable: HashSet<Key>,
    last_sweep: Option<Instant>,
    order: VecDeque<Key>,
    bytes: usize,
    requested: HashMap<Key, Request>,
    links: Vec<Pull>,
}

impl State {
    fn can_claim(&mut self, key: &Key, now: Instant, replace_probe: bool) -> bool {
        if self.bodies.contains_key(key) {
            return false;
        }
        if let Some(request) = self.requested.get(key) {
            // Reconstruction tries arbitrary peers. A retry or a real
            // announcement supersedes a probe, never a live announcement.
            return !request.active(now) || (replace_probe && request.source == Source::Proposal);
        }
        if self.requested.len() < MAX_KEYS {
            return true;
        }
        if self
            .last_sweep
            .is_some_and(|t| now.duration_since(t) < Duration::from_secs(1))
        {
            return false;
        }
        self.last_sweep = Some(now);
        self.requested.retain(|_, request| request.active(now));
        self.requested.len() < MAX_KEYS
    }
}

#[derive(Default, Clone)]
pub struct Cache {
    state: Arc<Mutex<State>>,
    arrived: Arc<Notify>,
}

impl Cache {
    pub fn subscribe(&self) -> (Pull, mpsc::Receiver<Key>) {
        let (tx, rx) = mpsc::channel(MAX_BLOCK_TXS);
        let tx = Arc::new(tx);
        let mut state = self.state.lock().unwrap();
        state.links.retain(|p| !p.is_closed());
        state.links.push(tx.clone());
        (tx, rx)
    }
    pub fn get(&self, hash: &Key) -> Option<Bytes> {
        self.state.lock().unwrap().bodies.get(hash).cloned()
    }
    // A fetched body can satisfy reconstruction independently of local
    // admission. Only admitted or locally proposed bytes may be served.
    pub fn serve(&self, key: &Key) -> Option<Bytes> {
        let state = self.state.lock().unwrap();
        state
            .shareable
            .contains(key)
            .then(|| state.bodies[key].clone())
    }
    pub fn receive(&self, tx: Bytes) -> bool {
        self.insert(tx, false).is_some()
    }
    pub fn remember(&self, tx: Bytes) -> Key {
        self.insert(tx, true).expect("local body")
    }

    fn insert(&self, tx: Bytes, local: bool) -> Option<Key> {
        let hash = tx_hash(&tx);
        let mut state = self.state.lock().unwrap();
        if state.requested.remove(&hash).is_none() && !local {
            return None;
        }
        if local {
            state.shareable.insert(hash);
        }
        if state.bodies.contains_key(&hash) {
            return Some(hash);
        }
        while state.bytes + tx.len() > MAX_PENDING_BYTES || state.order.len() >= MAX_KEYS {
            // The caller already limits each transaction to MAX_TX_BYTES.
            let first = state.order.pop_front().expect("nonempty bounded cache");
            state.shareable.remove(&first);
            state.bytes -= state.bodies.remove(&first).unwrap().len();
        }
        state.bytes += tx.len();
        state.order.push_back(hash);
        state.bodies.insert(hash, tx);
        drop(state);
        self.arrived.notify_waiters();
        Some(hash)
    }

    // Only one announcing stream owns a pull. Proposal probes can race it.
    pub fn claim(&self, hash: Key, link: &Pull) -> bool {
        let mut state = self.state.lock().unwrap();
        let now = Instant::now();
        if !state.can_claim(&hash, now, true) {
            return false;
        }
        state
            .requested
            .insert(hash, Request::new(now, link, Source::Announcement));
        true
    }

    pub fn compact(&self, raw: &Bytes, id: BlockId) -> Option<Bytes> {
        if raw.len() < 16384 {
            return None;
        }
        let mut value = BlockValue::decode(raw).ok()?;
        if value.txs.is_empty()
            || value.txs.iter().map(Vec::len).sum::<usize>() <= HEADER + 32 * value.txs.len()
        {
            return None;
        }
        for tx in &mut value.txs {
            *tx = self.remember(std::mem::take(tx).into()).to_vec();
        }
        let mut data = Vec::from(TAG.as_slice());
        data.extend_from_slice(&id.0);
        data.extend_from_slice(&value.encode().ok()?);
        Some(data.into())
    }

    fn request_missing(&self, keys: &[Key], attempt: usize) -> bool {
        let mut state = self.state.lock().unwrap();
        let links: Vec<_> = state
            .links
            .iter()
            .filter(|p| !p.is_closed())
            .cloned()
            .collect();
        if links.is_empty() {
            return false;
        }
        let now = Instant::now();
        for (i, key) in keys.iter().enumerate() {
            let link = &links[(i + attempt) % links.len()];
            if state.can_claim(key, now, attempt > 0) {
                if link.try_send(*key).is_ok() {
                    state
                        .requested
                        .insert(*key, Request::new(now, link, Source::Proposal));
                }
            } else if attempt > 0 && state.requested.contains_key(key) {
                // Retry a missing body without taking ownership away from
                // the stream that announced it.
                let _ = link.try_send(*key);
            }
        }
        true
    }

    async fn gather(&self, keys: &[Key], limit: usize) -> Option<Vec<Vec<u8>>> {
        let mut bodies = Vec::with_capacity(keys.len());
        let mut remaining = limit;
        for attempt in 0..3 {
            let deadline = tokio::time::Instant::now() + RETRY;
            let mut requested = false;
            loop {
                // Register before checking so a concurrent insert can't be missed.
                let notified = self.arrived.notified();
                while let Some(key) = keys.get(bodies.len()) {
                    let Some(tx) = self.get(key) else { break };
                    remaining = remaining.checked_sub(tx.len())?;
                    bodies.push(tx.to_vec());
                }
                if bodies.len() == keys.len() {
                    return Some(bodies);
                }
                if !requested && !self.request_missing(&keys[bodies.len()..], attempt) {
                    return None;
                }
                requested = true;
                if tokio::time::timeout_at(deadline, notified).await.is_err() {
                    break;
                }
            }
        }
        None
    }

    pub async fn expand(&self, data: &[u8], id: BlockId, limit: usize) -> Option<Bytes> {
        if !is_compact(data) || identifier(data) != id {
            return None;
        }
        let mut value = BlockValue::decode(&data[HEADER..]).ok()?;
        let keys = value
            .txs
            .iter()
            .map(|tx| Key::try_from(tx.as_slice()))
            .collect::<Result<Vec<_>, _>>()
            .ok()?;
        if keys.is_empty() || keys.iter().collect::<HashSet<_>>().len() != keys.len() {
            return None;
        }
        value.txs = self.gather(&keys, limit).await?;
        let block = value.encode().ok()?;
        (BlockId::from_block_bytes(&block) == id).then_some(block)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::consensus::Address;

    fn sample() -> BlockValue {
        BlockValue {
            height: 1,
            time_nanos: 100,
            proposer: Address([1; 20]),
            previous_app_hash: vec![0; 32],
            txs: vec![vec![3; 35000], vec![8; 50000]],
            previous_commit: None,
            evidence: vec![],
        }
    }
    #[tokio::test]
    async fn reconstructs_only_the_signed_block() {
        let original = sample().encode().unwrap();
        let id = BlockId::from_block_bytes(&original);
        let source = Cache::default();
        let compact = source.compact(&original, id).unwrap();
        assert!(compact.len() < 256);
        assert_eq!(identifier(&compact), id);
        assert_eq!(source.expand(&compact, id, 85000).await.unwrap(), original);
        assert!(source.expand(&compact, id, 84999).await.is_none());
        assert!(
            source
                .expand(&compact, BlockId([1; 32]), 85000)
                .await
                .is_none()
        );
        let mut tampered = compact.to_vec();
        tampered[37] ^= 1;
        assert!(source.expand(&tampered, id, 85000).await.is_none());
    }
    #[tokio::test]
    async fn asks_only_for_missing_bytes() {
        let value = sample();
        let original = value.encode().unwrap();
        let id = BlockId::from_block_bytes(&original);
        let compact = Cache::default().compact(&original, id).unwrap();
        let target = Cache::default();
        target.remember(value.txs[0].clone().into());
        let (_, mut requests) = target.subscribe();
        let missing = Bytes::from(value.txs[1].clone());
        let answer = async {
            let hash = requests.recv().await.unwrap();
            assert_eq!(hash, tx_hash(&missing));
            target.remember(missing);
        };
        let (actual, _) = tokio::join!(target.expand(&compact, id, 85000), answer);
        assert_eq!(actual.unwrap(), original);
    }
    #[test]
    fn a_proposal_retry_preserves_the_announcing_streams_claim() {
        let cache = Cache::default();
        let (first, original) = cache.subscribe();
        let (second, mut current) = cache.subscribe();
        let (third, _other) = cache.subscribe();
        let key = [1; 32];
        assert!(cache.claim(key, &first));
        assert!(!cache.claim(key, &second));
        assert!(cache.request_missing(&[key], 1));
        assert_eq!(current.try_recv().unwrap(), key);
        assert!(!cache.claim(key, &third));
        drop(current);
        assert!(!cache.claim(key, &third));
        drop(original);
        assert!(cache.claim(key, &third));
    }

    #[test]
    fn compact_proposal_recovers_a_disconnected_pull_on_the_first_attempt() {
        let cache = Cache::default();
        let key = [2; 32];
        assert!(!cache.request_missing(&[key], 0));
        let (first, mut original) = cache.subscribe();
        let (second, mut requests) = cache.subscribe();
        assert!(cache.claim(key, &first));
        assert!(cache.request_missing(&[key], 0));
        assert!(original.try_recv().is_err());
        assert!(requests.try_recv().is_err());
        drop(original);
        assert!(cache.request_missing(&[key], 0));
        assert_eq!(requests.try_recv().unwrap(), key);
        // The probe may have preceded the peer acquiring the body.
        assert!(cache.claim(key, &second));
        assert!(!cache.claim(key, &second));
    }

    #[test]
    fn closing_the_initial_probe_does_not_evict_a_live_retry() {
        let cache = Cache::default();
        let (_first, mut original) = cache.subscribe();
        let (second, mut retry) = cache.subscribe();
        let body = Bytes::from(vec![4; MIN_BODY]);
        let key = tx_hash(&body);
        assert!(cache.request_missing(&[key], 0));
        assert_eq!(original.try_recv().unwrap(), key);
        assert!(cache.request_missing(&[key], 0));
        assert!(original.try_recv().is_err());
        assert!(cache.request_missing(&[key], 1));
        assert_eq!(retry.try_recv().unwrap(), key);
        drop(original);
        // Fill the table and trigger a sweep while the retry is in flight.
        for i in 0..MAX_KEYS {
            cache.claim(tx_hash(&i.to_be_bytes()), &second);
        }
        assert!(cache.receive(body));
    }

    #[test]
    fn a_full_request_table_allows_replacement_and_throttles_sweeps() {
        let cache = Cache::default();
        let (first, original) = cache.subscribe();
        let now = Instant::now();
        let mut state = State::default();
        state.requested.extend((0..MAX_KEYS).map(|i| {
            (
                tx_hash(&i.to_be_bytes()),
                Request::new(now, &first, Source::Announcement),
            )
        }));
        let extra = [42; 32];
        assert!(!state.can_claim(&extra, now, true));
        drop(original);
        assert!(state.can_claim(&tx_hash(&0usize.to_be_bytes()), now, true));
        assert!(!state.can_claim(&extra, now + Duration::from_millis(999), true));
        assert!(state.can_claim(&extra, now + Duration::from_secs(1), true));
    }

    #[test]
    fn live_claims_expire_after_five_seconds() {
        let cache = Cache::default();
        let (link, _requests) = cache.subscribe();
        let now = Instant::now();
        let request = Request::new(now, &link, Source::Announcement);
        assert!(request.active(now + Duration::from_millis(4999)));
        assert!(!request.active(now + Duration::from_secs(5)));
    }

    #[test]
    fn a_full_link_does_not_reserve_an_unsent_request() {
        let cache = Cache::default();
        let (link, _requests) = cache.subscribe();
        for _ in 0..MAX_BLOCK_TXS {
            link.try_send([0; 32]).unwrap();
        }
        let key = [3; 32];
        assert!(cache.request_missing(&[key], 0));
        let (other, _other_requests) = cache.subscribe();
        assert!(cache.claim(key, &other));
    }

    #[test]
    fn only_requested_bytes_enter_the_cache_and_only_admitted_bytes_are_served() {
        let cache = Cache::default();
        let (link, _requests) = cache.subscribe();
        let body = Bytes::from(vec![42; 512]);
        let hash = tx_hash(&body);
        assert!(!cache.receive(body.clone()));
        assert!(cache.claim(hash, &link));
        assert!(!cache.claim(hash, &link));
        assert!(!cache.receive(Bytes::from(vec![43; 512])));
        assert!(cache.receive(body.clone()));
        assert!(!cache.receive(body.clone()));
        assert_eq!(cache.get(&hash), Some(body.clone()));
        assert!(cache.serve(&hash).is_none());
        cache.remember(body.clone());
        assert_eq!(cache.serve(&hash), Some(body));
        assert!(!cache.claim(hash, &link));
    }
    #[tokio::test]
    async fn malformed_missing_or_duplicate_ids_never_produce_a_block() {
        let cache = Cache::default();
        let original = sample().encode().unwrap();
        let id = BlockId::from_block_bytes(&original);
        let wire = cache.compact(&original, id).unwrap();
        assert!(Cache::default().expand(&wire, id, 85000).await.is_none());
        assert!(cache.expand(&wire[..HEADER], id, 85000).await.is_none());
        let mut skeleton = BlockValue::decode(&wire[HEADER..]).unwrap();
        for bad in [vec![2; 31], skeleton.txs[0].clone()] {
            skeleton.txs[1] = bad;
            let mut data = wire[..HEADER].to_vec();
            data.extend_from_slice(&skeleton.encode().unwrap());
            assert!(cache.expand(&data, id, 85000).await.is_none());
        }
        let mut swapped = BlockValue::decode(&wire[HEADER..]).unwrap();
        swapped.txs.reverse();
        let mut data = wire[..HEADER].to_vec();
        data.extend_from_slice(&swapped.encode().unwrap());
        assert!(cache.expand(&data, id, 85000).await.is_none());
    }

    #[test]
    fn an_unanswered_proposal_pull_must_not_hide_the_advertised_body() {
        let cache = Cache::default();
        let body = Bytes::from(vec![4; MIN_BODY]);
        let key = tx_hash(&body);
        let (_other, mut unconfirmed) = cache.subscribe();
        let (source, _rx) = cache.subscribe();
        // Reconstruction tries an arbitrary link. This peer has no body to serve.
        assert!(cache.request_missing(&[key], 0));
        assert_eq!(unconfirmed.try_recv().unwrap(), key);
        // A different peer actually has the bytes and announces them once.
        assert!(cache.claim(key, &source));
        assert!(!cache.claim(key, &source));
        assert!(cache.receive(body.clone()));
        assert!(!cache.receive(body.clone()));
        assert_eq!(cache.get(&key), Some(body));
    }
}

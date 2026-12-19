//! Transport hints only. Nothing here substitutes for block or transaction validation.
use crate::backend::MAX_PENDING_BYTES;
use crate::consensus::{BlockId, BlockValue, MAX_BLOCK_TXS};
use crate::store::tx_hash;
use base64::{Engine as _, engine::general_purpose::STANDARD};
use bytes::Bytes;
use std::collections::{HashMap, HashSet, VecDeque};
use std::io;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::{Notify, mpsc};

pub type Key = [u8; 32];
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

#[derive(Default)]
struct State {
    bodies: HashMap<Key, Bytes>,
    shareable: HashSet<Key>,
    last_sweep: Option<Instant>,
    order: VecDeque<Key>,
    bytes: usize,
    requested: HashMap<Key, Instant>,
    links: Vec<mpsc::Sender<Key>>,
}

#[derive(Default, Clone)]
pub struct Cache {
    state: Arc<Mutex<State>>,
    arrived: Arc<Notify>,
}

impl Cache {
    pub fn subscribe(&self) -> (mpsc::Sender<Key>, mpsc::Receiver<Key>) {
        let (tx, rx) = mpsc::channel(MAX_BLOCK_TXS);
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

    // One pull across all peers. A dropped connection cannot reserve a hash forever.
    pub fn claim(&self, hash: Key) -> bool {
        let mut state = self.state.lock().unwrap();
        if state.bodies.contains_key(&hash) {
            return false;
        }
        let now = Instant::now();
        if state
            .requested
            .get(&hash)
            .is_some_and(|t| now.duration_since(*t) < Duration::from_secs(5))
        {
            return false;
        }
        if state.requested.len() >= MAX_KEYS {
            if state
                .last_sweep
                .is_some_and(|t| now.duration_since(t) < Duration::from_secs(1))
            {
                return false;
            }
            state.last_sweep = Some(now);
            state
                .requested
                .retain(|_, t| now.duration_since(*t) < Duration::from_secs(5));
            if state.requested.len() >= MAX_KEYS {
                return false;
            }
        }
        state.requested.insert(hash, now);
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
            if state.bodies.contains_key(key) {
                continue;
            }
            if attempt == 0 && state.requested.contains_key(key) {
                continue;
            }
            if state.requested.len() < MAX_KEYS {
                state.requested.insert(*key, now);
            }
            let _ = links[(i + attempt) % links.len()].try_send(*key);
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

// XMP1 pay v1. Keep the signed envelope and its original length fields verbatim.
const RECORD: usize = 97241;
const TEXT: usize = RECORD.div_ceil(3) * 4;
const MAGIC: &[u8] = b"XMP1\x02";

pub fn pack(tx: &[u8]) -> Option<Vec<u8>> {
    let max = tx.len().checked_sub(TEXT)?;
    let offset = tx[..max + 6].windows(6).position(|s| s == b"WE1QMQ")?;
    let text = &tx[offset..offset + TEXT];
    let record = STANDARD.decode(text).ok()?;
    if record.len() != RECORD
        || !record.starts_with(MAGIC)
        || STANDARD.encode(&record).as_bytes() != text
    {
        return None;
    }
    let mut packed = Vec::with_capacity(tx.len() - TEXT + RECORD + 4);
    packed.extend_from_slice(&u32::try_from(offset).ok()?.to_be_bytes());
    packed.extend_from_slice(&tx[..offset]);
    packed.extend_from_slice(&record);
    packed.extend_from_slice(&tx[offset + TEXT..]);
    Some(packed)
}

pub fn unpack(data: &[u8], limit: usize) -> io::Result<Bytes> {
    let error = || io::Error::new(io::ErrorKind::InvalidData, "invalid packed payment");
    let offset = u32::from_be_bytes(data.get(..4).ok_or_else(error)?.try_into().unwrap()) as usize;
    let body = &data[4..];
    let record = body
        .get(offset..offset.checked_add(RECORD).ok_or_else(error)?)
        .ok_or_else(error)?;
    let size = body.len() - RECORD + TEXT;
    if size > limit || !record.starts_with(MAGIC) {
        return Err(error());
    }
    let mut tx = Vec::with_capacity(size);
    tx.extend_from_slice(&body[..offset]);
    tx.extend_from_slice(STANDARD.encode(record).as_bytes());
    tx.extend_from_slice(&body[offset + RECORD..]);
    Ok(tx.into())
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
    fn only_requested_bytes_enter_the_cache_and_only_admitted_bytes_are_served() {
        let cache = Cache::default();
        let body = Bytes::from(vec![42; 512]);
        let hash = tx_hash(&body);
        assert!(!cache.receive(body.clone()));
        assert!(cache.claim(hash));
        assert!(!cache.claim(hash));
        assert!(!cache.receive(Bytes::from(vec![43; 512])));
        assert!(cache.receive(body.clone()));
        assert!(!cache.receive(body.clone()));
        assert_eq!(cache.get(&hash), Some(body.clone()));
        assert!(cache.serve(&hash).is_none());
        cache.remember(body.clone());
        assert_eq!(cache.serve(&hash), Some(body));
        assert!(!cache.claim(hash));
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
    fn reversible_binary_payment() {
        let mut record = vec![42; 97241];
        record[..5].copy_from_slice(b"XMP1\x02");
        let tx = format!(":{}.end", STANDARD.encode(&record));
        let packed = pack(tx.as_bytes()).unwrap();
        assert!(packed.len() < 100_000);
        assert_eq!(unpack(&packed, tx.len()).unwrap(), tx.as_bytes());
        assert!(unpack(&packed, tx.len() - 1).is_err());
        assert!(unpack(&packed[..8], tx.len()).is_err());
        let mut wrong = packed;
        wrong[5] ^= 1;
        assert!(unpack(&wrong, tx.len()).is_err());
        assert!(pack(b"short").is_none());
        assert!(pack(&[0; 140000]).is_none());
    }
}

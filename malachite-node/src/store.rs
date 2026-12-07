use std::ops::RangeInclusive;
use std::path::Path;

use anyhow::{Context, Result, ensure};
use bytes::Bytes;
use redb::{Database, ReadableTable, TableDefinition};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tokio::sync::watch;

use crate::consensus::{Address, BlockId, DuplicateVoteEvidence, ProposalPart, ValidatorSet};

mod evidence;

const STATE: TableDefinition<&str, &[u8]> = TableDefinition::new("state");
const BLOCKS: TableDefinition<u64, &[u8]> = TableDefinition::new("blocks");
const TXS: TableDefinition<&[u8; 32], (u64, u32)> = TableDefinition::new("transactions");
const PARTS: TableDefinition<(u64, &[u8; 32]), &[u8]> = TableDefinition::new("proposal_parts");
const SYNCED: TableDefinition<(u64, &[u8; 32]), &[u8]> = TableDefinition::new("synced_values");
const LOCAL: TableDefinition<(u64, u32), &[u8; 32]> = TableDefinition::new("local_proposals");

#[derive(Serialize, Deserialize)]
pub struct ChainState {
    pub domain: [u8; 32],
    pub height: u64,
    pub time_nanos: u64,
    pub hash: Option<[u8; 32]>,
    #[serde(with = "serde_bytes")]
    pub app_hash: Vec<u8>,
    pub earliest: Option<(u64, [u8; 32], Vec<u8>)>,
    pub last_validators: Option<ValidatorSet>,
    pub certificate: Bytes,
    pub current_validators: ValidatorSet,
    pub next_validators: ValidatorSet,
}

#[derive(PartialEq, Eq, Serialize, Deserialize)]
pub struct Decision {
    pub height: u64,
    pub time_nanos: u64,
    pub hash: [u8; 32],
    pub previous_hash: Option<[u8; 32]>,
    pub value: Bytes,
    pub certificate: Bytes,
    pub validators: ValidatorSet,
    pub upcoming_validators: ValidatorSet,
    #[serde(with = "serde_bytes")]
    pub response: Vec<u8>,
    #[serde(with = "serde_bytes")]
    pub app_hash: Vec<u8>,
}

pub struct Store(Database, watch::Sender<u64>);

impl Store {
    pub fn open_existing(dir: &Path) -> Result<Self> {
        let database = Database::open(dir.join("chain.redb"))?;
        Ok(Self(database, watch::Sender::new(0)))
    }

    pub fn open(dir: &Path) -> Result<Self> {
        std::fs::create_dir_all(dir)?;
        let db = Database::create(dir.join("chain.redb"))?;
        let write = db.begin_write()?;
        write.open_table(STATE)?;
        write.open_table(BLOCKS)?;
        write.open_table(TXS)?;
        write.open_table(PARTS)?;
        write.open_table(LOCAL)?;
        write.open_table(SYNCED)?;
        write.open_table(evidence::EVIDENCE)?;
        write.commit()?;
        let store = Self(db, watch::Sender::new(0));
        store
            .1
            .send_replace(store.state()?.map_or(0, |state| state.height));
        Ok(store)
    }

    pub fn committed_heights(&self) -> watch::Receiver<u64> {
        self.1.subscribe()
    }

    pub fn published_height(&self) -> u64 {
        *self.1.borrow()
    }

    pub fn bind_identity(
        &self,
        peer: &[u8],
        validator: Option<Address>,
        wal: &Path,
    ) -> Result<bool> {
        let identity = postcard::to_allocvec(&(peer, validator))?;
        let write = self.0.begin_write()?;
        let started = {
            let mut table = write.open_table(STATE)?;
            let started = table.get("started")?.is_some();
            let saved = table.get("identity")?.map(|key| key.value().to_vec());
            if let Some(saved) = saved {
                ensure!(
                    saved == identity,
                    "node identity differs from initialized node"
                );
            } else {
                ensure!(
                    !started && table.get("validator")?.is_none(),
                    "existing chain store requires its original bound identity"
                );
                table.insert("identity", identity.as_slice())?;
            }
            ensure!(
                !started || wal.is_file(),
                "consensus WAL is missing from an initialized node"
            );
            started
        };
        write.commit()?;
        Ok(started)
    }

    pub fn mark_started(&self) -> Result<()> {
        let write = self.0.begin_write()?;
        write.open_table(STATE)?.insert("started", &[1u8][..])?;
        write.commit()?;
        Ok(())
    }

    pub fn state(&self) -> Result<Option<ChainState>> {
        self.read_record("chain")
    }

    pub fn pending(&self) -> Result<Option<Decision>> {
        self.read_record("pending")
    }

    fn read_record<T: serde::de::DeserializeOwned>(&self, key: &str) -> Result<Option<T>> {
        let read = self.0.begin_read()?;
        let table = read.open_table(STATE)?;
        table
            .get(key)?
            .map(|value| Ok(postcard::from_bytes(value.value())?))
            .transpose()
    }

    pub fn init(&self, genesis: &ChainState) -> Result<()> {
        self.insert_record("chain", genesis)
    }

    pub fn stage(&self, decision: &Decision) -> Result<()> {
        self.insert_record("pending", decision)
    }

    fn insert_record<T: Serialize>(&self, key: &str, data: &T) -> Result<()> {
        let write = self.0.begin_write()?;
        {
            let mut table = write.open_table(STATE)?;
            ensure!(
                table.get(key)?.is_none(),
                "{key} already exists in Rust chain store"
            );
            table.insert(key, postcard::to_allocvec(data)?.as_slice())?;
        }
        write.commit()?;
        Ok(())
    }

    pub fn save_state(&self, state: &ChainState) -> Result<()> {
        let write = self.0.begin_write()?;
        write
            .open_table(STATE)?
            .insert("chain", postcard::to_allocvec(state)?.as_slice())?;
        write.commit()?;
        Ok(())
    }

    pub fn complete(
        &self,
        prior: &ChainState,
        decision: &Decision,
        txs: &[Vec<u8>],
        included_evidence: &[DuplicateVoteEvidence],
    ) -> Result<ChainState> {
        ensure!(
            decision.height == prior.height + 1,
            "decision does not extend chain store"
        );
        let state = ChainState {
            domain: prior.domain,
            height: decision.height,
            time_nanos: decision.time_nanos,
            hash: Some(decision.hash),
            app_hash: decision.app_hash.clone(),
            earliest: prior.earliest.clone().or_else(|| {
                Some((
                    decision.time_nanos,
                    decision.hash,
                    decision.app_hash.clone(),
                ))
            }),
            last_validators: Some(decision.validators.clone()),
            certificate: decision.certificate.clone(),
            current_validators: prior.next_validators.clone(),
            next_validators: decision.upcoming_validators.clone(),
        };
        let write = self.0.begin_write()?;
        {
            let mut meta = write.open_table(STATE)?;
            let mut blocks = write.open_table(BLOCKS)?;
            let mut index = write.open_table(TXS)?;
            let mut parts = write.open_table(PARTS)?;
            let mut local = write.open_table(LOCAL)?;
            let mut synced = write.open_table(SYNCED)?;
            let pending = meta
                .remove("pending")?
                .context("pending decision disappeared")?;
            blocks.insert(decision.height, pending.value())?;
            drop(pending);
            meta.insert("chain", postcard::to_allocvec(&state)?.as_slice())?;
            for (position, tx) in txs.iter().enumerate() {
                let key = tx_hash(tx);
                if index.get(&key)?.is_none() {
                    index.insert(&key, (decision.height, position.try_into()?))?;
                }
            }
            parts.retain_in(
                (decision.height, &[0; 32])..=(decision.height, &[255; 32]),
                |_, _| false,
            )?;
            synced.retain_in(
                (decision.height, &[0; 32])..=(decision.height, &[255; 32]),
                |_, _| false,
            )?;
            local.retain_in(
                (decision.height, 0)..=(decision.height, u32::MAX),
                |_, _| false,
            )?;
            evidence::remove_included(&write, included_evidence)?;
        }
        write.commit()?;
        self.1.send_replace(state.height);
        Ok(state)
    }

    pub fn block(&self, height: u64) -> Result<Option<Decision>> {
        let read = self.0.begin_read()?;
        let table = read.open_table(BLOCKS)?;
        table
            .get(height)?
            .map(|value| Ok(postcard::from_bytes(value.value())?))
            .transpose()
    }

    pub fn range(&self, range: RangeInclusive<u64>, limit: usize) -> Result<Vec<Decision>> {
        let read = self.0.begin_read()?;
        let table = read.open_table(BLOCKS)?;
        table
            .range(range)?
            .take(limit)
            .map(|row| {
                let (_, entry) = row?;
                Ok(postcard::from_bytes(entry.value())?)
            })
            .collect()
    }

    pub fn transaction(&self, hash: &[u8; 32]) -> Result<Option<(Decision, usize)>> {
        let read = self.0.begin_read()?;
        let index = read.open_table(TXS)?;
        let blocks = read.open_table(BLOCKS)?;
        let Some(location) = index.get(hash)? else {
            return Ok(None);
        };
        let (height, offset) = location.value();
        let data = blocks.get(height)?.context("missing indexed block")?;
        Ok(Some((postcard::from_bytes(data.value())?, offset as usize)))
    }

    pub fn save_part(
        &self,
        part: &ProposalPart,
        id: BlockId,
        local_round: Option<u32>,
    ) -> Result<()> {
        let write = self.0.begin_write()?;
        {
            let mut table = write.open_table(PARTS)?;
            let mut local = write.open_table(LOCAL)?;
            let key = (part.height.0, &id.0);
            if table.get(key)?.is_none() {
                table.insert(key, postcard::to_allocvec(part)?.as_slice())?;
            }
            if let Some(round) = local_round {
                local.insert((part.height.0, round), &id.0)?;
            }
        }
        write.commit()?;
        Ok(())
    }

    pub fn part(&self, height: u64, id: BlockId) -> Result<Option<ProposalPart>> {
        let read = self.0.begin_read()?;
        let table = read.open_table(PARTS)?;
        table
            .get((height, &id.0))?
            .map(|entry| Ok(postcard::from_bytes(entry.value())?))
            .transpose()
    }

    pub fn save_synced(&self, height: u64, id: BlockId, bytes: &[u8]) -> Result<()> {
        let write = self.0.begin_write()?;
        {
            let mut table = write.open_table(SYNCED)?;
            table.retain(|_, _| false)?;
            table.insert((height, &id.0), bytes)?;
        }
        write.commit()?;
        Ok(())
    }

    pub fn synced(&self, height: u64, id: BlockId) -> Result<Option<Bytes>> {
        let read = self.0.begin_read()?;
        let table = read.open_table(SYNCED)?;
        Ok(table
            .get((height, &id.0))?
            .map(|entry| Bytes::copy_from_slice(entry.value())))
    }

    pub fn height_parts(&self, height: u64) -> Result<Vec<(BlockId, ProposalPart)>> {
        let read = self.0.begin_read()?;
        let table = read.open_table(PARTS)?;
        table
            .range((height, &[0; 32])..=(height, &[255; 32]))?
            .map(|row| {
                let (key, entry) = row?;
                Ok((
                    BlockId(*key.value().1),
                    postcard::from_bytes(entry.value())?,
                ))
            })
            .collect()
    }

    pub fn local_part(&self, height: u64, round: u32) -> Result<Option<(BlockId, ProposalPart)>> {
        let read = self.0.begin_read()?;
        let local = read.open_table(LOCAL)?;
        let Some(id) = local.get((height, round))? else {
            return Ok(None);
        };
        let id = BlockId(*id.value());
        Ok(Some((
            id,
            self.part(height, id)?
                .context("missing locally proposed value")?,
        )))
    }
}

pub fn tx_hash(tx: &[u8]) -> [u8; 32] {
    Sha256::digest(tx).into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::consensus::{PrivateKey, Validator};

    fn validators() -> ValidatorSet {
        let private = PrivateKey::from([5; 32]);
        ValidatorSet::new(vec![Validator::new(private.public_key(), 1)]).unwrap()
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

    fn decision() -> Decision {
        Decision {
            height: 1,
            time_nanos: 20,
            hash: [6; 32],
            previous_hash: None,
            value: Bytes::from_static(b"block"),
            certificate: Bytes::from_static(b"certificate"),
            validators: validators(),
            upcoming_validators: validators(),
            response: vec![5; 10],
            app_hash: vec![8; 32],
        }
    }

    #[test]
    fn pending_record_survives_reopen_without_exposing_a_block() {
        let path = tempfile::tempdir().unwrap();
        let decision = decision();
        let store = Store::open(path.path()).unwrap();
        let before_commit = store.committed_heights();
        store.init(&genesis()).unwrap();
        store.stage(&decision).unwrap();
        assert!(!before_commit.has_changed().unwrap());
        let hash = tx_hash(b"first");
        assert!(store.transaction(&hash).unwrap().is_none());
        assert!(store.block(1).unwrap().is_none());
        drop(store);

        let store = Store::open(path.path()).unwrap();
        let state = store.state().unwrap().unwrap();
        assert_eq!(state.height, 0);
        let pending = store.pending().unwrap().unwrap();
        assert_eq!(pending.hash, decision.hash);
        let mut completed = store.committed_heights();
        store
            .complete(&state, &pending, &[b"first".to_vec()], &[])
            .unwrap();
        assert!(completed.has_changed().unwrap());
        assert_eq!(*completed.borrow_and_update(), 1);
        assert!(store.transaction(&hash).unwrap().is_some());
        drop(store);

        let store = Store::open(path.path()).unwrap();
        let head = store.state().unwrap().unwrap();
        let (block, offset) = store.transaction(&hash).unwrap().unwrap();
        assert_eq!(offset, 0);
        assert!(store.pending().unwrap().is_none());
        assert_eq!(head.height, block.height);
        assert_eq!(head.app_hash, block.app_hash);
        assert_eq!(block.response, decision.response);
    }

    #[test]
    fn refuses_changed_identity_or_missing_wal_after_consensus_start() {
        let path = tempfile::tempdir().unwrap();
        let wal = path.path().join("consensus.wal");
        let store = Store::open(path.path()).unwrap();
        let signer = Some(Address([1; 20]));
        assert!(store.bind_identity(b"peer", signer, &wal).is_ok());
        assert!(store.bind_identity(b"other", signer, &wal).is_err());
        assert!(store.bind_identity(b"peer", None, &wal).is_err());
        assert!(
            store
                .bind_identity(b"peer", Some(Address([2; 20])), &wal)
                .is_err()
        );
        store.mark_started().unwrap();
        drop(store);
        let store = Store::open(path.path()).unwrap();
        assert!(store.bind_identity(b"peer", signer, &wal).is_err());
        std::fs::write(&wal, b"test wal").unwrap();
        assert!(store.bind_identity(b"peer", signer, &wal).is_ok());
    }
}

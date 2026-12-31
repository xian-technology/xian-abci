use std::ops::RangeInclusive;
use std::path::Path;

use anyhow::{Context, Result, ensure};
use bytes::Bytes;
use redb::{
    Database, ReadTransaction, ReadableTable, ReadableTableMetadata, TableDefinition,
    WriteTransaction,
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tokio::sync::watch;

use crate::consensus::{Address, BlockId, DuplicateVoteEvidence, ProposalPart, ValidatorSet};
use integrity::decode_decision;
pub use integrity::{Reader, integrity_metrics};
#[cfg(test)]
pub(crate) use integrity::{decided, sealed};

#[cfg(test)]
mod bench;
mod evidence;
mod inspect;
mod integrity;
mod retention;
mod snapshot;

pub use inspect::inspect_store;
pub use retention::{Retention, maintain_history, prune_history};

const STATE: TableDefinition<&str, &[u8]> = TableDefinition::new("state");
const BLOCKS: TableDefinition<u64, &[u8]> = TableDefinition::new("blocks");
const TXS: TableDefinition<&[u8; 32], (u64, u32)> = TableDefinition::new("transactions");
const PARTS: TableDefinition<(u64, &[u8; 32]), &[u8]> = TableDefinition::new("proposal_parts");
const SYNCED: TableDefinition<(u64, &[u8; 32]), &[u8]> = TableDefinition::new("synced_values");
const LOCAL: TableDefinition<(u64, u32), &[u8; 32]> = TableDefinition::new("local_proposals");
const CHAIN: &str = "chain";
// Old runtimes see no initialized Rust chain in a pruned store, so they cannot
// start against its existing application checkpoint.
const PRUNED_CHAIN: &str = "pruned_chain/1";
const PENDING: &str = "pending";
const LOCAL_DRAFT: &str = "local_proposal_draft";
// The staged block's height, hash and application hash follow this prefix.
const PENDING_BLOCK_PREFIX: &[u8] = b"\0xian-block/1";
// Format 2 rows carry a checksum. A store without this record predates it.
const FORMAT: &str = "format";
const STORE_FORMAT: &[u8] = b"xian-chain-store/2";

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

#[derive(PartialEq, Eq, Serialize, Deserialize)]
struct PendingBlock {
    height: u64,
    hash: [u8; 32],
    app_hash: [u8; 32],
}

impl PendingBlock {
    fn for_decision(decision: &Decision) -> Result<Self> {
        ensure!(decision.height > 0, "cannot stage block height zero");
        Ok(Self {
            height: decision.height,
            hash: decision.hash,
            app_hash: decision.app_hash.as_slice().try_into()?,
        })
    }

    fn encode(&self) -> Result<Vec<u8>> {
        let mut bytes = PENDING_BLOCK_PREFIX.to_vec();
        bytes.extend(postcard::to_allocvec(self)?);
        Ok(bytes)
    }

    fn decode(bytes: &[u8]) -> Result<Self> {
        let payload = bytes
            .strip_prefix(PENDING_BLOCK_PREFIX)
            .context("unsupported pending block format")?;
        let pending: Self = postcard::from_bytes(payload)?;
        ensure!(pending.height > 0, "invalid pending block height");
        Ok(pending)
    }
}

/// A committed transaction whose index entry agrees with the certified block.
pub struct IndexedTransaction {
    pub decision: Decision,
    pub index: usize,
    pub bytes: Vec<u8>,
}

/// Index in storage key order. Preserve the earliest position for duplicate
/// bytes and reuse these keys to recognize delayed relay frames after commit.
#[derive(Default)]
pub struct TransactionIndex(Vec<([u8; 32], u32)>);

impl TransactionIndex {
    pub fn new(txs: &[Vec<u8>]) -> Self {
        // Block decoding limits the count to MAX_BLOCK_TXS.
        let mut keys: Vec<_> = (0u32..).zip(txs).map(|(i, tx)| (tx_hash(tx), i)).collect();
        keys.sort_unstable();
        keys.dedup_by_key(|(hash, _)| *hash);
        Self(keys)
    }

    pub fn contains(&self, hash: &[u8; 32]) -> bool {
        self.0.binary_search_by_key(hash, |(key, _)| *key).is_ok()
    }

    fn write(&self, write: &WriteTransaction, height: u64) -> Result<()> {
        let mut index = write.open_table(TXS)?;
        for (key, position) in &self.0 {
            if index.get(key)?.is_none() {
                index.insert(key, (height, *position))?;
            }
        }
        Ok(())
    }
}

pub struct Store(Database, watch::Sender<u64>);

#[derive(Clone, Copy)]
pub enum StoreIdentity {
    Replica,
    LocalSigner(Address),
    RemoteSigner(Address),
}

impl StoreIdentity {
    fn validator(self) -> Option<Address> {
        match self {
            Self::Replica => None,
            Self::LocalSigner(address) | Self::RemoteSigner(address) => Some(address),
        }
    }

    fn verify_restart(
        self,
        meta: &impl ReadableTable<&'static str, &'static [u8]>,
        wal: &Path,
    ) -> Result<bool> {
        let started = meta.get("started")?.is_some();
        if started {
            // Malachite initializes a zero-length file as a new WAL.
            ensure!(
                wal.metadata()
                    .is_ok_and(|file| file.is_file() && file.len() > 0),
                "consensus WAL is missing or empty on an initialized node"
            );
        } else if matches!(self, Self::LocalSigner(_)) {
            // The source may have signed at the next height. Only a remote
            // signer can carry its authoritative watermark into a fresh store.
            ensure!(
                read_chain(meta)?.is_none_or(|head| head.height == 0),
                "local validator requires its original consensus store and WAL; use remote signer recovery for a fresh snapshot"
            );
        }
        Ok(started)
    }
}

fn opening(path: &Path) -> String {
    format!("opening the chain store {}", path.display())
}

impl Store {
    pub fn open_existing(dir: &Path) -> Result<Self> {
        let path = dir.join("chain.redb");
        let database = Database::open(&path).with_context(|| opening(&path))?;
        require_format(&database.begin_read()?.open_table(STATE)?)?;
        Ok(Self(database, watch::Sender::new(0)))
    }

    pub fn open(dir: &Path) -> Result<Self> {
        let path = dir.join("chain.redb");
        std::fs::create_dir_all(dir).with_context(|| opening(&path))?;
        let db = Database::create(&path).with_context(|| opening(&path))?;
        let write = db.begin_write()?;
        {
            let mut meta = write.open_table(STATE)?;
            if meta.is_empty()? && write.open_table(BLOCKS)?.is_empty()? {
                meta.insert(FORMAT, STORE_FORMAT)?;
            }
            require_format(&meta)?;
        }
        write.open_table(TXS)?;
        write.open_table(PARTS)?;
        write.open_table(LOCAL)?;
        write.open_table(SYNCED)?;
        write.open_table(evidence::EVIDENCE)?;
        write.open_table(retention::EVIDENCE_HISTORY)?;
        write.open_table(retention::EVIDENCE_ROSTERS)?;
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

    pub fn bind_identity(&self, peer: &[u8], identity: StoreIdentity, wal: &Path) -> Result<bool> {
        let binding = postcard::to_allocvec(&(peer, identity.validator()))?;
        let write = self.0.begin_write()?;
        let started = {
            let mut table = write.open_table(STATE)?;
            let started = identity.verify_restart(&table, wal)?;
            let saved = table.get("identity")?.map(|key| key.value().to_vec());
            if let Some(saved) = saved {
                ensure!(
                    saved == binding,
                    "this home was first started with another peer identity or validator role; use a fresh home"
                );
            } else {
                ensure!(
                    !started && table.get("validator")?.is_none(),
                    "existing chain store requires its original bound identity"
                );
                table.insert("identity", binding.as_slice())?;
            }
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
        let read = self.0.begin_read()?;
        read_chain(&read.open_table(STATE)?)
    }

    pub fn state_and_floor(&self) -> Result<(Option<ChainState>, u64)> {
        let read = self.0.begin_read()?;
        Ok((
            read_chain(&read.open_table(STATE)?)?,
            history_floor(&read.open_table(BLOCKS)?)?,
        ))
    }

    pub fn history_floor(&self) -> Result<u64> {
        let read = self.0.begin_read()?;
        history_floor(&read.open_table(BLOCKS)?)
    }

    pub fn pending(&self) -> Result<Option<Decision>> {
        let read = self.0.begin_read()?;
        let meta = read.open_table(STATE)?;
        let Some(record) = meta.get(PENDING)? else {
            return Ok(None);
        };
        let pending = PendingBlock::decode(record.value())?;
        let blocks = read.open_table(BLOCKS)?;
        let bytes = blocks
            .get(pending.height)?
            .context("missing staged block")?;
        let decision = decode_decision(bytes.value(), pending.height)?;
        ensure!(
            PendingBlock::for_decision(&decision)? == pending,
            "staged block does not match pending checkpoint"
        );
        Ok(Some(decision))
    }

    pub fn init(&self, genesis: &ChainState) -> Result<()> {
        let record = postcard::to_allocvec(genesis)?;
        let write = self.0.begin_write()?;
        {
            let mut table = write.open_table(STATE)?;
            ensure!(
                table.get(CHAIN)?.is_none(),
                "the Rust chain store is already initialized"
            );
            table.insert(CHAIN, record.as_slice())?;
        }
        write.commit()?;
        Ok(())
    }

    pub fn stage(&self, decision: &Decision, txs: &[Vec<u8>]) -> Result<TransactionIndex> {
        let pending = PendingBlock::for_decision(decision)?.encode()?;
        let size = integrity::row_size(decision)?;
        let indexed = TransactionIndex::new(txs);
        let write = self.0.begin_write()?;
        {
            let mut meta = write.open_table(STATE)?;
            ensure!(meta.get(PENDING)?.is_none(), "a block is already staged");
            let mut blocks = write.open_table(BLOCKS)?;
            ensure!(
                blocks.get(decision.height)?.is_none(),
                "block height already exists in Rust chain store"
            );
            // Serialize large decisions straight into the transaction's pages.
            // Any encoding failure aborts the same atomic write as the index.
            integrity::seal(
                decision,
                blocks
                    .insert_reserve(decision.height, size.try_into()?)?
                    .as_mut(),
            )?;
            indexed.write(&write, decision.height)?;
            meta.insert(PENDING, pending.as_slice())?;
        }
        write.commit()?;
        Ok(indexed)
    }

    pub fn save_state(&self, state: &ChainState) -> Result<()> {
        let write = self.0.begin_write()?;
        {
            let mut meta = write.open_table(STATE)?;
            let key = chain_key(&meta)?;
            // A background prune can advance the stored floor after the host
            // reads its head. Finalization only updates the certificate.
            let mut committed = read_chain(&meta)?.context("missing committed state")?;
            ensure!(
                state.height == committed.height && state.hash == committed.hash,
                "cannot finalize another checkpoint"
            );
            committed.certificate = state.certificate.clone();
            meta.insert(key, postcard::to_allocvec(&committed)?.as_slice())?;
        }
        write.commit()?;
        Ok(())
    }

    pub fn complete(
        &self,
        prior: &ChainState,
        decision: &Decision,
        included_evidence: &[DuplicateVoteEvidence],
    ) -> Result<ChainState> {
        ensure!(
            decision.height == prior.height + 1,
            "decision does not extend chain store"
        );
        let mut state = ChainState {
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
            {
                let pending = meta
                    .remove(PENDING)?
                    .context("pending decision disappeared")?;
                ensure!(
                    PendingBlock::decode(pending.value())? == PendingBlock::for_decision(decision)?,
                    "publication does not match staged checkpoint"
                );
            }
            let key = chain_key(&meta)?;
            if key == PRUNED_CHAIN {
                state.earliest = read_chain(&meta)?.context("missing pruned state")?.earliest;
            }
            meta.insert(key, postcard::to_allocvec(&state)?.as_slice())?;
            meta.remove(LOCAL_DRAFT)?;
            remove_proposal_inputs(&write, decision.height)?;
            evidence::remove_included(&write, included_evidence)?;
        }
        write.commit()?;
        self.1.send_replace(state.height);
        Ok(state)
    }

    pub fn block(&self, height: u64) -> Result<Option<Decision>> {
        let read = self.0.begin_read()?;
        if height > latest_visible_height(&read)? {
            return Ok(None);
        }
        let table = read.open_table(BLOCKS)?;
        table
            .get(height)?
            .map(|row| decode_decision(row.value(), height))
            .transpose()
    }

    pub fn range(&self, range: RangeInclusive<u64>, limit: usize) -> Result<Vec<Decision>> {
        let read = self.0.begin_read()?;
        let end = (*range.end()).min(latest_visible_height(&read)?);
        if *range.start() > end {
            return Ok(Vec::new());
        }
        let table = read.open_table(BLOCKS)?;
        table
            .range(*range.start()..=end)?
            .take(limit)
            .map(|row| {
                let (height, entry) = row?;
                decode_decision(entry.value(), height.value())
            })
            .collect()
    }

    pub fn transaction(&self, hash: &[u8; 32]) -> Result<Option<IndexedTransaction>> {
        let read = self.0.begin_read()?;
        let index = read.open_table(TXS)?;
        let blocks = read.open_table(BLOCKS)?;
        let Some(location) = index.get(hash)? else {
            return Ok(None);
        };
        let (height, offset) = location.value();
        if height > latest_visible_height(&read)? {
            return Ok(None);
        }
        let data = blocks.get(height)?.context("missing indexed block")?;
        integrity::decode_transaction(data.value(), height, offset as usize, hash).map(Some)
    }

    /// Replaces the draft of an earlier slot, which this node can't sign any more.
    pub fn stage_local_draft(&self, height: u64, round: u32, block: &Bytes) -> Result<()> {
        let draft = postcard::to_allocvec(&(height, round, block))?;
        let write = self.0.begin_write()?;
        write
            .open_table(STATE)?
            .insert(LOCAL_DRAFT, draft.as_slice())?;
        write.commit()?;
        Ok(())
    }

    pub fn local_draft(&self, height: u64, round: u32) -> Result<Option<Bytes>> {
        let read = self.0.begin_read()?;
        let meta = read.open_table(STATE)?;
        let Some(record) = meta.get(LOCAL_DRAFT)? else {
            return Ok(None);
        };
        let (stored_height, stored_round, block): (u64, u32, Bytes) =
            postcard::from_bytes(record.value())?;
        Ok(((height, round) == (stored_height, stored_round)).then_some(block))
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
                write.open_table(STATE)?.remove(LOCAL_DRAFT)?;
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

    /// Overwrite the stored row at `height`, as disk corruption would.
    #[cfg(test)]
    pub(crate) fn put_block_row(&self, height: u64, row: &[u8]) {
        let write = self.0.begin_write().unwrap();
        write
            .open_table(BLOCKS)
            .unwrap()
            .insert(height, row)
            .unwrap();
        write.commit().unwrap();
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

fn chain_key(meta: &impl ReadableTable<&'static str, &'static [u8]>) -> Result<&'static str> {
    if meta.get(PRUNED_CHAIN)?.is_some() {
        ensure!(meta.get(CHAIN)?.is_none(), "ambiguous chain store format");
        Ok(PRUNED_CHAIN)
    } else {
        Ok(CHAIN)
    }
}

fn read_chain(
    meta: &impl ReadableTable<&'static str, &'static [u8]>,
) -> Result<Option<ChainState>> {
    let key = chain_key(meta)?;
    meta.get(key)?
        .map(|value| Ok(postcard::from_bytes(value.value())?))
        .transpose()
}

fn require_format(meta: &impl ReadableTable<&'static str, &'static [u8]>) -> Result<()> {
    let format = meta.get(FORMAT)?.map(|format| format.value().to_vec());
    ensure!(
        format.as_deref() == Some(STORE_FORMAT),
        "chain store format {} is not supported: this node reads only {} (block rows with \
         checksums); start from a fresh home or restore a snapshot taken by this version",
        format.map_or("1".into(), |format| String::from_utf8_lossy(&format)
            .into_owned()),
        String::from_utf8_lossy(STORE_FORMAT),
    );
    Ok(())
}

fn history_floor(blocks: &impl ReadableTable<u64, &'static [u8]>) -> Result<u64> {
    Ok(blocks.first()?.map_or(1, |(height, _)| height.value()))
}

fn latest_visible_height(read: &ReadTransaction) -> Result<u64> {
    // Use the reader's own snapshot. A concurrent commit must not let it see
    // a staged row through a separate, newer read of the published height.
    let meta = read.open_table(STATE)?;
    if let Some(record) = meta.get(PENDING)? {
        return Ok(PendingBlock::decode(record.value())?.height - 1);
    }
    Ok(u64::MAX)
}

fn remove_proposal_inputs(write: &WriteTransaction, height: u64) -> Result<()> {
    let bytes = (height, &[0; 32])..=(height, &[255; 32]);
    write
        .open_table(PARTS)?
        .retain_in(bytes.clone(), |_, _| false)?;
    write.open_table(SYNCED)?.retain_in(bytes, |_, _| false)?;
    write
        .open_table(LOCAL)?
        .retain_in((height, 0)..=(height, u32::MAX), |_, _| false)?;
    Ok(())
}

pub fn tx_hash(tx: &[u8]) -> [u8; 32] {
    Sha256::digest(tx).into()
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::consensus::{PrivateKey, Validator};

    pub(crate) mod faults;

    #[test]
    fn a_store_that_cannot_be_opened_is_named_with_its_path() {
        let file = tempfile::NamedTempFile::new().unwrap();
        let path = file.path().join("chain.redb").display().to_string();
        for result in [Store::open(file.path()), Store::open_existing(file.path())] {
            let text = result
                .err()
                .expect("a file is no data directory")
                .to_string();
            assert!(text.contains(&path), "{text}");
        }
    }

    fn validators() -> ValidatorSet {
        let private = PrivateKey::from([5; 32]);
        ValidatorSet::new(vec![Validator::new(private.public_key(), 1)]).unwrap()
    }

    pub(super) fn genesis() -> ChainState {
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

    fn sample_decision() -> Decision {
        decided(1, 20, None, vec![])
    }

    pub(super) fn decided(
        height: u64,
        time_nanos: u64,
        parent: Option<[u8; 32]>,
        txs: Vec<Vec<u8>>,
    ) -> Decision {
        super::decided(height, time_nanos, parent, txs, validators())
    }

    #[test]
    fn offline_inspection_locks_and_never_mutates_the_store() {
        let (directory, store) = pruned_store();
        assert!(Store::inspect_only(directory.path()).is_err());
        drop(store);
        let path = directory.path().join("chain.redb");
        let before = std::fs::read(&path).unwrap();
        let inspect = Store::inspect_only(directory.path()).unwrap();
        assert_eq!(inspect.history_floor().unwrap(), 3);
        assert!(Store::open_existing(directory.path()).is_err());
        drop(inspect);
        assert_eq!(before, std::fs::read(path).unwrap());
    }

    #[test]
    fn stale_consensus_copy_cannot_reset_pruned_floor_after_restart() {
        let (dir, store) = pruned_store();
        let mut stale = store.state().unwrap().unwrap();
        let floor = stale.earliest.clone();
        stale.earliest = None;
        store.save_state(&stale).unwrap();
        assert_eq!(store.state().unwrap().unwrap().earliest, floor);
        let next = decided(5, 60, stale.hash, vec![]);
        store.stage(&next, &[]).unwrap();
        store.complete(&stale, &next, &[]).unwrap();
        drop(store);
        let restarted = Store::open(dir.path()).unwrap();
        assert_eq!(restarted.state().unwrap().unwrap().earliest, floor);
        restarted.validate_snapshot().unwrap();
    }

    pub(super) fn validator_history(source: &Path, tip: u64) -> (Store, ChainState) {
        let store = Store::open(source).unwrap();
        let mut state = genesis();
        store.init(&state).unwrap();
        let wal = source.join("consensus.wal");
        store
            .bind_identity(
                b"old-peer",
                StoreIdentity::LocalSigner(Address([1; 20])),
                &wal,
            )
            .unwrap();
        assert!(store.require_replica_identity(b"old-peer").is_err());
        store.mark_started().unwrap();
        store.save_synced(5, BlockId([41; 32]), b"scratch").unwrap();
        for height in 1..=tip {
            let raw = vec![height as u8];
            let decision = decided(height, 10 + height * 10, state.hash, vec![raw.clone()]);
            store.stage(&decision, std::slice::from_ref(&raw)).unwrap();
            state = store.complete(&state, &decision, &[]).unwrap();
        }

        (store, state)
    }

    pub(super) fn policy(
        state: &ChainState,
        indexed_height: Option<u64>,
        duration: u64,
    ) -> retention::RetentionPolicy {
        serde_json::from_value(serde_json::json!({
            "schema_version":1,
            "height":state.height.to_string(),
            "last_block_nanos":state.time_nanos.to_string(),
            "block_hash":hex::encode(state.hash.unwrap()),
            "app_hash":hex::encode(&state.app_hash),
            "indexed_height":indexed_height,
            "evidence":{"max_age_duration":duration.to_string(),"max_age_num_blocks":"1"}
        }))
        .unwrap()
    }

    #[test]
    fn pruning_has_bounded_writer_turns_and_preserves_the_requested_tail() {
        let source = tempfile::tempdir().unwrap();
        let (store, state) = validator_history(source.path(), 70);
        let prune = || store.prune_batch(4, policy(&state, None, 1)).unwrap();
        assert_eq!(prune(), 64);
        assert_eq!(store.history_floor().unwrap(), 65);
        assert_eq!(prune(), 2);
        assert_eq!(prune(), 0);
        assert_eq!(store.history_floor().unwrap(), 67);
        assert!(store.transaction(&tx_hash(&[66])).unwrap().is_none());
        assert!(store.transaction(&tx_hash(&[67])).unwrap().is_some());
        assert!(store.transaction(&tx_hash(&[70])).unwrap().is_some());
    }

    #[test]
    fn online_pruning_rejects_stale_checkpoints_and_pending_writes() {
        let source = tempfile::tempdir().unwrap();
        let (store, mut state) = validator_history(source.path(), 4);
        assert!(store.prune_batch(2, policy(&state, Some(5), 1)).is_err());
        let hash = state.hash;
        state.hash = Some([255; 32]);
        assert!(store.prune_batch(2, policy(&state, None, 1)).is_err());
        state.hash = hash;
        let next = decided(5, 60, state.hash, vec![]);
        store.stage(&next, &[]).unwrap();
        assert!(store.prune_batch(2, policy(&state, None, 1)).is_err());
        assert_eq!(store.pending().unwrap().unwrap().height, 5);
        store.complete(&state, &next, &[]).unwrap();
        assert!(store.prune_batch(2, policy(&state, None, 1)).is_err());
        assert_eq!(store.history_floor().unwrap(), 1);
        assert!(store.transaction(&tx_hash(&[1])).unwrap().is_some());
    }

    #[test]
    fn online_pruning_preserves_signer_context_and_restarts_at_new_floor() {
        let source = tempfile::tempdir().unwrap();
        let (store, state) = validator_history(source.path(), 4);
        let policy =
            |indexed_height, max_age_duration| policy(&state, indexed_height, max_age_duration);
        let keep = 2;
        assert_eq!(store.prune_batch(keep, policy(Some(0u64), 1)).unwrap(), 0);
        assert_eq!(store.prune_batch(keep, policy(Some(4), 30)).unwrap(), 0);
        assert_eq!(store.prune_batch(keep, policy(Some(2), 1)).unwrap(), 1);
        assert!(store.block(2).unwrap().is_some());
        assert_eq!(store.prune_batch(keep, policy(None, 1)).unwrap(), 1);
        assert_eq!(store.prune_batch(keep, policy(None, 1)).unwrap(), 0);
        assert!(store.transaction(&tx_hash(&[2])).unwrap().is_none());
        assert!(store.transaction(&tx_hash(&[3])).unwrap().is_some());
        std::fs::write(source.path().join("consensus.wal"), b"wal").unwrap();
        drop(store);
        let restarted = Store::open(source.path()).unwrap();
        assert!(
            restarted
                .bind_identity(
                    b"old-peer",
                    StoreIdentity::LocalSigner(Address([1; 20])),
                    &source.path().join("consensus.wal")
                )
                .unwrap()
        );
        assert_eq!(restarted.state_and_floor().unwrap().1, 3);
        assert_eq!(
            restarted.evidence_context(2).unwrap().unwrap(),
            (30, validators())
        );
    }

    #[test]
    fn pruning_preserves_historical_evidence_and_snapshots_exclude_local_state() {
        let source = tempfile::tempdir().unwrap();
        let (mut store, state) = validator_history(source.path(), 4);
        let wal = source.path().join("consensus.wal");
        assert!(store.prune_before(3, &state, 2, 19).is_err());
        assert!(store.prune_before(3, &state, 1, 20).is_err());
        assert_eq!(store.history_floor().unwrap(), 1);
        assert!(store.transaction(&tx_hash(&[1])).unwrap().is_some());
        assert_eq!(store.prune_before(3, &state, 1, 19).unwrap(), 2);
        assert_eq!(store.prune_before(3, &state, 1, 19).unwrap(), 0);
        assert_eq!(store.history_floor().unwrap(), 3);
        assert!(store.block(2).unwrap().is_none());
        assert!(store.transaction(&tx_hash(&[2])).unwrap().is_none());
        assert!(store.transaction(&tx_hash(&[3])).unwrap().is_some());
        assert_eq!(
            store.evidence_context(2).unwrap().unwrap(),
            (30, validators())
        );
        assert_eq!(
            store.evidence_context(3).unwrap().unwrap(),
            (40, validators())
        );
        assert!(store.evidence_context(5).unwrap().is_none());

        let destination = tempfile::tempdir().unwrap();
        store.copy_snapshot(destination.path()).unwrap();
        let replica = Store::open_existing(destination.path()).unwrap();
        replica.validate_snapshot().unwrap();
        assert_eq!(replica.history_floor().unwrap(), 3);
        assert_eq!(
            replica.evidence_context(2).unwrap().unwrap(),
            (30, validators())
        );
        assert_eq!(replica.state().unwrap().unwrap().height, 4);
        assert_eq!(
            replica
                .transaction(&tx_hash(&[4]))
                .unwrap()
                .unwrap()
                .decision
                .height,
            4
        );
        assert!(replica.synced(5, BlockId([41; 32])).unwrap().is_none());
        replica
            .bind_identity(b"new-peer", StoreIdentity::Replica, &wal)
            .unwrap();
        assert!(replica.require_replica_identity(b"old-peer").is_err());
        replica.require_replica_identity(b"new-peer").unwrap();
        assert!(replica.validate_snapshot().is_err());
    }

    fn pruned_store() -> (tempfile::TempDir, Store) {
        let directory = tempfile::tempdir().unwrap();
        let mut store = Store::open(directory.path()).unwrap();
        let mut state = genesis();
        store.init(&state).unwrap();
        for height in 1..=4 {
            let decision = decided(height, 10 + height * 10, state.hash, vec![]);
            store.stage(&decision, &[]).unwrap();
            state = store.complete(&state, &decision, &[]).unwrap();
        }
        store.prune_before(3, &state, 1, 19).unwrap();
        store.validate_snapshot().unwrap();
        (directory, store)
    }

    #[test]
    fn corrupted_roster_cannot_supply_evidence_context_or_enter_a_snapshot() {
        let (_directory, store) = pruned_store();
        let write = store.0.begin_write().unwrap();
        {
            let mut rosters = write.open_table(retention::EVIDENCE_ROSTERS).unwrap();
            let key = *rosters.first().unwrap().unwrap().0.value();
            let other = ValidatorSet::new(vec![Validator::new(
                PrivateKey::from([9; 32]).public_key(),
                1,
            )])
            .unwrap();
            let bytes = postcard::to_allocvec(&other).unwrap();
            rosters.insert(&key, bytes.as_slice()).unwrap();
        }
        write.commit().unwrap();

        assert!(store.validate_snapshot().is_err());
        assert!(store.evidence_context(1).is_err());
    }

    #[test]
    fn snapshot_rejects_missing_historical_validator_rosters() {
        let (_directory, store) = pruned_store();
        let write = store.0.begin_write().unwrap();
        write
            .open_table(retention::EVIDENCE_HISTORY)
            .unwrap()
            .insert(1, (20, &[0; 32]))
            .unwrap();
        write.commit().unwrap();

        let error = store.validate_snapshot().unwrap_err();
        assert!(
            error
                .to_string()
                .contains("missing historical validator roster")
        );
    }

    fn stored_row(store: &Store, height: u64) -> Vec<u8> {
        let read = store.0.begin_read().unwrap();
        let blocks = read.open_table(BLOCKS).unwrap();
        blocks.get(height).unwrap().unwrap().value().to_vec()
    }

    fn assert_reads_refuse_block_two(store: &Store) {
        assert!(store.block(2).is_err());
        assert!(store.range(1..=3, 3).is_err());
        assert!(store.transaction(&tx_hash(&[2])).is_err());
        assert!(store.block(1).unwrap().is_some());
        assert!(store.block(3).unwrap().is_some());
    }

    #[test]
    fn reads_refuse_a_stored_block_that_no_longer_matches_its_certified_hash() {
        let source = tempfile::tempdir().unwrap();
        let (store, _) = validator_history(source.path(), 3);
        let honest = stored_row(&store, 2);
        let honest_decision =
            || -> Decision { postcard::from_bytes(&honest[integrity::CHECKSUM_BYTES..]).unwrap() };
        let parent = store.block(1).unwrap().unwrap().hash;
        let other_parent = Some([7; 32]);
        let tampered: [fn(&mut Decision); 6] = [
            |row| row.value = decided(2, 30, row.previous_hash, vec![vec![9]]).value,
            |row| row.hash[0] ^= 1,
            |row| row.time_nanos += 1,
            |row| row.previous_hash = Some([7; 32]),
            |row| row.certificate = decided(3, 40, row.previous_hash, vec![]).certificate,
            |row| row.height = 3,
        ];
        for tamper in tampered {
            let mut row = honest_decision();
            tamper(&mut row);
            store.put_block_row(2, &sealed(&row));
            assert_reads_refuse_block_two(&store);
        }
        // A parent commit that names another block cannot certify this one.
        let forged = decided(2, 30, other_parent, vec![vec![2]]);
        let mut row = honest_decision();
        row.value = forged.value;
        row.hash = forged.hash;
        row.certificate = forged.certificate;
        assert_eq!(row.previous_hash, Some(parent));
        store.put_block_row(2, &sealed(&row));
        assert_reads_refuse_block_two(&store);

        store.put_block_row(2, &honest);
        assert_eq!(store.range(1..=3, 3).unwrap().len(), 3);
        assert_eq!(store.transaction(&tx_hash(&[2])).unwrap().unwrap().index, 0);
    }

    #[test]
    fn pruning_and_evidence_count_the_integrity_failures_they_refuse() {
        let source = tempfile::tempdir().unwrap();
        let (store, state) = validator_history(source.path(), 6);
        let mut row = stored_row(&store, 2);
        *row.last_mut().unwrap() ^= 1;
        store.put_block_row(2, &row);
        let (prune, evidence) = (Reader::Prune.failures(), Reader::Evidence.failures());
        assert!(store.prune_batch(1, policy(&state, None, 1)).is_err());
        assert!(store.evidence_context(2).is_err());
        assert_eq!(Reader::Prune.failures() - prune, 1);
        assert_eq!(Reader::Evidence.failures() - evidence, 1);
        assert_eq!(store.history_floor().unwrap(), 1);
    }

    #[test]
    fn no_flipped_byte_in_a_stored_block_is_ever_served() {
        let source = tempfile::tempdir().unwrap();
        let (store, _) = validator_history(source.path(), 3);
        let honest = stored_row(&store, 2);
        for offset in 0..honest.len() {
            let mut row = honest.clone();
            row[offset] ^= 0x5a;
            store.put_block_row(2, &row);
            assert!(store.block(2).is_err(), "byte {offset} was served changed");
        }
        store.put_block_row(2, &honest);
        assert!(store.block(2).unwrap().is_some());
    }

    #[test]
    fn large_staged_block_keeps_wire_bytes_and_first_transaction_positions() {
        let path = tempfile::tempdir().unwrap();
        let store = Store::open(path.path()).unwrap();
        store.init(&genesis()).unwrap();
        let mut decision = sample_decision();
        decision.value = Bytes::from(vec![37; 4_531_724]);
        let txs = [b"z".to_vec(), b"a".to_vec(), b"z".to_vec()];
        let indexed = store.stage(&decision, &txs).unwrap();
        assert!(indexed.contains(&tx_hash(b"a")));
        assert!(!indexed.contains(&tx_hash(b"x")));
        let read = store.0.begin_read().unwrap();
        let blocks = read.open_table(BLOCKS).unwrap();
        assert_eq!(
            blocks.get(decision.height).unwrap().unwrap().value(),
            sealed(&decision)
        );
        let index = read.open_table(TXS).unwrap();
        assert_eq!(index.get(&tx_hash(b"z")).unwrap().unwrap().value(), (1, 0));
        assert_eq!(index.get(&tx_hash(b"a")).unwrap().unwrap().value(), (1, 1));
    }

    #[test]
    fn pending_record_survives_reopen_without_exposing_a_block() {
        let path = tempfile::tempdir().unwrap();
        let txs = [b"first".to_vec()];
        let decision = decided(1, 20, None, txs.to_vec());
        let store = Store::open(path.path()).unwrap();
        let before_commit = store.committed_heights();
        store.init(&genesis()).unwrap();
        let hash = tx_hash(&txs[0]);
        store.stage(&decision, &txs).unwrap();
        {
            let read = store.0.begin_read().unwrap();
            let blocks = read.open_table(BLOCKS).unwrap();
            assert!(blocks.get(decision.height).unwrap().is_some());
            let index = read.open_table(TXS).unwrap();
            assert_eq!(index.get(&hash).unwrap().unwrap().value(), (1, 0));
        }
        assert!(!before_commit.has_changed().unwrap());
        assert!(store.transaction(&hash).unwrap().is_none());
        assert!(store.block(1).unwrap().is_none());
        assert!(store.range(1..=1, 1).unwrap().is_empty());
        drop(store);

        let store = Store::open(path.path()).unwrap();
        let state = store.state().unwrap().unwrap();
        assert_eq!(state.height, 0);
        let pending = store.pending().unwrap().unwrap();
        assert_eq!(pending.hash, decision.hash);
        let mut completed = store.committed_heights();
        let mut wrong = sample_decision();
        wrong.app_hash[0] ^= 1;
        assert!(store.complete(&state, &wrong, &[]).is_err());
        assert!(!completed.has_changed().unwrap());
        assert!(store.transaction(&hash).unwrap().is_none());
        store.complete(&state, &pending, &[]).unwrap();
        assert!(completed.has_changed().unwrap());
        assert_eq!(*completed.borrow_and_update(), 1);
        assert!(store.transaction(&hash).unwrap().is_some());
        drop(store);

        let store = Store::open(path.path()).unwrap();
        let head = store.state().unwrap().unwrap();
        let indexed = store.transaction(&hash).unwrap().unwrap();
        assert_eq!(indexed.index, 0);
        assert_eq!(indexed.bytes, txs[0]);
        let block = indexed.decision;
        assert!(store.pending().unwrap().is_none());
        assert_eq!(head.height, block.height);
        assert_eq!(head.app_hash, block.app_hash);
        assert_eq!(block.response, decision.response);
    }

    #[test]
    fn opens_only_a_fresh_store_or_one_in_the_current_format() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path();
        let set_format = |format: Option<&[u8]>| {
            let database = Database::open(path.join("chain.redb")).unwrap();
            let write = database.begin_write().unwrap();
            {
                let mut meta = write.open_table(STATE).unwrap();
                match format {
                    Some(format) => meta.insert(FORMAT, format).unwrap(),
                    None => meta.remove(FORMAT).unwrap(),
                };
            }
            write.commit().unwrap();
        };
        let store = Store::open(path).unwrap();
        store.init(&genesis()).unwrap();
        drop(store);
        assert!(Store::open(path).is_ok());
        assert!(Store::open_existing(path).is_ok());
        assert!(Store::inspect_only(path).is_ok());

        // A store written before block rows carried checksums has no format.
        for (format, refused) in [
            (None, "format 1 "),
            (
                Some(&b"xian-chain-store/3"[..]),
                "format xian-chain-store/3 ",
            ),
        ] {
            set_format(format);
            let errors = [
                Store::open(path).err(),
                Store::open_existing(path).err(),
                Store::inspect_only(path).err(),
            ];
            for error in errors {
                let error = error
                    .expect("an old or unknown store format must be refused")
                    .to_string();
                assert!(
                    error.contains(refused) && error.contains("fresh home"),
                    "{error}"
                );
            }
        }
    }

    #[test]
    fn refuses_reads_if_pending_format_is_unknown() {
        let path = tempfile::tempdir().unwrap();
        let store = Store::open(path.path()).unwrap();
        let decision = sample_decision();
        let txs = [b"first".to_vec()];
        store.init(&genesis()).unwrap();
        store.stage(&decision, &txs).unwrap();

        let write = store.0.begin_write().unwrap();
        write
            .open_table(STATE)
            .unwrap()
            .insert(PENDING, &b"\0xian-block/unknown"[..])
            .unwrap();
        write.commit().unwrap();

        assert!(store.pending().is_err());
        assert!(store.block(1).is_err());
        assert!(store.range(1..=1, 1).is_err());
        assert!(store.transaction(&tx_hash(&txs[0])).is_err());
    }

    #[test]
    fn refuses_changed_identity_or_missing_wal_after_consensus_start() {
        let path = tempfile::tempdir().unwrap();
        let wal = path.path().join("consensus.wal");
        let store = Store::open(path.path()).unwrap();
        let signer = StoreIdentity::LocalSigner(Address([1; 20]));
        assert!(store.bind_identity(b"peer", signer, &wal).is_ok());
        assert!(store.bind_identity(b"other", signer, &wal).is_err());
        assert!(
            store
                .bind_identity(b"peer", StoreIdentity::Replica, &wal)
                .is_err()
        );
        assert!(
            store
                .bind_identity(b"peer", StoreIdentity::LocalSigner(Address([2; 20])), &wal)
                .is_err()
        );
        store.mark_started().unwrap();
        drop(store);
        let store = Store::open(path.path()).unwrap();
        assert!(store.bind_identity(b"peer", signer, &wal).is_err());
        std::fs::write(&wal, []).unwrap();
        assert!(store.bind_identity(b"peer", signer, &wal).is_err());
        std::fs::write(&wal, b"test wal").unwrap();
        assert!(store.bind_identity(b"peer", signer, &wal).is_ok());
    }

    #[test]
    fn refuses_local_signer_on_committed_snapshot_without_a_started_wal() {
        let path = tempfile::tempdir().unwrap();
        let wal = path.path().join("consensus.wal");
        let store = Store::open(path.path()).unwrap();
        let parent = genesis();
        store.init(&parent).unwrap();
        let decided = sample_decision();
        store.stage(&decided, &[]).unwrap();
        store.complete(&parent, &decided, &[]).unwrap();

        let error = store
            .bind_identity(b"peer", StoreIdentity::LocalSigner(Address([1; 20])), &wal)
            .unwrap_err();
        assert!(
            error
                .to_string()
                .contains("local validator requires its original consensus store and WAL")
        );
        assert!(
            !store
                .bind_identity(b"peer", StoreIdentity::RemoteSigner(Address([2; 20])), &wal)
                .unwrap()
        );
    }
}

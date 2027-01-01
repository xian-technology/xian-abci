//! An offline LMDB copy. Finalize consumes the only writable
//! overlay. Commit persists its exact bytes and the authoritative marker in
//! one transaction, publishing the staged root only after LMDB succeeds.

use std::{fs::File, os::unix::fs::MetadataExt, path::Path, sync::Arc};

use anyhow::{Context, Result, anyhow, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use xian_vm_core::{
    lmdb_env::{LmdbEnv, LmdbError, OpenOptions, Txn},
    validator::{BlockState, HashedKeys, StagedRoot, StateView, Stored, storage_state_root},
};

use crate::wire::{Checkpoint, CommitBlock};
mod marker;
pub use marker::Marker;
#[cfg(test)]
mod tests;

pub(crate) const LATEST_KEY: &str = "__latest_block";
const LATEST: &[u8] = LATEST_KEY.as_bytes();
pub(crate) const OPTIONS: OpenOptions = OpenOptions {
    map_size: 4 * 1024 * 1024 * 1024,
    max_dbs: 1,
    readahead: true,
    writemap: false,
    sync: true,
    metasync: true,
    readonly: false,
    lock: true,
};

// xian.state_root.HASHED_NODE_KEYS and HASHED_NODE_PREFIXES.
pub(crate) fn hashed_keys() -> HashedKeys {
    HashedKeys::new(
        [
            "__execution_policy",
            "__fee_policy",
            "__chi_minimums",
            "__evidence_policy",
            "__matrict_pool_id",
        ]
        .map(String::from)
        .into(),
        vec!["__n.".into(), "__runtime_features.".into()],
    )
}

pub(crate) fn state_tree(
    env: &LmdbEnv,
    keys: &HashedKeys,
) -> Result<xian_vm_core::state_root::StateRootTree> {
    storage_state_root(env, keys).map_err(|error| anyhow!("reading state root: {error:?}"))
}

struct Pending {
    writes: BlockState,
    marker: Marker,
}

pub struct Store {
    env: Arc<LmdbEnv>,
    _lock: File,
    keys: HashedKeys,
    root: StagedRoot,
    committed: Marker,
    pending: Option<Pending>,
}

fn lock_copy(lmdb: &Path) -> Result<File> {
    let data = lmdb.join("data.mdb");
    let metadata = data.symlink_metadata()?;
    ensure!(
        metadata.is_file() && metadata.nlink() == 1,
        "expected a private LMDB copy"
    );
    let lock = File::open(data)?;
    lock.try_lock().context("LMDB already in use for replay")?;
    Ok(lock)
}

// A missing marker means "awaiting InitChain" only on a truly empty store.
fn read_marker(env: &LmdbEnv) -> Result<Marker> {
    let bytes = env.read(|txn| match txn.get(LATEST)? {
        Some(bytes) => Ok(Some(bytes.to_vec())),
        None if txn.entries()? == 0 => Ok(None),
        None => Err(LmdbError::Other("missing InitChain marker".into())),
    })?;
    Ok(bytes
        .as_deref()
        .map(Marker::decode)
        .transpose()?
        .unwrap_or_default())
}

impl Store {
    pub fn create(lmdb: &Path) -> Result<()> {
        std::fs::create_dir_all(lmdb)?;
        LmdbEnv::open(lmdb, OPTIONS)?;
        Ok(())
    }

    pub fn initialized(&self) -> bool {
        !self.committed.checkpoint.app_hash.is_empty()
    }

    pub fn open(lmdb: &Path) -> Result<Self> {
        let lock = lock_copy(lmdb)?;
        let env = LmdbEnv::open(lmdb, OPTIONS)?;
        let committed = read_marker(&env)?;
        let keys = hashed_keys();
        let mut tree = state_tree(&env, &keys)?;
        ensure!(
            committed.checkpoint.app_hash.is_empty()
                || tree.root_hash() == committed.checkpoint.app_hash.as_slice(),
            "committed state root mismatch"
        );
        Ok(Self {
            env: Arc::new(env),
            _lock: lock,
            keys,
            root: StagedRoot::new(tree),
            committed,
            pending: None,
        })
    }

    pub(crate) fn inclusion_proof(&self, key: &str) -> Option<String> {
        self.root
            .inclusion_proof(key, &self.committed.checkpoint.app_hash)
            .map(|path| STANDARD.encode(path))
    }

    pub fn committed(&self) -> &Marker {
        &self.committed
    }

    pub(crate) fn committed_store(&self) -> &xian_vm_core::lmdb_env::LmdbEnv {
        &self.env
    }

    pub fn view(&self) -> StateView {
        StateView::new(self.env.clone(), Default::default())
    }

    fn prepare(&mut self, view: StateView) -> Result<(BlockState, Vec<u8>)> {
        let overlay = Arc::clone(view.overlay());
        drop(view);
        let writes = Arc::try_unwrap(overlay)
            .map_err(|_| anyhow!("block overlay still shared"))?
            .into_inner()
            .map_err(|_| anyhow!("block overlay poisoned"))?;
        let root = self
            .root
            .prepare(&writes, &self.keys)
            .map_err(anyhow::Error::msg)?;
        Ok((writes, root.into()))
    }

    // Genesis has no separate CommitBlock. Persist the verified root and
    // all effective rows in a single transaction before acknowledging it.
    pub fn initialize(&mut self, view: StateView, marker: Marker) -> Result<()> {
        ensure!(!self.initialized(), "store already initialized");
        let (writes, root) = self.prepare(view)?;
        ensure!(
            root == marker.checkpoint.app_hash,
            "genesis state root mismatch"
        );
        let mut genesis = Pending { writes, marker };
        genesis.persist(&self.env, None)?;
        self.root.commit();
        self.committed = genesis.marker;
        Ok(())
    }

    pub fn stage(&mut self, view: StateView, block_id: &[u8], nanos: u64) -> Result<Checkpoint> {
        ensure!(self.initialized(), "block received before InitChain");
        ensure!(self.pending.is_none(), "block already staged");
        ensure!(block_id.len() == 32, "invalid block ID");
        ensure!(nanos > self.committed.nanos, "block time must advance");
        let height = self
            .committed
            .checkpoint
            .height
            .checked_add(1)
            .context("height overflow")?;
        let (writes, app_hash) = self.prepare(view)?;
        let checkpoint = Checkpoint { height, app_hash };
        self.pending = Some(Pending {
            writes,
            marker: Marker {
                checkpoint: checkpoint.clone(),
                block_id: block_id.into(),
                nanos,
            },
        });
        Ok(checkpoint)
    }

    pub fn commit(&mut self, request: &CommitBlock) -> Result<Checkpoint> {
        let expected = self
            .pending
            .as_ref()
            .map_or(&self.committed, |pending| &pending.marker);
        ensure!(
            expected.checkpoint.height != 0
                && request.checkpoint.as_ref() == Some(&expected.checkpoint)
                && request.block_id == expected.block_id,
            "commit does not match finalized or committed block"
        );
        if let Some(mut pending) = self.pending.take() {
            if let Err(error) = pending.persist(&self.env, Some(&self.committed)) {
                self.pending = Some(pending);
                return Err(error);
            }
            self.root.commit();
            self.committed = pending.marker;
        }
        Ok(self.committed.checkpoint.clone())
    }
}

impl Pending {
    fn persist(&mut self, env: &LmdbEnv, previous: Option<&Marker>) -> Result<()> {
        let parent = previous.map(Marker::encode).transpose()?;
        let marker = self.marker.encode()?;
        self.writes
            .commit(|writes| {
                write_growing(env, |txn| {
                    check_parent(txn, parent.as_deref())?;
                    write_overlay(txn, writes)?;
                    txn.put(LATEST, &marker)
                })
            })
            .map_err(anyhow::Error::msg)??;
        Ok(())
    }
}

// Check inside the same write transaction. Other applications can open
// LMDB without taking the replica's advisory lock.
fn check_parent(txn: &Txn<'_>, expected: Option<&[u8]>) -> Result<(), LmdbError> {
    let unchanged = match expected {
        Some(bytes) => txn.get(LATEST)? == Some(bytes),
        None => txn.entries()? == 0,
    };
    if !unchanged {
        return Err(LmdbError::Other("committed parent changed".into()));
    }
    Ok(())
}

fn write_overlay<'a>(
    txn: &mut Txn<'_>,
    writes: impl IntoIterator<Item = (&'a String, &'a Stored)>,
) -> Result<(), LmdbError> {
    for (key, value) in writes {
        match value {
            Some(bytes) => txn.put(key.as_bytes(), bytes)?,
            None => txn.delete(key.as_bytes())?,
        }
    }
    Ok(())
}

fn write_growing(
    env: &LmdbEnv,
    write: impl Fn(&mut Txn<'_>) -> Result<(), LmdbError>,
) -> Result<()> {
    while let Err(error) = env.write(&write) {
        if error != LmdbError::MapFull {
            return Err(error.into());
        }
        let size = env
            .map_size()?
            .checked_mul(2)
            .context("LMDB size overflow")?;
        env.set_map_size(size)?;
    }
    Ok(())
}

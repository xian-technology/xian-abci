use std::fs::File;
use std::io;
use std::path::Path;

use anyhow::{Context, Result, ensure};
use redb::{Database, StorageBackend, backends::FileBackend};
use serde_json::{Value, json};
use tokio::sync::watch;

use super::{STATE, Store, snapshot};
use crate::config::{Genesis, Settings};

// redb 2 opens ordinary stores read/write even for a single read. Hold its
// exclusive file lock on an O_RDONLY descriptor, suppress clean-open/close
// bookkeeping and refuse any database that requires repair.
#[derive(Debug)]
struct InspectionFile(FileBackend);

impl StorageBackend for InspectionFile {
    fn len(&self) -> io::Result<u64> {
        self.0.len()
    }
    fn read(&self, offset: u64, len: usize) -> io::Result<Vec<u8>> {
        self.0.read(offset, len)
    }
    fn set_len(&self, _: u64) -> io::Result<()> {
        Err(io::ErrorKind::PermissionDenied.into())
    }
    fn sync_data(&self, _: bool) -> io::Result<()> {
        Ok(())
    }
    fn write(&self, _: u64, _: &[u8]) -> io::Result<()> {
        Ok(())
    }
}

impl Store {
    pub(super) fn inspect_only(dir: &Path) -> Result<Self> {
        let file = FileBackend::new(File::open(dir.join("chain.redb"))?)?;
        ensure!(file.len()? > 0, "empty consensus store");
        let db = Database::builder()
            .set_repair_callback(|session| session.abort())
            .create_with_backend(InspectionFile(file))?;
        super::require_format(&db.begin_read()?.open_table(STATE)?)?;
        Ok(Self(db, watch::channel(0).0))
    }
}

pub fn inspect_store(settings: &Settings) -> Result<Value> {
    let genesis = Genesis::read(&settings.genesis_path)?;
    let store = Store::inspect_only(&settings.data_dir)
        .context("inspection requires a stopped, clean store")?;
    let size = settings.data_dir.join("chain.redb").metadata()?.len();
    report(&store, &genesis, settings.retention, size)
}

fn report(
    store: &Store,
    genesis: &Genesis,
    retention: super::Retention,
    size: u64,
) -> Result<Value> {
    let read = store.0.begin_read()?;
    let meta = read.open_table(STATE)?;
    let state = super::read_chain(&meta)?.context("missing initialized chain")?;
    ensure!(
        state.domain == genesis.domain,
        "configured genesis differs from store"
    );
    let pending = store.pending()?.is_some();
    let floor = if state.height > 0 {
        snapshot::validate_retained(&read, &state, pending)?
    } else {
        1
    };
    snapshot::validate_history(&read, super::chain_key(&meta)?, floor)?;
    Ok(json!({
        "chain_id": genesis.chain_id, "height": state.height,
        "app_hash": hex::encode(&state.app_hash), "block_hash": state.hash.map(hex::encode),
        "last_block_nanos": state.time_nanos, "earliest_height":floor,
        "compact_evidence_heights": floor - 1,
        "pending":pending, "store_bytes": size,
        "retention":retention
    }))
}

//! Offline inspection of an immutable Malachite application checkpoint.
use std::{path::Path, sync::Arc};

use anyhow::{Context, Result, bail, ensure};
use serde::Serialize;
use xian_vm_core::{
    VmValue,
    lmdb_env::{LmdbEnv, OpenOptions},
    validator::StateView,
};

use crate::{
    protocol, store,
    system::{evidence, field, get, number},
};

#[derive(Debug, Serialize)]
pub struct Inspection {
    pub height: i64,
    pub app_hash: String,
    pub block_id: String,
    pub time_nanos: i128,
    /// The protocol the snapshot height ran under.
    pub protocol: u32,
}

/// Like Python bytes.fromhex, accept ASCII whitespace *between* byte pairs.
fn from_hex(value: &VmValue) -> Result<Vec<u8>> {
    let VmValue::String(text) = value else {
        bail!("expected a block marker digest")
    };
    let mut bytes = Vec::new();
    for part in text.split([' ', '\t', '\n', '\x0b', '\x0c', '\r']) {
        bytes.extend(hex::decode(part)?);
    }
    Ok(bytes)
}

const REQUIRED: &str = "snapshot requires a committed Malachite block";

fn validate_checkpoint(view: &StateView, marker: &VmValue) -> Result<(i64, i128)> {
    ensure!(marker != &VmValue::None, REQUIRED);
    let height = number(field(marker, "height")?, 1).context(REQUIRED)?;
    let time_nanos = evidence::timestamp(field(marker, "nanos")?)?;
    evidence::validate_snapshot(view, height, time_nanos)?;
    Ok((height, time_nanos))
}

fn committed_block_id(marker: &VmValue) -> Result<Vec<u8>> {
    let block_id = from_hex(field(marker, "consensus_block_id").context(REQUIRED)?)?;
    ensure!(!block_id.is_empty(), REQUIRED);
    ensure!(block_id.len() == 32, "invalid committed Malachite block ID");
    Ok(block_id)
}

/// Inspect an offline copy only. No LMDB lock file, write transaction,
/// JSON mirror, or live-replica advisory lock is needed.
pub fn inspect(lmdb: &Path) -> Result<Inspection> {
    ensure!(
        lmdb.join("data.mdb").is_file(),
        "snapshot is missing its Xian LMDB"
    );
    let env = Arc::new(LmdbEnv::open(
        lmdb,
        OpenOptions {
            readonly: true,
            lock: false,
            ..store::OPTIONS
        },
    )?);
    let view = StateView::new(env.clone(), Default::default());
    let schedule = protocol::committed(&view)?;
    schedule.check_genesis(true)?;
    // Python's inspector accepts extra fields and different key orders.
    // Marker::decode additionally enforces byte identity for live commits.
    let marker = get(&view, store::LATEST_KEY)?;
    let (height, time_nanos) = validate_checkpoint(&view, &marker)?;
    let app_hash = from_hex(field(&marker, "hash")?)?;
    let block_id = committed_block_id(&marker)?;
    let mut root = store::state_tree(&env, &store::hashed_keys())?;
    ensure!(
        root.root_hash() == app_hash.as_slice(),
        "snapshot application root mismatch"
    );
    // A verified snapshot must still be runnable at its next height, as at startup.
    protocol::runnable(&schedule, height.try_into()?)?;
    Ok(Inspection {
        height,
        app_hash: hex::encode(root.root_hash()),
        block_id: hex::encode(block_id),
        time_nanos,
        protocol: schedule.protocol_at(height.try_into()?),
    })
}

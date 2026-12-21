use std::fs::{self, File};
use std::path::Path;

use anyhow::{Context, Result, ensure};
use redb::{
    Key, ReadTransaction, ReadableTable, ReadableTableMetadata, TableDefinition, Value,
    WriteTransaction,
};

use super::evidence::EVIDENCE;
use super::retention::{EVIDENCE_HISTORY, EVIDENCE_ROSTERS, decode_roster, read_block};
use super::{BLOCKS, CHAIN, LOCAL, PARTS, PENDING, PRUNED_CHAIN, STATE, SYNCED, Store, TXS};

impl Store {
    pub fn copy_snapshot(&self, destination: &Path) -> Result<()> {
        let read = self.0.begin_read()?;
        let meta = read.open_table(STATE)?;
        ensure!(
            meta.get(PENDING)?.is_none(),
            "finish the pending decision before taking a snapshot"
        );
        let key = super::chain_key(&meta)?;
        let state = meta
            .get(key)?
            .context("snapshot source is not initialized")?;
        fs::create_dir_all(destination)?;
        File::create_new(destination.join("chain.redb"))?;
        let snapshot = Self::open(destination)?;
        let write = snapshot.0.begin_write()?;
        write.open_table(STATE)?.insert(key, state.value())?;
        copy_table(&read, &write, BLOCKS)?;
        copy_table(&read, &write, TXS)?;
        if key == PRUNED_CHAIN {
            copy_table(&read, &write, EVIDENCE_HISTORY)?;
            copy_table(&read, &write, EVIDENCE_ROSTERS)?;
        }
        write.commit()?;
        snapshot.validate_snapshot()
    }

    pub fn validate_snapshot(&self) -> Result<()> {
        let read = self.0.begin_read()?;
        let meta = read.open_table(STATE)?;
        let state = super::read_chain(&meta)?.context("snapshot is missing its chain state")?;
        // Its store format and chain state, nothing local.
        ensure!(
            meta.len()? == 2,
            "snapshot contains local identity or journal records"
        );
        ensure!(
            read.open_table(PARTS)?.is_empty()?
                && read.open_table(LOCAL)?.is_empty()?
                && read.open_table(SYNCED)?.is_empty()?
                && read.open_table(EVIDENCE)?.is_empty()?,
            "snapshot contains local proposal, sync, or pending evidence records"
        );

        let floor = validate_retained(&read, &state, false)?;
        validate_history(&read, super::chain_key(&meta)?, floor)
    }
}

/// Validate the same checkpoint for a certified snapshot and for an operator's
/// stopped store. The latter can have one extra staged, unpublished row.
pub(super) fn validate_retained(
    read: &ReadTransaction,
    state: &super::ChainState,
    pending: bool,
) -> Result<u64> {
    let blocks = read.open_table(BLOCKS)?;
    let floor = super::history_floor(&blocks)?;
    let staged = pending && super::latest_visible_height(read)? != u64::MAX;
    let last = state
        .height
        .checked_add(u64::from(staged))
        .context("invalid staged height")?;
    ensure!(
        floor <= state.height
            && blocks.len()? == last - floor + 1
            && blocks.last()?.is_some_and(|(key, _)| key.value() == last),
        "store does not contain contiguous retained blocks through its head"
    );
    let earliest = read_block(&blocks, floor)?;
    let latest = read_block(&blocks, state.height)?;
    ensure!(
        state.earliest == Some((earliest.time_nanos, earliest.hash, earliest.app_hash))
            && state.hash == Some(latest.hash)
            && state.app_hash == latest.app_hash
            && state.time_nanos == latest.time_nanos,
        "retained blocks disagree with checkpoint"
    );
    Ok(floor)
}

pub(super) fn validate_history(read: &ReadTransaction, key: &str, floor: u64) -> Result<()> {
    let evidence = read.open_table(EVIDENCE_HISTORY)?;
    let rosters = read.open_table(EVIDENCE_ROSTERS)?;
    if key == CHAIN {
        ensure!(
            floor == 1 && evidence.is_empty()? && rosters.is_empty()?,
            "unpruned snapshot has incomplete retained history"
        );
    } else {
        ensure!(
            floor > 1
                && evidence.len()? == floor - 1
                && evidence.first()?.is_some_and(|(key, _)| key.value() == 1)
                && evidence
                    .last()?
                    .is_some_and(|(key, _)| key.value() == floor - 1)
                && !rosters.is_empty()?,
            "pruned snapshot is missing compact evidence history"
        );
        validate_rosters(&rosters)?;
        for entry in evidence.iter()? {
            let (height, context) = entry?;
            let (_, roster) = context.value();
            ensure!(
                rosters.get(roster)?.is_some(),
                "pruned snapshot is missing historical validator roster at height {}",
                height.value()
            );
        }
    }
    Ok(())
}

// Check the bytes once per distinct set, even across long stable epochs.
fn validate_rosters(rosters: &impl ReadableTable<&'static [u8; 32], &'static [u8]>) -> Result<()> {
    for entry in rosters.iter()? {
        let (digest, bytes) = entry?;
        decode_roster(digest.value(), bytes.value())?;
    }
    Ok(())
}

fn copy_table<K, V>(
    read: &ReadTransaction,
    write: &WriteTransaction,
    definition: TableDefinition<K, V>,
) -> Result<()>
where
    K: Key + 'static,
    V: Value + 'static,
{
    let original = read.open_table(definition)?;
    let mut snapshot = write.open_table(definition)?;
    for row in original.iter()? {
        let (key, value) = row?;
        snapshot.insert(key.value(), value.value())?;
    }
    Ok(())
}

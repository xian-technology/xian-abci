use std::fmt::Display;
use std::str::FromStr;

use anyhow::{Context, Result, ensure};
use redb::{ReadTransaction, ReadableTable, TableDefinition, WriteTransaction};
use serde::{Deserialize, Deserializer, de::Error};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{BLOCKS, CHAIN, ChainState, Decision, PENDING, PRUNED_CHAIN, STATE, Store, TXS};
use crate::abci::{Application, wire};
use crate::config::{Genesis, Settings};
use crate::consensus::{Address, ValidatorSet};

pub(super) const EVIDENCE_HISTORY: TableDefinition<u64, (u64, &[u8; 32])> =
    TableDefinition::new("pruned_evidence_history");
pub(super) const EVIDENCE_ROSTERS: TableDefinition<&[u8; 32], &[u8]> =
    TableDefinition::new("pruned_evidence_rosters");

#[derive(Deserialize)]
struct RetentionPolicy {
    schema_version: u32,
    #[serde(deserialize_with = "decimal")]
    height: u64,
    app_hash: String,
    #[serde(deserialize_with = "decimal")]
    last_block_nanos: u64,
    evidence: EvidenceLimits,
}

#[derive(Deserialize)]
struct EvidenceLimits {
    #[serde(deserialize_with = "decimal")]
    max_age_num_blocks: u64,
    #[serde(deserialize_with = "decimal")]
    max_age_duration: u64,
}

fn decimal<'de, D, T>(deserializer: D) -> Result<T, D::Error>
where
    D: Deserializer<'de>,
    T: FromStr,
    T::Err: Display,
{
    String::deserialize(deserializer)?
        .parse()
        .map_err(D::Error::custom)
}

pub async fn prune_history(settings: &Settings, retain_from: u64) -> Result<Value> {
    ensure!(
        settings.validator_key.is_none() && settings.remote_signer.is_none(),
        "pruning requires a replica home"
    );
    let genesis = Genesis::read(&settings.genesis_path)?;
    let keys = settings.keys(genesis.validators.suite())?;
    let mut store = Store::open_existing(&settings.data_dir)
        .context("pruning requires a stopped native node")?;
    store.require_replica_identity(&keys.network.public().to_peer_id().to_bytes())?;
    let state = store
        .state()?
        .context("pruning requires an initialized chain")?;
    ensure!(
        state.domain == genesis.domain,
        "chain store has a different genesis"
    );
    let mut application = Application::connect(&settings.abci_addr).await?;
    let info = application.info(wire::RequestInfo::default()).await?;
    let block_hash = state.hash.context("pruning requires a committed block")?;
    ensure!(
        info.committed_block_id == block_hash,
        "application block ID disagrees with chain store"
    );
    let response = application
        .reader()
        .query(wire::RequestQuery {
            path: "/evidence_policy".into(),
            ..Default::default()
        })
        .await?;
    ensure!(
        response.code == 0,
        "application rejected the committed evidence policy query: {}",
        response.log
    );
    let policy: RetentionPolicy = serde_json::from_slice(&response.value)?;
    ensure!(
        policy.schema_version == 1
            && policy.height == state.height
            && policy.last_block_nanos == state.time_nanos
            && policy.app_hash == hex::encode(&state.app_hash),
        "application evidence policy does not match the Rust checkpoint"
    );
    let removed = store.prune_before(
        retain_from,
        &state,
        policy.evidence.max_age_num_blocks,
        policy.evidence.max_age_duration,
    )?;
    let compacted = store
        .0
        .compact()
        .context("history changes are committed; database compaction failed")?;
    Ok(json!({"earliest_height": retain_from, "pruned_blocks": removed, "compacted": compacted}))
}

impl Store {
    pub(super) fn require_replica_identity(&self, peer: &[u8]) -> Result<()> {
        let read = self.0.begin_read()?;
        let meta = read.open_table(STATE)?;
        ensure!(
            meta.get("validator")?.is_none(),
            "store has a legacy validator binding"
        );
        if let Some(record) = meta.get("identity")? {
            let (bound_peer, validator): (Vec<u8>, Option<Address>) =
                postcard::from_bytes(record.value())?;
            ensure!(
                validator.is_none() && peer == bound_peer,
                "store is bound to another node or a validator"
            );
        } else {
            ensure!(
                meta.get("started")?.is_none(),
                "started store is missing its identity"
            );
        }
        Ok(())
    }

    pub fn evidence_context(&self, height: u64) -> Result<Option<(u64, ValidatorSet)>> {
        let read = self.0.begin_read()?;
        let blocks = read.open_table(BLOCKS)?;
        if height <= super::latest_visible_height(&read)?
            && let Some(row) = blocks.get(height)?
        {
            let block: Decision = postcard::from_bytes(row.value())?;
            return Ok(Some((block.time_nanos, block.validators)));
        }
        if height >= super::history_floor(&blocks)? {
            return Ok(None);
        }
        compact_context(&read, height)
    }

    pub(crate) fn prune_before(
        &mut self,
        retain_from: u64,
        expected: &ChainState,
        max_age_blocks: u64,
        max_age_nanos: u64,
    ) -> Result<u64> {
        ensure!(
            max_age_blocks > 0 && max_age_nanos > 0,
            "invalid rooted evidence limits"
        );
        let write = self.0.begin_write()?;
        let removed =
            prune_committed(&write, retain_from, expected, max_age_blocks, max_age_nanos)?;
        write.commit()?;
        Ok(removed)
    }
}

fn compact_context(read: &ReadTransaction, height: u64) -> Result<Option<(u64, ValidatorSet)>> {
    let history = read.open_table(EVIDENCE_HISTORY)?;
    let Some(row) = history.get(height)? else {
        return Ok(None);
    };
    let (time_nanos, roster_hash) = row.value();
    let rosters = read.open_table(EVIDENCE_ROSTERS)?;
    let roster = rosters
        .get(roster_hash)?
        .context("missing compact historical validator set")?;
    Ok(Some((
        time_nanos,
        decode_roster(roster_hash, roster.value())?,
    )))
}

pub(super) fn decode_roster(expected: &[u8; 32], bytes: &[u8]) -> Result<ValidatorSet> {
    ensure!(
        Sha256::digest(bytes).as_slice() == expected,
        "historical validator roster digest mismatch"
    );
    Ok(postcard::from_bytes(bytes)?)
}

fn prune_committed(
    write: &WriteTransaction,
    retain_from: u64,
    expected: &ChainState,
    max_age_blocks: u64,
    max_age_nanos: u64,
) -> Result<u64> {
    let mut meta = write.open_table(STATE)?;
    ensure!(
        meta.get(PENDING)?.is_none(),
        "finish the pending decision before pruning"
    );
    let mut state = super::read_chain(&meta)?.context("missing initialized chain")?;
    ensure!(
        state.domain == expected.domain
            && state.height == expected.height
            && state.hash == expected.hash
            && state.app_hash == expected.app_hash
            && state.time_nanos == expected.time_nanos,
        "chain advanced before pruning"
    );
    let mut blocks = write.open_table(BLOCKS)?;
    let floor = super::history_floor(&blocks)?;
    ensure!(
        (floor..=state.height).contains(&retain_from),
        "retention height is outside committed history"
    );
    if floor == retain_from {
        return Ok(0);
    }
    let retained = read_block(&blocks, retain_from)?;
    let last = read_block(&blocks, retain_from - 1)?;
    // Both expiry floors advance monotonically under the rooted policy.
    // Equality is still live on either dimension.
    ensure!(
        state.height - last.height > max_age_blocks
            && state.time_nanos.saturating_sub(last.time_nanos) > max_age_nanos,
        "requested retention would remove blocks inside the live evidence window"
    );
    preserve_evidence_history(write, &blocks, floor..retain_from)?;
    blocks.retain_in(..retain_from, |_, _| false)?;
    write
        .open_table(TXS)?
        .retain(|_, (height, _)| height >= retain_from)?;
    state.earliest = Some((retained.time_nanos, retained.hash, retained.app_hash));
    meta.remove(CHAIN)?;
    meta.insert(PRUNED_CHAIN, postcard::to_allocvec(&state)?.as_slice())?;
    Ok(retain_from - floor)
}

pub(super) fn read_block(
    blocks: &impl ReadableTable<u64, &'static [u8]>,
    height: u64,
) -> Result<Decision> {
    let bytes = blocks
        .get(height)?
        .with_context(|| format!("missing retained block {height}"))?;
    let block: Decision = postcard::from_bytes(bytes.value())?;
    ensure!(
        block.height == height,
        "retained block has an inconsistent height"
    );
    Ok(block)
}

fn preserve_evidence_history(
    write: &WriteTransaction,
    blocks: &impl ReadableTable<u64, &'static [u8]>,
    heights: std::ops::Range<u64>,
) -> Result<()> {
    let mut evidence = write.open_table(EVIDENCE_HISTORY)?;
    let mut rosters = write.open_table(EVIDENCE_ROSTERS)?;
    let mut prior = None;
    for height in heights {
        let block = read_block(blocks, height)?;
        let (validators, key) = match prior.take() {
            Some((validators, key)) if validators == block.validators => (validators, key),
            _ => {
                let bytes = postcard::to_allocvec(&block.validators)?;
                let key: [u8; 32] = Sha256::digest(&bytes).into();
                if rosters.get(&key)?.is_none() {
                    rosters.insert(&key, bytes.as_slice())?;
                }
                (block.validators, key)
            }
        };
        ensure!(
            evidence.insert(height, (block.time_nanos, &key))?.is_none(),
            "evidence height already preserved"
        );
        prior = Some((validators, key));
    }
    Ok(())
}

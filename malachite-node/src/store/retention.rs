use std::fmt::Display;
use std::str::FromStr;

use anyhow::{Context, Result, ensure};
use redb::{ReadTransaction, ReadableTable, TableDefinition, WriteTransaction};
use serde::{Deserialize, Deserializer, de::Error};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{
    BLOCKS, CHAIN, ChainState, Decision, PENDING, PRUNED_CHAIN, Reader, STATE, Store, TXS,
};
use crate::abci::{Application, ReadApplication, wire};
use crate::config::{Genesis, Settings};
use crate::consensus::{Address, ValidatorSet};

mod automatic;
pub use automatic::maintain_history;

pub(super) const EVIDENCE_HISTORY: TableDefinition<u64, (u64, &[u8; 32])> =
    TableDefinition::new("pruned_evidence_history");
pub(super) const EVIDENCE_ROSTERS: TableDefinition<&[u8; 32], &[u8]> =
    TableDefinition::new("pruned_evidence_rosters");

#[derive(Clone, Copy, Deserialize, serde::Serialize)]
#[serde(tag = "profile", rename_all = "snake_case", deny_unknown_fields)]
pub enum Retention {
    Archive {},
    Validator(Pruning),
    Replica(Pruning),
}

#[derive(Clone, Copy, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub struct Pruning {
    #[serde(
        default,
        deserialize_with = "limit",
        skip_serializing_if = "Option::is_none"
    )]
    keep_blocks: Option<u64>,
    #[serde(
        default,
        deserialize_with = "limit",
        skip_serializing_if = "Option::is_none"
    )]
    max_history_gb: Option<u64>,
    archive_confirmed: bool,
}

// A null budget must never silently turn size-based pruning into count-only pruning.
fn limit<'de, D: Deserializer<'de>>(d: D) -> Result<Option<u64>, D::Error> {
    u64::deserialize(d).map(Some)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Limits {
    pub keep_blocks: u64,
    pub max_history_bytes: Option<u64>,
}

impl Default for Retention {
    fn default() -> Self {
        Self::Archive {}
    }
}

impl Retention {
    pub fn limits(self, has_signer: bool) -> Result<Option<Limits>> {
        let (validator, pruning) = match self {
            Self::Archive {} => return Ok(None),
            Self::Validator(p) => (true, p),
            Self::Replica(p) => (false, p),
        };
        ensure!(
            validator == has_signer,
            "retention profile does not match the signing role"
        );
        ensure!(
            pruning.archive_confirmed,
            "automatic pruning requires a confirmed separate archive"
        );
        ensure!(
            pruning.keep_blocks.is_some() || pruning.max_history_gb.is_some(),
            "specify keep_blocks or max_history_gb"
        );
        let keep_blocks = pruning.keep_blocks.unwrap_or(2);
        ensure!(keep_blocks >= 2, "retain at least two blocks");
        let max_history_bytes = pruning
            .max_history_gb
            .map(|gb| {
                ensure!(gb > 0, "max_history_gb must be positive");
                gb.checked_mul(1_000_000_000)
                    .context("max_history_gb overflows bytes")
            })
            .transpose()?;
        Ok(Some(Limits {
            keep_blocks,
            max_history_bytes,
        }))
    }
}

#[derive(Deserialize)]
pub(super) struct RetentionPolicy {
    schema_version: u32,
    #[serde(deserialize_with = "decimal")]
    height: u64,
    app_hash: String,
    block_hash: String,
    // Only an explicit null means BDS is disabled. A missing status must never
    // grant permission to remove indexed history.
    #[serde(deserialize_with = "Option::deserialize")]
    indexed_height: Option<u64>,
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

impl RetentionPolicy {
    async fn read(reader: &ReadApplication) -> Result<Self> {
        let reply = reader
            .query(wire::RequestQuery {
                path: "/retention_policy".into(),
                ..Default::default()
            })
            .await?;
        ensure!(
            reply.code == 0,
            "retention policy unavailable: {}",
            reply.log
        );
        Ok(serde_json::from_slice(&reply.value)?)
    }

    fn verify(&self, state: &ChainState) -> Result<()> {
        let hash = state.hash.context("pruning requires a committed block")?;
        ensure!(
            self.schema_version == 1
                && self.height == state.height
                && self.last_block_nanos == state.time_nanos
                && self.app_hash == hex::encode(&state.app_hash)
                && self.block_hash == hex::encode(hash),
            "application retention policy does not match the Rust checkpoint"
        );
        ensure!(
            self.indexed_height.is_none_or(|h| h <= state.height),
            "index ahead of committed node"
        );
        self.evidence.validate()
    }

    // Keep the indexer's own checkpoint too. Startup verifies it against RPC.
    fn ceiling(&self) -> u64 {
        self.indexed_height
            .unwrap_or(self.height)
            .min(self.height.saturating_sub(self.evidence.max_age_num_blocks))
    }
}

impl EvidenceLimits {
    fn validate(&self) -> Result<()> {
        ensure!(
            self.max_age_num_blocks > 0 && self.max_age_duration > 0,
            "invalid rooted evidence limits"
        );
        Ok(())
    }

    fn expired(&self, state: &ChainState, last: &Decision) -> bool {
        state.height.saturating_sub(last.height) > self.max_age_num_blocks
            && state.time_nanos.saturating_sub(last.time_nanos) > self.max_age_duration
    }
}

fn stopped_replica(settings: &Settings, dry_run: bool) -> Result<(Store, Genesis)> {
    ensure!(!settings.has_validator(), "pruning requires a replica home");
    let genesis = Genesis::read(&settings.genesis_path)?;
    let keys = settings.keys(genesis.validators.suite())?;
    let store = if dry_run {
        Store::inspect_only(&settings.data_dir)
    } else {
        Store::open_existing(&settings.data_dir)
    }
    .context("pruning requires a stopped native node")?;
    store.require_replica_identity(&keys.network.public().to_peer_id().to_bytes())?;
    Ok((store, genesis))
}

async fn offline_policy(
    settings: &Settings,
    store: &Store,
    genesis: &Genesis,
    retain_from: u64,
) -> Result<(ChainState, RetentionPolicy)> {
    let state = store
        .state()?
        .context("pruning requires an initialized chain")?;
    ensure!(
        state.domain == genesis.domain,
        "chain store has a different genesis"
    );
    let mut application = Application::connect(&settings.abci_addr).await?;
    let info = application.chain_info(&genesis.chain_id).await?;
    let block_hash = state.hash.context("pruning requires a committed block")?;
    ensure!(
        info.committed_block_id == block_hash,
        "application block ID disagrees with chain store"
    );
    let policy = RetentionPolicy::read(&application.reader()).await?;
    policy.verify(&state)?;
    ensure!(
        retain_from <= policy.indexed_height.unwrap_or(state.height),
        "requested retention would remove the BDS verification checkpoint"
    );
    Ok((state, policy))
}

pub async fn prune_history(settings: &Settings, retain_from: u64, dry_run: bool) -> Result<Value> {
    let (mut store, genesis) = stopped_replica(settings, dry_run)?;
    let (state, policy) = offline_policy(settings, &store, &genesis, retain_from).await?;
    let floor = store.history_floor()?;
    if dry_run {
        store.preview_prune(retain_from, &state, &policy.evidence)?;
        return Ok(json!({"earliest_height":floor, "retain_from":retain_from,
            "pruned_blocks":0, "would_prune_blocks":retain_from-floor, "compacted":false,
            "dry_run":true, "indexed_height":policy.indexed_height}));
    }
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
    Ok(
        json!({"earliest_height": retain_from, "pruned_blocks": removed, "compacted": compacted,
        "dry_run":false, "indexed_height":policy.indexed_height}),
    )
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
            let block = Reader::Evidence.observe(super::decode_decision(row.value(), height))?;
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
        let limits = EvidenceLimits {
            max_age_num_blocks: max_age_blocks,
            max_age_duration: max_age_nanos,
        };
        self.apply_prune(retain_from, expected, &limits, None)
    }

    fn preview_prune(
        &self,
        retain_from: u64,
        expected: &ChainState,
        limits: &EvidenceLimits,
    ) -> Result<()> {
        let read = self.0.begin_read()?;
        ensure!(
            read.open_table(STATE)?.get(PENDING)?.is_none(),
            "finish the pending decision before pruning"
        );
        let blocks = read.open_table(BLOCKS)?;
        validate_cutoff(&blocks, retain_from, expected, limits)?;
        Ok(())
    }

    fn apply_prune(
        &self,
        retain_from: u64,
        expected: &ChainState,
        limits: &EvidenceLimits,
        keys: Option<&[[u8; 32]]>,
    ) -> Result<u64> {
        limits.validate()?;
        let write = self.0.begin_write()?;
        let removed = prune_committed(&write, retain_from, expected, limits, keys)?;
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

fn validate_cutoff(
    blocks: &impl ReadableTable<u64, &'static [u8]>,
    retain_from: u64,
    state: &ChainState,
    limits: &EvidenceLimits,
) -> Result<u64> {
    let floor = super::history_floor(blocks)?;
    ensure!(
        (floor..=state.height).contains(&retain_from),
        "retention height is outside committed history"
    );
    if floor < retain_from {
        let last = read_block(blocks, retain_from - 1)?;
        // Both limits must be strictly exceeded, including during policy changes.
        ensure!(
            limits.expired(state, &last),
            "requested retention would remove blocks inside the live evidence window"
        );
    }
    Ok(floor)
}

fn check_current(
    meta: &impl ReadableTable<&'static str, &'static [u8]>,
    expected: &ChainState,
) -> Result<ChainState> {
    ensure!(
        meta.get(PENDING)?.is_none(),
        "finish the pending decision before pruning"
    );
    let state = super::read_chain(meta)?.context("missing initialized chain")?;
    ensure!(
        state.domain == expected.domain
            && state.height == expected.height
            && state.hash == expected.hash
            && state.app_hash == expected.app_hash
            && state.time_nanos == expected.time_nanos,
        "chain advanced before pruning"
    );
    Ok(state)
}

fn remove_transactions(
    write: &WriteTransaction,
    retain_from: u64,
    keys: Option<&[[u8; 32]]>,
) -> Result<()> {
    let mut txs = write.open_table(TXS)?;
    if let Some(keys) = keys {
        for key in keys {
            if txs.get(key)?.is_some_and(|row| row.value().0 < retain_from) {
                txs.remove(key)?;
            }
        }
    } else {
        // A manual, offline prune can remove a large range in one transaction
        // without collecting a history-sized list of hashes in memory.
        txs.retain(|_, (height, _)| height >= retain_from)?;
    }
    Ok(())
}

fn prune_committed(
    write: &WriteTransaction,
    retain_from: u64,
    expected: &ChainState,
    limits: &EvidenceLimits,
    keys: Option<&[[u8; 32]]>,
) -> Result<u64> {
    let mut meta = write.open_table(STATE)?;
    let mut state = check_current(&meta, expected)?;
    let mut blocks = write.open_table(BLOCKS)?;
    let floor = validate_cutoff(&blocks, retain_from, &state, limits)?;
    if floor == retain_from {
        return Ok(0);
    }
    let retained = trim_blocks(write, &mut blocks, floor..retain_from)?;
    remove_transactions(write, retain_from, keys)?;
    update_floor(&mut meta, &mut state, retained)?;
    Ok(retain_from - floor)
}

fn update_floor(
    meta: &mut redb::Table<'_, &'static str, &'static [u8]>,
    state: &mut ChainState,
    retained: Decision,
) -> Result<()> {
    state.earliest = Some((retained.time_nanos, retained.hash, retained.app_hash));
    meta.remove(CHAIN)?;
    meta.insert(PRUNED_CHAIN, postcard::to_allocvec(state)?.as_slice())?;
    Ok(())
}

fn trim_blocks(
    write: &WriteTransaction,
    blocks: &mut redb::Table<'_, u64, &'static [u8]>,
    range: std::ops::Range<u64>,
) -> Result<Decision> {
    let next = read_block(blocks, range.end)?;
    preserve_evidence_history(write, blocks, range.clone())?;
    blocks.retain_in(range, |_, _| false)?;
    Ok(next)
}

pub(super) fn read_block(
    blocks: &impl ReadableTable<u64, &'static [u8]>,
    height: u64,
) -> Result<Decision> {
    let bytes = blocks
        .get(height)?
        .with_context(|| format!("missing retained block {height}"))?;
    super::decode_decision(bytes.value(), height)
}

fn retain_roster(
    rosters: &mut redb::Table<'_, &'static [u8; 32], &'static [u8]>,
    validators: &ValidatorSet,
) -> Result<[u8; 32]> {
    let bytes = postcard::to_allocvec(validators)?;
    let key: [u8; 32] = Sha256::digest(&bytes).into();
    if let Some(existing) = rosters.get(&key)? {
        ensure!(
            existing.value() == bytes,
            "stored evidence roster is inconsistent"
        );
        return Ok(key);
    }
    rosters.insert(&key, bytes.as_slice())?;
    Ok(key)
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
                let key = retain_roster(&mut rosters, &block.validators)?;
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn history_budget_is_decimal_and_requires_a_valid_opt_in() {
        let config = |value| serde_json::from_value::<Retention>(value);
        let mut value = json!({"profile":"validator","max_history_gb":80,"archive_confirmed":true});
        let validator = config(value.clone()).unwrap();
        let limits = validator.limits(true).unwrap().unwrap();
        assert_eq!(limits.keep_blocks, 2);
        assert_eq!(limits.max_history_bytes, Some(80_000_000_000));
        assert!(validator.limits(false).is_err());
        value["keep_blocks"] = json!(50);
        assert_eq!(
            config(value.clone())
                .unwrap()
                .limits(true)
                .unwrap()
                .unwrap()
                .keep_blocks,
            50
        );
        for bad in [
            json!(0),
            json!(null),
            json!(-1),
            json!(1.5),
            json!(18_446_744_074_u64),
        ] {
            value["max_history_gb"] = bad;
            assert!(!config(value.clone()).is_ok_and(|p| p.limits(true).is_ok()));
        }
        for bad in [
            json!({"profile":"archive","max_history_gb":5}),
            json!({"profile":"validator","archive_confirmed":true}),
            json!({"profile":"validator","archive_confirmed":false,"max_history_gb":5}),
            json!({"profile":"validator","archive_confirmed":true,"max_history_gb":5,"keep_blocks":1}),
        ] {
            assert!(!config(bad).is_ok_and(|p| p.limits(true).is_ok()));
        }
    }

    #[test]
    fn pruning_requires_explicit_matching_role_and_archive() {
        let config = |value| serde_json::from_value::<Retention>(value);
        let validator =
            config(json!({"profile":"validator","keep_blocks":100,"archive_confirmed":true}))
                .unwrap();
        assert_eq!(
            validator.limits(true).unwrap(),
            Some(Limits {
                keep_blocks: 100,
                max_history_bytes: None
            })
        );
        assert!(validator.limits(false).is_err());
        let replica =
            config(json!({"profile":"replica","keep_blocks":16,"archive_confirmed":true})).unwrap();
        assert_eq!(
            replica.limits(false).unwrap(),
            Some(Limits {
                keep_blocks: 16,
                max_history_bytes: None
            })
        );
        assert!(replica.limits(true).is_err());
        assert_eq!(Retention::default().limits(true).unwrap(), None);
        for value in [
            json!({"profile":"archive","keep_blocks":20}),
            json!({"profile":"replica","keep_blocks":1,"archive_confirmed":true}),
            json!({"profile":"replica","keep_blocks":9,"archive_confirmed":false}),
            json!({"profile":"replica","keep_blocks":9}),
            json!({"profile":"replica","keep_blocks":9,"archive_confirmed":true,"typo":1}),
        ] {
            assert!(!config(value).is_ok_and(|p| p.limits(false).is_ok()));
        }
    }

    #[test]
    fn missing_index_status_is_not_an_unindexed_node() {
        let mut policy = json!({"height":"4","last_block_nanos":"50","schema_version":1,
            "app_hash":"ab","block_hash":"cd","evidence":{"max_age_duration":"19","max_age_num_blocks":"1"}});
        assert!(serde_json::from_value::<RetentionPolicy>(policy.clone()).is_err());
        policy["indexed_height"] = json!(null);
        assert!(serde_json::from_value::<RetentionPolicy>(policy.clone()).is_ok());
        policy["indexed_height"] = json!(false);
        assert!(serde_json::from_value::<RetentionPolicy>(policy).is_err());
    }
}

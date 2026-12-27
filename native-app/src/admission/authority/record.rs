//! Proposed records and committed records use the same V2 value grammar.
//! In particular an epoch above the JSON safe range is a tagged integer.
use anyhow::{Context, Result, bail, ensure};
use serde_json::Value;
use xian_fastpath_core::compact_account::{OPENING_KEY_BYTES, PAIR_BYTES, account_address};
use xian_vm_core::{VmValue as V, validator::decode_stored_value};

use super::{BAD_FIELDS, BAD_HEX, decode_hex, exact_fields};

pub(super) struct Keys {
    pub ed: [u8; 32],
    pub pq: [u8; 1952],
}

pub(super) struct Record {
    pub epoch: u64,
    pub active: Keys,
    pub recovery: Keys,
}

type Entries = [(V, V)];

fn fields<'a>(value: &'a V, names: &[&str]) -> Result<&'a Entries> {
    let V::Dict(entries) = value else {
        bail!(BAD_FIELDS)
    };
    ensure!(
        entries.len() == names.len()
            && entries
                .iter()
                .all(|(k, _)| matches!(k, V::String(name) if names.contains(&name.as_str()))),
        BAD_FIELDS
    );
    Ok(entries)
}

fn field<'a>(entries: &'a Entries, name: &str) -> Result<&'a V> {
    entries
        .iter()
        .find_map(|(k, v)| matches!(k, V::String(key) if key == name).then_some(v))
        .context(BAD_FIELDS)
}

fn key<const N: usize>(entries: &Entries, name: &str) -> Result<[u8; N]> {
    let V::String(text) = field(entries, name)? else {
        bail!(BAD_HEX)
    };
    decode_hex(text)
}

impl Keys {
    fn parse(value: &V) -> Result<Self> {
        let entries = fields(value, &["ed25519", "ml_dsa_65"])?;
        let ed = key(entries, "ed25519")?;
        let pq = key(entries, "ml_dsa_65")?;
        Self::new(ed, pq)
    }

    fn new(ed: [u8; 32], pq: [u8; 1952]) -> Result<Self> {
        ensure!(
            crate::valid_ed25519(ed),
            "Ed25519 key must be canonical and prime order"
        );
        Ok(Self { ed, pq })
    }

    fn from_bytes(raw: &[u8]) -> Result<Self> {
        let (ed, pq) = raw.split_at(32);
        Self::new(ed.try_into()?, pq.try_into()?)
    }

    fn distinct(&self, other: &Self) -> bool {
        self.ed != other.ed && self.pq != other.pq
    }
}

impl Record {
    pub fn parse(value: &V) -> Result<Self> {
        let entries = fields(value, &["version", "epoch", "active", "recovery"])?;
        ensure!(
            field(entries, "version")? == &V::Int(1.into()),
            "unsupported account record version"
        );
        let active = Keys::parse(field(entries, "active")?)?;
        let recovery = Keys::parse(field(entries, "recovery")?)?;
        let V::Int(epoch) = field(entries, "epoch")? else {
            bail!("expected unsigned 64-bit integer")
        };
        let epoch = epoch
            .try_into()
            .context("expected unsigned 64-bit integer")?;
        Self::new(epoch, active, recovery)
    }

    fn new(epoch: u64, active: Keys, recovery: Keys) -> Result<Self> {
        ensure!(
            active.distinct(&recovery),
            "active and recovery keys must be distinct"
        );
        Ok(Self {
            epoch,
            active,
            recovery,
        })
    }

    /// The first record of an account, from the keys its opening carries.
    pub fn opening(keys: &[u8; OPENING_KEY_BYTES]) -> Result<Self> {
        let (active, recovery) = keys.split_at(PAIR_BYTES);
        Self::new(0, Keys::from_bytes(active)?, Keys::from_bytes(recovery)?)
    }

    pub fn opening_keys(&self) -> [u8; OPENING_KEY_BYTES] {
        let [active, recovery] = [&self.active, &self.recovery];
        [&active.ed[..], &active.pq, &recovery.ed, &recovery.pq]
            .concat()
            .try_into()
            .expect("fixed key lengths")
    }

    pub fn proposed(kwargs: &Value) -> Result<Self> {
        exact_fields(kwargs, &["record"])?;
        let bytes = serde_json::to_vec(&kwargs["record"])?;
        let stored = decode_stored_value(&bytes).map_err(|e| anyhow::anyhow!("{e}"))?;
        Self::parse(&stored)
    }

    pub fn address(&self) -> String {
        account_address(&self.opening_keys())
    }

    pub fn check_replacement(&self, next: &Self) -> Result<()> {
        for old in [&self.active, &self.recovery] {
            ensure!(
                old.distinct(&next.active) && old.distinct(&next.recovery),
                "replacement keys must be fresh"
            );
        }
        Ok(())
    }
}

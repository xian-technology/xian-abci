//! Proposed records and committed records use the same V2 value grammar.
//! In particular an epoch above the JSON safe range is a tagged integer.
use anyhow::{Context, Result, bail, ensure};
use serde_json::Value;
use sha3::{Digest, Sha3_256};
use xian_vm_core::{VmValue as V, validator::decode_stored_value};

use super::decode_hex;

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

fn fields(value: &V, size: usize) -> Result<&Entries> {
    let V::Dict(entries) = value else {
        bail!("expected account dictionary")
    };
    ensure!(
        entries.len() == size,
        "unexpected or missing account fields"
    );
    Ok(entries)
}

fn field<'a>(entries: &'a Entries, name: &str) -> Result<&'a V> {
    entries
        .iter()
        .find_map(|(k, v)| matches!(k, V::String(key) if key == name).then_some(v))
        .context("missing account field")
}

fn key<const N: usize>(entries: &Entries, name: &str) -> Result<[u8; N]> {
    let V::String(text) = field(entries, name)? else {
        bail!("expected key text")
    };
    decode_hex(text)
}

impl Keys {
    fn parse(value: &V) -> Result<Self> {
        let entries = fields(value, 2)?;
        let ed = key(entries, "ed25519")?;
        ensure!(crate::valid_ed25519(ed), "invalid account public key");
        Ok(Self {
            ed,
            pq: key(entries, "ml_dsa_65")?,
        })
    }

    fn distinct(&self, other: &Self) -> bool {
        self.ed != other.ed && self.pq != other.pq
    }
}

impl Record {
    pub fn parse(value: &V) -> Result<Self> {
        let entries = fields(value, 4)?;
        ensure!(
            field(entries, "version")? == &V::Int(1.into()),
            "unsupported account record version"
        );
        let V::Int(epoch) = field(entries, "epoch")? else {
            bail!("expected unsigned account epoch")
        };
        let active = Keys::parse(field(entries, "active")?)?;
        let recovery = Keys::parse(field(entries, "recovery")?)?;
        ensure!(
            active.distinct(&recovery),
            "active and recovery keys must be distinct"
        );
        Ok(Self {
            epoch: epoch.try_into()?,
            active,
            recovery,
        })
    }

    pub fn proposed(kwargs: &Value) -> Result<Self> {
        ensure!(
            kwargs.as_object().is_some_and(|obj| obj.len() == 1),
            "expected a single replacement record"
        );
        let bytes = serde_json::to_vec(&kwargs["record"])?;
        let stored = decode_stored_value(&bytes).map_err(|e| anyhow::anyhow!("{e}"))?;
        Self::parse(&stored)
    }

    pub fn address(&self) -> String {
        let mut hash = Sha3_256::new();
        hash.update(b"XIAN_ACCOUNT_ADDRESS_V1\0");
        for keys in [&self.active, &self.recovery] {
            hash.update(keys.ed);
            hash.update(keys.pq);
        }
        hex::encode(hash.finalize())
    }

    pub fn check_replacement(&self, next: &Self) -> Result<()> {
        ensure!(
            self.epoch.checked_add(1) == Some(next.epoch),
            "invalid next key epoch"
        );
        for old in [&self.active, &self.recovery] {
            ensure!(
                old.distinct(&next.active) && old.distinct(&next.recovery),
                "replacement keys must be fresh"
            );
        }
        Ok(())
    }
}

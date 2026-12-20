use anyhow::{Context, Result, bail, ensure};
use xian_vm_core::{
    VmValue,
    validator::{decode_stored_value, encode_stored_value},
};

use crate::wire::Checkpoint;

/// The LMDB marker is authoritative. The compatibility JSON file is a
/// derived mirror which the Python application rebuilds on startup.
#[derive(Default)]
pub struct Marker {
    pub checkpoint: Checkpoint,
    pub block_id: Vec<u8>,
    pub nanos: u64,
}

impl Marker {
    pub(super) fn decode(bytes: &[u8]) -> Result<Self> {
        let VmValue::Dict(fields) =
            decode_stored_value(bytes).map_err(|error| anyhow::anyhow!("{error}"))?
        else {
            bail!("invalid block marker");
        };
        let field = |key: &str| {
            fields
                .iter()
                .find_map(|(name, value)| {
                    matches!(name, VmValue::String(s) if s == key).then_some(value)
                })
                .with_context(|| format!("missing block marker field {key}"))
        };
        let number = |name| field(name).and_then(integer);
        let hash = |name| field(name).and_then(digest);
        let height = number("height")?;
        let marker = Self {
            checkpoint: Checkpoint {
                height,
                app_hash: hash("hash")?,
            },
            block_id: if height == 0 {
                Vec::new()
            } else {
                hash("consensus_block_id")?
            },
            nanos: number("nanos")?,
        };
        ensure!(marker.encode()? == bytes, "noncanonical block marker");
        Ok(marker)
    }

    pub(super) fn encode(&self) -> Result<Vec<u8>> {
        let text = |s: &str| VmValue::String(s.into());
        let mut fields = vec![
            (
                text("hash"),
                VmValue::String(hex::encode(&self.checkpoint.app_hash)),
            ),
            (text("height"), VmValue::Int(self.checkpoint.height.into())),
            (text("nanos"), VmValue::Int(self.nanos.into())),
        ];
        if self.checkpoint.height > 0 {
            fields.push((
                text("consensus_block_id"),
                VmValue::String(hex::encode(&self.block_id)),
            ));
        }
        encode_stored_value(&VmValue::Dict(fields)).map_err(|error| anyhow::anyhow!("{error}"))
    }
}

fn digest(value: &VmValue) -> Result<Vec<u8>> {
    let VmValue::String(s) = value else {
        bail!("expected a block marker digest")
    };
    ensure!(s.len() == 64, "invalid block marker digest length");
    Ok(hex::decode(s)?)
}

fn integer(value: &VmValue) -> Result<u64> {
    let VmValue::Int(i) = value else {
        bail!("expected a block marker integer")
    };
    Ok(u64::try_from(i)?)
}

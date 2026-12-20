//! Replay Python's stage_genesis_state on an empty store. Borrow each value
//! from the file so dictionaries keep their input order all the way to LMDB.

use std::borrow::Cow;

use anyhow::{Result, anyhow, bail};
use serde::Deserialize;
use serde_json::value::RawValue;
use xian_vm_core::{
    VmValue,
    lmdb_env::storage_key_error,
    validator::{BlockState, StateView, decode_stored_value, encode_stored_value, parse_wire_json},
};

#[derive(Deserialize)]
struct Change<'a> {
    #[serde(borrow)]
    key: Cow<'a, str>,
    value: &'a RawValue,
}

#[derive(Deserialize)]
struct Rows<'a> {
    #[serde(default, borrow)]
    genesis: Vec<Change<'a>>,
    #[serde(default, borrow)]
    nonces: Vec<Change<'a>>,
    #[serde(default, borrow)]
    rewards: Vec<Change<'a>>,
}

pub(super) fn stage(block: &[u8], view: &StateView) -> Result<()> {
    let rows = read(block)?;
    *view
        .overlay()
        .lock()
        .map_err(|_| anyhow!("poisoned overlay"))? = rows;
    Ok(())
}

fn read(block: &[u8]) -> Result<BlockState> {
    let rows: Rows = serde_json::from_slice(block)?;
    let mut state = BlockState::default();
    for change in rows.genesis {
        change.apply(&mut state)?;
    }
    for nonce in rows.nonces {
        // Exports already include the delimiter. Python passes this value
        // straight to the driver, without converting any codec tags.
        let key = format!("__n.{}", nonce.key);
        let value = parse_wire_json(nonce.value.get().as_bytes()).map_err(|e| anyhow!("{e}"))?;
        write(&mut state, &key, value)?;
    }
    for change in rows.rewards {
        change.apply(&mut state)?;
    }
    Ok(state)
}

impl Change<'_> {
    fn apply(self, state: &mut BlockState) -> Result<()> {
        let value = decode_stored_value(self.value.get().as_bytes())
            .map_err(|e| anyhow!("invalid genesis value for {}: {e}", self.key))?;
        write(state, &self.key, value)
    }
}

fn write(state: &mut BlockState, key: &str, value: VmValue) -> Result<()> {
    if let Some(reason) = storage_key_error(key) {
        bail!(reason);
    }
    let bytes = match value {
        VmValue::None => None,
        _ => Some(
            encode_stored_value(&value)
                .map_err(|e| anyhow!("{e}"))?
                .into(),
        ),
    };
    state.write(key, bytes);
    Ok(())
}

#[cfg(test)]
mod tests;

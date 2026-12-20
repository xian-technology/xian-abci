//! Decided blocks and proposals share the same ordered admission checks.
//! This offline host accepts metered classical transactions. Unsupported
//! authority, invalid transactions or unreadable state stop qualification.
//! Balance reservation belongs to execution, not proposal validation.

use std::collections::HashMap;

use anyhow::{Context, Result, bail, ensure};
use serde_json::Value;
use xian_vm_core::VmValue;
use xian_vm_core::validator::{
    BlockMeta, BlockPolicy, POLICY_KEY, PreparedTx, StateView, admit_transaction, allows_classical,
    check_chi, nonce_key, prepared_cached_tx, record_key, validate_nonce,
};

mod policy;
use policy::Limits;
pub(crate) use policy::policy;

pub(crate) struct Admitted {
    pub tx: PreparedTx,
    pub nonce: u64,
    pub document: Value,
}

pub(crate) fn admit(view: &StateView, meta: &BlockMeta, raws: &[Vec<u8>]) -> Result<Vec<Admitted>> {
    let mut batch = Vec::with_capacity(raws.len());
    validate(view, meta, raws, |raw, document, nonce, minimum| {
        let tx = prepared_cached_tx(raw, &document, meta)
            .context("could not prepare admitted transaction")?
            .with_minimum(minimum)
            .map_err(anyhow::Error::msg)?;
        batch.push(Admitted {
            tx,
            nonce,
            document,
        });
        Ok(())
    })?;
    Ok(batch)
}

pub(crate) fn process(view: &StateView, meta: &BlockMeta, raws: &[Vec<u8>]) -> Result<()> {
    validate(view, meta, raws, |_, _, _, _| Ok(()))
}

fn validate(
    view: &StateView,
    meta: &BlockMeta,
    raws: &[Vec<u8>],
    mut accept: impl FnMut(&[u8], Value, u64, u64) -> Result<()>,
) -> Result<()> {
    let VmValue::String(chain_id) = &meta.chain_id else {
        bail!("missing chain ID")
    };
    let limits = Limits::read(view)?;
    let mut order = Order::default();
    for raw in raws {
        let document = admit_transaction(raw, chain_id)?;
        let minimum = limits.minimum(raw.len());
        let nonce = order.include(view, &limits, &document["payload"], minimum)?;
        accept(raw, document, nonce, minimum)?;
    }
    Ok(())
}

#[derive(Default)]
struct Order {
    latest: HashMap<String, u64>,
    chi: u128,
}

impl Order {
    fn include(
        &mut self,
        view: &StateView,
        limits: &Limits,
        payload: &Value,
        minimum: u64,
    ) -> Result<u64> {
        let sender = payload["sender"].as_str().context("missing sender")?;
        let nonce = payload["nonce"].as_u64().context("missing nonce")?;
        let supplied = payload["chi_supplied"].as_u64().context("missing budget")?;
        let previous = match self.latest.get(sender) {
            Some(&n) => Some(n),
            None => committed_nonce(view, sender)?,
        };
        check_chi(supplied, minimum, Some(limits.tx)).map_err(anyhow::Error::msg)?;
        let total = self.chi + u128::from(supplied);
        ensure!(
            total <= u128::from(limits.block),
            "Block chi_supplied {total} would exceed the chain's per-block limit of {} chi",
            limits.block
        );
        validate_nonce(nonce, previous).map_err(anyhow::Error::msg)?;
        self.latest.insert(sender.to_owned(), nonce);
        self.chi = total;
        Ok(nonce)
    }
}

fn committed_nonce(view: &StateView, sender: &str) -> Result<Option<u64>> {
    ensure!(
        !view
            .contains(&record_key(sender))
            .map_err(anyhow::Error::msg)?,
        "hybrid authorization required"
    );
    match read(view, &nonce_key(sender))? {
        None => Ok(None),
        Some(VmValue::Int(n)) => Ok(Some(n.try_into().context("invalid committed nonce")?)),
        _ => bail!("invalid committed nonce"),
    }
}

fn read(view: &StateView, key: &str) -> Result<Option<VmValue>> {
    view.get(key).map_err(anyhow::Error::msg)
}

#[cfg(test)]
mod tests;

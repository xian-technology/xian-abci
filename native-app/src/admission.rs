//! Decided blocks and proposals share the same ordered admission checks.
//! Authorization reads only committed state. A transition is a barrier for
//! that sender for the rest of the block, even if execution cannot pay for it.

use std::{collections::HashMap, sync::LazyLock};

use anyhow::{Context, Result, bail, ensure};
use serde_json::Value;
use xian_fastpath_core::compact_account;
use xian_vm_core::VmValue;
use xian_vm_core::validator::{
    BlockMeta, BlockPolicy, POLICY_KEY, PreparedTx, StateView, account_candidate,
    admit_transaction, check_chi, nonce_key, prepared_cached_tx, prepared_transition, record_key,
    validate_nonce,
};

mod authority;
pub(crate) mod policy;
pub(crate) use policy::policy;
use policy::{Limits, RegistryPolicy};

pub(crate) fn strict(view: &StateView) -> Result<bool> {
    Ok(RegistryPolicy::read(view)?.is_some_and(|p| p.version == 2))
}

pub(crate) struct Admitted {
    pub tx: PreparedTx,
    pub nonce: u64,
    pub document: Value,
}

pub(crate) fn admit(view: &StateView, meta: &BlockMeta, raws: &[Vec<u8>]) -> Result<Vec<Admitted>> {
    let mut batch = Vec::with_capacity(raws.len());
    validate(view, meta, raws, |raw, authorized, nonce, minimum| {
        let document = authorized.document;
        let tx = match authorized.transition_chi {
            Some(chi) => prepared_transition(raw, meta, chi),
            None => prepared_cached_tx(raw, &document, meta),
        }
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
    mut accept: impl FnMut(&[u8], Authorized, u64, u64) -> Result<()>,
) -> Result<()> {
    let VmValue::String(chain_id) = &meta.chain_id else {
        bail!("missing chain ID")
    };
    let limits = Limits::read(view)?;
    let mut order = Order::default();
    for raw in raws {
        let authorized = authorize(view, raw, chain_id, limits.registry.as_ref())?;
        let minimum = limits.minimum(raw.len());
        let nonce = order.include(view, &limits, &authorized, minimum)?;
        accept(raw, authorized, nonce, minimum)?;
    }
    Ok(())
}

struct Authorized {
    document: Value,
    transition_chi: Option<u64>,
}

// The same decoder selector as xian.account_registry.ACCOUNT_WIRE_PREFIX.
// Neither prefix conveys authority. The decoder validates the whole envelope.
static ACCOUNT_PREFIX: LazyLock<String> = LazyLock::new(|| hex::encode(br#"{"metadata":{"auth":"#));

fn authorize(
    view: &StateView,
    raw: &[u8],
    chain_id: &str,
    policy: Option<&RegistryPolicy>,
) -> Result<Authorized> {
    let compact = raw.starts_with(compact_account::TAG);
    if !compact && !raw.starts_with(ACCOUNT_PREFIX.as_bytes()) {
        return classical(view, raw, chain_id, policy);
    }
    let policy = policy.context("inactive account registry")?;
    let document = account_candidate(raw, chain_id)?;
    let payload = &document["payload"];
    let transition = payload["contract"] == "_accounts";
    ensure!(
        compact == (policy.version == 2 && !transition),
        "incorrect account wire encoding"
    );
    let sender = payload["sender"].as_str().context("missing sender")?;
    let current = read(view, &record_key(sender))?;
    authority::verify(&document, current.as_ref(), policy)?;
    Ok(Authorized {
        document,
        transition_chi: transition.then_some(policy.transition_chi),
    })
}

fn classical(
    view: &StateView,
    raw: &[u8],
    chain_id: &str,
    policy: Option<&RegistryPolicy>,
) -> Result<Authorized> {
    let document = admit_transaction(raw, chain_id)?;
    let sender = document["payload"]["sender"]
        .as_str()
        .context("missing sender")?;
    ensure!(
        policy.is_none_or(|p| p.version == 1)
            && !view
                .contains(&record_key(sender))
                .map_err(anyhow::Error::msg)?,
        "hybrid authorization required"
    );
    Ok(Authorized {
        document,
        transition_chi: None,
    })
}

enum Progress {
    Nonce(u64),
    Transitioned,
}

#[derive(Default)]
struct Order {
    latest: HashMap<String, Progress>,
    chi: u128,
}

impl Order {
    fn previous_nonce(&self, view: &StateView, sender: &str) -> Result<Option<u64>> {
        match self.latest.get(sender) {
            Some(Progress::Nonce(n)) => Ok(Some(*n)),
            Some(Progress::Transitioned) => {
                bail!("account key change requires the next committed block")
            }
            None => committed_nonce(view, sender),
        }
    }

    fn include(
        &mut self,
        view: &StateView,
        limits: &Limits,
        authorized: &Authorized,
        minimum: u64,
    ) -> Result<u64> {
        let payload = &authorized.document["payload"];
        let sender = payload["sender"].as_str().context("missing sender")?;
        let nonce = payload["nonce"].as_u64().context("missing nonce")?;
        let supplied = payload["chi_supplied"].as_u64().context("missing budget")?;
        let previous = self.previous_nonce(view, sender)?;
        check_chi(supplied, minimum, Some(limits.tx)).map_err(anyhow::Error::msg)?;
        let total = self.chi + u128::from(supplied);
        ensure!(
            total <= u128::from(limits.block),
            "Block chi_supplied {total} would exceed the chain's per-block limit of {} chi",
            limits.block
        );
        validate_nonce(nonce, previous).map_err(anyhow::Error::msg)?;
        let progress = if authorized.transition_chi.is_some() {
            Progress::Transitioned
        } else {
            Progress::Nonce(nonce)
        };
        self.latest.insert(sender.to_owned(), progress);
        self.chi = total;
        Ok(nonce)
    }
}

fn committed_nonce(view: &StateView, sender: &str) -> Result<Option<u64>> {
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

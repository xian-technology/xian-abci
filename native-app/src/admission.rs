//! Decided blocks and proposals share the same ordered admission checks.
//! Authorization reads only committed state. A transition is a barrier for
//! that sender for the rest of the block, even if execution cannot pay for it.

use std::{collections::HashMap, sync::LazyLock};

use anyhow::{Context, Result, bail};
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
mod queue;
pub(crate) use authority::{LEGACY_PREFIX, validate_record};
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

// A refusal occupies one result slot but never carries a prepared VM call.
// Box just the accepted case so malformed inputs do not reserve VM contexts.
pub(crate) type Entry = Result<Box<Admitted>, String>;

pub(crate) fn admit(view: &StateView, meta: &BlockMeta, raws: &[Vec<u8>]) -> Result<Vec<Entry>> {
    let mut batch = Batch::new(view, meta)?;
    let mut entries = Vec::with_capacity(raws.len());
    for raw in raws {
        entries.push(match batch.check(raw) {
            Ok(valid) => Ok(Box::new(valid.prepare(raw, meta)?)),
            Err(reason) => Err(reason.block_message()?),
        });
    }
    Ok(entries)
}

pub(crate) fn process(view: &StateView, meta: &BlockMeta, raws: &[Vec<u8>]) -> Result<()> {
    let mut batch = Batch::new(view, meta)?;
    for raw in raws {
        if let Err(reason) = batch.check(raw) {
            bail!(reason.block_message()?)
        }
    }
    Ok(())
}

// Only explicit deterministic refusals become receipts. State reads, invalid
// committed records and internal preparation errors must still stop replay.
enum Failure {
    Decode(String),
    Classical,
    Invalid(String),
    Host(anyhow::Error),
}

impl From<anyhow::Error> for Failure {
    fn from(error: anyhow::Error) -> Self {
        Self::Host(error)
    }
}

impl Failure {
    fn decode(error: impl std::fmt::Display) -> Self {
        Self::Decode(error.to_string())
    }

    fn account(error: impl std::fmt::Display) -> Self {
        Self::decode(format_args!("Account authorization failed: {error}"))
    }

    fn block_message(self) -> Result<String> {
        match self {
            Self::Decode(error) => Ok(format!("Error decoding transaction: {error}")),
            Self::Classical => Self::account("hybrid authorization required").block_message(),
            Self::Invalid(error) => Ok(format!("Invalid transaction in block: {error}")),
            Self::Host(error) => Err(error),
        }
    }
}

struct Accepted {
    document: Value,
    transition_chi: Option<u64>,
    minimum: u64,
    nonce: u64,
}

impl Accepted {
    fn prepare(self, raw: &[u8], meta: &BlockMeta) -> Result<Admitted> {
        let tx = match self.transition_chi {
            Some(chi) => prepared_transition(raw, meta, chi),
            None => prepared_cached_tx(raw, &self.document, meta),
        }
        .context("could not prepare admitted transaction")?
        .with_minimum(self.minimum)
        .map_err(anyhow::Error::msg)?;
        Ok(Admitted {
            tx,
            nonce: self.nonce,
            document: self.document,
        })
    }
}

// Use the Python application's decoder selector. Neither prefix conveys
// authority. The decoder validates the whole envelope.
static ACCOUNT_PREFIX: LazyLock<String> = LazyLock::new(|| hex::encode(br#"{"metadata":{"auth":"#));

enum Wire {
    Classical,
    Account { compact: bool },
}

fn account_wire(raw: &[u8]) -> bool {
    raw.starts_with(compact_account::TAG) || raw.starts_with(ACCOUNT_PREFIX.as_bytes())
}

fn decode(raw: &[u8], chain_id: &str) -> Result<(Value, Wire), Failure> {
    if account_wire(raw) {
        let compact = raw.starts_with(compact_account::TAG);
        let doc = account_candidate(raw, chain_id).map_err(Failure::decode)?;
        Ok((doc, Wire::Account { compact }))
    } else {
        let doc = admit_transaction(raw, chain_id).map_err(Failure::decode)?;
        Ok((doc, Wire::Classical))
    }
}

enum Progress {
    Nonce(u64),
    Transitioned,
}

pub(crate) struct Batch<'a> {
    view: &'a StateView,
    chain_id: &'a str,
    limits: Limits,
    latest: HashMap<String, Progress>,
    chi: u128,
}

impl<'a> Batch<'a> {
    fn new(view: &'a StateView, meta: &'a BlockMeta) -> Result<Self> {
        let VmValue::String(chain_id) = &meta.chain_id else {
            bail!("missing chain ID")
        };
        Self::for_chain(view, chain_id)
    }

    pub(crate) fn for_chain(view: &'a StateView, chain_id: &'a str) -> Result<Self> {
        Ok(Self {
            view,
            chain_id,
            limits: Limits::read(view)?,
            latest: HashMap::new(),
            chi: 0,
        })
    }

    fn authorize(&self, document: &Value, wire: Wire) -> Result<Option<u64>, Failure> {
        let sender = sender(document)?;
        if matches!(self.latest.get(sender), Some(Progress::Transitioned)) {
            return Err(Failure::account(
                "account key change requires the next committed block",
            ));
        }
        match wire {
            Wire::Account { compact } => self.account(document, sender, compact),
            Wire::Classical => {
                self.classical(sender)?;
                Ok(None)
            }
        }
    }

    fn check(&mut self, raw: &[u8]) -> Result<Accepted, Failure> {
        let (document, wire) = decode(raw, self.chain_id)?;
        let transition_chi = self.authorize(&document, wire)?;
        let payload = &document["payload"];
        let sender = sender(&document)?;
        let minimum = self.limits.minimums.required(raw.len());
        let nonce = self.include(payload, sender, minimum, transition_chi.is_some())?;
        Ok(Accepted {
            document,
            transition_chi,
            minimum,
            nonce,
        })
    }

    // Only advance the sender and reserve block capacity after both checks pass.
    fn include(
        &mut self,
        payload: &Value,
        sender: &str,
        minimum: u64,
        transition: bool,
    ) -> Result<u64, Failure> {
        let total = self.budget(payload, minimum)?;
        let nonce = payload["nonce"].as_u64().context("missing nonce")?;
        let previous = match self.latest.get(sender) {
            Some(Progress::Nonce(n)) => Some(*n),
            _ => committed_nonce(self.view, sender)?,
        };
        validate_nonce(nonce, previous).map_err(Failure::Invalid)?;
        let progress = if transition {
            Progress::Transitioned
        } else {
            Progress::Nonce(nonce)
        };
        self.latest.insert(sender.to_owned(), progress);
        self.chi = total;
        Ok(nonce)
    }

    fn budget(&self, payload: &Value, minimum: u64) -> Result<u128, Failure> {
        let supplied = payload["chi_supplied"].as_u64().context("missing budget")?;
        check_chi(supplied, minimum, Some(self.limits.tx)).map_err(Failure::Invalid)?;
        let total = self.chi + u128::from(supplied);
        if total > u128::from(self.limits.block) {
            return Err(Failure::Invalid(format!(
                "Block chi_supplied {total} would exceed the chain's per-block limit of {} chi",
                self.limits.block
            )));
        }
        Ok(total)
    }

    fn classical(&self, sender: &str) -> Result<(), Failure> {
        if self
            .limits
            .registry
            .as_ref()
            .is_some_and(|p| p.version == 2)
            || self
                .view
                .contains(&record_key(sender))
                .map_err(anyhow::Error::msg)?
        {
            return Err(Failure::Classical);
        }
        Ok(())
    }

    fn account(
        &self,
        document: &Value,
        sender: &str,
        compact: bool,
    ) -> Result<Option<u64>, Failure> {
        let policy = self
            .limits
            .registry
            .as_ref()
            .ok_or_else(|| Failure::account("inactive account registry or incorrect chain"))?;
        let transition = document["payload"]["contract"] == "_accounts";
        if compact != (policy.version == 2 && !transition) {
            return Err(Failure::account(
                "incorrect wire encoding for committed account policy",
            ));
        }
        let current = read(self.view, &record_key(sender))?;
        let listed = read(self.view, &format!("{LEGACY_PREFIX}{sender}"))?;
        authority::verify(
            document,
            current.as_ref(),
            policy,
            listed == Some(VmValue::Bool(true)),
        )
        .map_err(Failure::account)?;
        Ok(transition.then_some(policy.transition_chi))
    }
}

fn sender(document: &Value) -> Result<&str> {
    document["payload"]["sender"]
        .as_str()
        .context("missing sender")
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

//! Check each local change when loading the inventory. Check the combined
//! policy at activation, including effects of earlier patches in the block.
use crate::{
    admission::{
        policy::{FEES, Fees, Limits, MINIMUMS, RegistryPolicy},
        strict,
    },
    matrict,
    system::{
        CHECKPOINTS, anchor_record, anchors_due, checkpoints_due,
        evidence::{PERIOD, required},
        get, validate_anchor, validate_checkpoint,
        validators::CONSENSUS,
    },
};
use anyhow::{Context, Result, bail, ensure};
use std::collections::BTreeMap;
use xian_vm_core::{
    VmValue as V,
    lmdb_env::storage_key_error,
    validator::{CHI_RATE_KEY, ChiMinimums, POLICY_KEY, StateView, policy_version, valid_chi_rate},
};

const SUITE: &str = "validators.consensus_key_type";

fn storable(key: &str) -> Result<()> {
    if let Some(message) = storage_key_error(key) {
        bail!(message)
    }
    Ok(())
}

/// Whether only the node writes this key, such as a nonce. Governance decides
/// the fee policy, the chi minimums and the runtime features.
fn node_record(key: &str) -> bool {
    key.starts_with("__")
        && !matches!(key, FEES | MINIMUMS)
        && !key.starts_with("__runtime_features.")
}

fn protected(key: &str) -> bool {
    matches!(key, SUITE | CONSENSUS)
        || node_record(key)
        || matrict::protected(key)
        || (key.starts_with("_accounts.") && key != POLICY_KEY)
}

fn writable(key: &str) -> Result<()> {
    ensure!(!key.is_empty(), "empty patch key");
    ensure!(!protected(key), "protected patch key {key}");
    ensure!(
        !key.ends_with(".__code__") && !key.ends_with(".__xian_ir_v1__"),
        "patch contract source instead of code or IR"
    );
    storable(key)?;
    if let Some((name, variable)) = key.split_once('.') {
        ensure!(!variable.starts_with("__source__."), "invalid source key");
        if variable == "__source__" {
            storable(&format!("{name}.__xian_ir_v1__"))?;
        }
    }
    Ok(())
}

pub(crate) fn validate(key: &str, value: &V) -> Result<()> {
    writable(key)?;
    match key {
        FEES => Fees::parse(value).map(drop),
        MINIMUMS => ChiMinimums::parse(value)
            .map_err(anyhow::Error::msg)
            .map(drop),
        PERIOD => required(value).map(drop),
        CHI_RATE_KEY => valid_chi_rate(value.clone())
            .context("invalid chi rate")
            .map(drop),
        POLICY_KEY => policy_version(value)
            .context("invalid account policy")
            .map(drop),
        _ => {
            if key.starts_with("__runtime_features.") {
                // The native pool identity is immutable. Historical zk can only be disabled.
                ensure!(
                    key == "__runtime_features.zk" && value == &V::Bool(false),
                    "unsupported runtime feature {key}"
                );
            }
            validate_checkpoint(key, value)
                .and_then(|()| validate_anchor(key, value))
                .with_context(|| format!("invalid value for {key}"))
        }
    }
}

pub(crate) fn check(view: &StateView, changes: &BTreeMap<String, V>) -> Result<()> {
    let candidate = |key: &str| changes.get(key);
    if changes
        .keys()
        .any(|key| matches!(key.as_str(), FEES | MINIMUMS | POLICY_KEY))
    {
        Limits::from_state(|key| match candidate(key) {
            Some(value) => Ok(Some(value.clone())),
            None => view.get(key).map_err(anyhow::Error::msg),
        })?;
    }
    check_clocks(view, changes)?;
    if changes.keys().any(|key| key.starts_with("currency.__")) {
        let flag = view.get(matrict::FLAG).map_err(anyhow::Error::msg)?;
        ensure!(
            !matrict::enabled(flag)?,
            "native pool requires canonical currency"
        );
    }
    if let Some(next) = candidate(POLICY_KEY) {
        check_account_policy(view, next)?;
    }
    check_validator_authority(view, changes)
}

/// The strict mode is fixed at genesis. Its enrollment can only be closed.
fn check_account_policy(view: &StateView, next: &V) -> Result<()> {
    let next = RegistryPolicy::parse(next)?;
    let Some(current) = RegistryPolicy::read(view)?.filter(|policy| policy.version == 2) else {
        ensure!(next.version != 2, "cannot change strict account mode");
        return Ok(());
    };
    ensure!(next.version == 2, "cannot change strict account mode");
    let change = (current.enrollment_open, next.enrollment_open);
    ensure!(
        change.0 == change.1 || change == (Some(true), Some(false)),
        "strict enrollment can only be closed, never opened or removed"
    );
    Ok(())
}

/// The queues the next block reads, including records already on chain.
fn check_clocks(view: &StateView, changes: &BTreeMap<String, V>) -> Result<()> {
    let patched = |key: &str| match changes.get(key) {
        Some(value) => Ok(value.clone()),
        None => get(view, key),
    };
    if changes.keys().any(|key| key.starts_with(CHECKPOINTS)) {
        checkpoints_due(patched, 0)?;
    }
    if changes.keys().any(|key| anchor_record(key)) {
        anchors_due(patched, 0)?;
    }
    Ok(())
}

fn check_validator_authority(view: &StateView, changes: &BTreeMap<String, V>) -> Result<()> {
    let protected = changes
        .keys()
        .any(|key| key.starts_with("validators.") || key.starts_with("validator_key_proofs."));
    if protected {
        ensure!(
            !strict(view)? && get(view, SUITE)? != V::String("ml_dsa_65".into()),
            "cannot rewrite hardened validator authority"
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests;

//! Validate both the declared genesis rows and the effective state. Rewards
//! are applied last and must not hide an invalid declaration.
use std::collections::HashMap;

use anyhow::{Context, Result, bail, ensure};
use serde_json::Value;
use xian_vm_core::{
    VmValue,
    validator::{
        CHI_RATE_KEY, POLICY_KEY, StateView, decode_stored_value, is_truthy, record_key,
        valid_chi_rate,
    },
};

use crate::{
    admission::{
        policy::{EXECUTION, FEES, MINIMUMS, expected_execution, staged_policy},
        strict, validate_record,
    },
    system::{
        evidence::{PERIOD, required},
        get,
    },
};

const EVIDENCE: &str = "__evidence_policy";
const ZK: &str = "__runtime_features.zk";
const POOL: &str = "__runtime_features.matrict";

type Entries<'a> = HashMap<&'a str, &'a Value>;

pub(super) fn validate(block: &Value, view: &StateView) -> Result<()> {
    let rows = block["genesis"]
        .as_array()
        .context("missing genesis rows")?;
    let rewards = block["rewards"].as_array().map_or(&[][..], Vec::as_slice);
    let entries = declarations(rows, rewards)?;
    ensure!(
        entries.get(EXECUTION).copied() == Some(&expected_execution()?),
        "missing or incompatible genesis execution policy"
    );
    staged_policy(view)?;
    valid_chi_rate(get(view, CHI_RATE_KEY)?).context("invalid genesis chi rate")?;
    evidence(&entries, rewards)?;
    accounts(&entries, view, rows.iter().chain(rewards))
}

fn accounts<'a>(
    entries: &Entries,
    view: &StateView,
    rows: impl Iterator<Item = &'a Value>,
) -> Result<()> {
    records(entries, view)?;
    if strict(view)? {
        for row in rows {
            custody(row, entries)?;
        }
    }
    Ok(())
}

fn protected(key: &str) -> bool {
    matches!(
        key,
        FEES | MINIMUMS
            | ZK
            | POOL
            | "currency.__source__"
            | "currency.__xian_ir_v1__"
            | "validators.consensus_key_type"
            | "currency.balances:con_native_shielded_pool"
    ) || key.starts_with("_accounts.")
        || key.starts_with("currency.approvals:con_native_shielded_pool:")
}

fn permitted(key: &str, value: &Value) -> Result<()> {
    if key == "__matrict_pool_id" || key.starts_with("con_native_shielded_pool.") {
        bail!("unsupported native pool state")
    }
    if matches!(key, ZK | POOL) {
        ensure!(value == false, "unsupported genesis feature {key}");
    }
    Ok(())
}

fn declarations<'a>(rows: &'a [Value], rewards: &[Value]) -> Result<Entries<'a>> {
    let mut entries = Entries::new();
    for row in rows {
        let key = row["key"].as_str().context("missing genesis key")?;
        permitted(key, &row["value"])?;
        if protected(key) || matches!(key, EXECUTION | EVIDENCE | PERIOD) {
            ensure!(
                entries.insert(key, &row["value"]).is_none(),
                "duplicate genesis key {key}"
            );
        }
    }
    for row in rewards {
        let key = row["key"].as_str().context("missing reward key")?;
        permitted(key, &row["value"])?;
        ensure!(!protected(key), "genesis rewards cannot override {key}");
    }
    Ok(entries)
}

pub(super) fn decoded(value: &Value) -> Result<VmValue> {
    decode_stored_value(&serde_json::to_vec(value)?).map_err(|error| anyhow::anyhow!("{error}"))
}

fn evidence(entries: &Entries, rewards: &[Value]) -> Result<()> {
    // The full effective policy is checked when constructing consensus params.
    let declared = *entries
        .get(EVIDENCE)
        .context("missing genesis evidence policy")?;
    if let Some(row) = rewards.iter().rev().find(|row| row["key"] == EVIDENCE) {
        ensure!(
            &row["value"] == declared,
            "staged evidence policy disagrees with genesis"
        );
    }
    if let Some(period) = entries.get(PERIOD) {
        let days = period
            .as_i64()
            .context("invalid genesis unbonding period")?;
        let duration = required(&VmValue::Int(days.into()))?;
        let VmValue::Int(target) = decoded(&declared["target_max_age_duration"])? else {
            bail!("invalid genesis evidence target")
        };
        ensure!(
            duration <= i64::try_from(target)?,
            "insufficient genesis evidence retention"
        );
    }
    Ok(())
}

fn address(text: &str) -> bool {
    text.len() == 64 && text.bytes().all(|b| b.is_ascii_hexdigit())
}

fn records(entries: &Entries, view: &StateView) -> Result<()> {
    let registry = entries.get(POLICY_KEY);
    ensure!(
        registry.is_none_or(|policy| !policy.is_null()),
        "null account policy"
    );
    for key in entries
        .keys()
        .filter(|k| k.starts_with("_accounts.") && **k != POLICY_KEY)
    {
        let owner = key
            .strip_prefix("_accounts.records:")
            .context("invalid account registry entry")?;
        ensure!(
            registry.is_some() && address(owner) && !owner.bytes().any(|b| b.is_ascii_uppercase()),
            "invalid genesis account record key"
        );
        validate_record(&get(view, key)?)?;
    }
    Ok(())
}

fn custody(row: &Value, entries: &Entries) -> Result<()> {
    let key = row["key"].as_str().context("missing balance key")?;
    let Some(owner) = key.strip_prefix("currency.balances:") else {
        return Ok(());
    };
    // Python str.strip also includes the four ASCII information separators.
    let trimmed = owner.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c));
    if !address(trimmed) || !is_truthy(&decoded(&row["value"])?) {
        return Ok(());
    }
    // Record keys are already required to be canonical lowercase hex.
    ensure!(
        entries.contains_key(record_key(owner).as_str()),
        "missing strict genesis custody for {owner}"
    );
    Ok(())
}

#[cfg(test)]
mod tests;

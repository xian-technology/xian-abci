//! Check the consensus declarations against the validator set and evidence
//! limits derived from staged state. Declarations never determine reply order.
use std::collections::HashMap;

use super::policy::decoded;
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use xian_vm_core::{
    VmValue as V,
    validator::{StateView, is_truthy, record_key},
};

use crate::{
    admission,
    system::get,
    wire::{ConsensusParams, ValidatorUpdate, public_key::Sum},
};

#[cfg(test)]
mod tests;

const ED: &str = "ed25519";
const ML: &str = "ml_dsa_65";

pub(super) fn validate(
    document: &Value,
    validators: &[ValidatorUpdate],
    params: &ConsensusParams,
    view: &StateView,
) -> Result<()> {
    let name = suite(validators)?;
    check_evidence(document, params, view)?;
    if let Some(types) = document.pointer("/consensus_params/validator") {
        ensure!(types.is_object(), "invalid validator parameters");
    }
    let names = document.pointer("/consensus_params/validator/pub_key_types");
    ensure!(
        names.map_or(name == ED, |v| v == &json!([name])),
        "wrong genesis validator suite"
    );
    let entries = document["validators"]
        .as_array()
        .context("missing genesis validators")?;
    check_membership(entries, validators, name)?;
    state::validate(&document["abci_genesis"], validators, name, view)
}

fn key(update: &ValidatorUpdate) -> Result<&Sum> {
    update
        .pub_key
        .as_ref()
        .and_then(|k| k.sum.as_ref())
        .context("missing genesis key")
}

pub(super) fn suite(validators: &[ValidatorUpdate]) -> Result<&'static str> {
    Ok(
        match key(validators.first().context("empty genesis validator set")?)? {
            Sum::Ed25519(_) => ED,
            Sum::Mldsa65(_) => ML,
        },
    )
}

fn check_membership(entries: &[Value], validators: &[ValidatorUpdate], name: &str) -> Result<()> {
    ensure!(
        entries.len() == validators.len(),
        "wrong genesis validator count"
    );
    let mut powers = HashMap::new();
    for update in validators {
        let raw = match key(update)? {
            Sum::Ed25519(bytes) | Sum::Mldsa65(bytes) => bytes,
        };
        powers.insert(raw, update.power);
    }
    for entry in entries {
        let declared = &entry["pub_key"];
        ensure!(declared["type"] == name, "wrong validator key type");
        let raw = STANDARD.decode(
            declared["value"]
                .as_str()
                .context("missing genesis public key")?,
        )?;
        let power = powers
            .remove(&raw)
            .context("unknown or duplicate genesis validator")?;
        ensure!(
            power == declared_power(entry, name, &raw)?,
            "wrong genesis validator power"
        );
    }
    Ok(())
}

fn declared_power(entry: &Value, name: &str, raw: &[u8]) -> Result<i64> {
    let value = &entry["power"];
    if name == ML {
        if let Some(address) = entry.get("address").filter(|v| !v.is_null() && *v != "") {
            let expected = hex::encode(&Sha256::digest(raw)[..20]);
            ensure!(
                address
                    .as_str()
                    .is_some_and(|s| s.eq_ignore_ascii_case(&expected)),
                "incorrect genesis validator address"
            );
        }
        let digits = value.as_str().context("expected quoted validator power")?;
        ensure!(
            digits.bytes().all(|b| b.is_ascii_digit()),
            "invalid validator power"
        );
        return Ok(digits.parse()?);
    }
    match value {
        Value::String(value) => Ok(value.trim().parse()?),
        _ => value.as_i64().context("invalid validator power"),
    }
}

fn check_evidence(document: &Value, params: &ConsensusParams, view: &StateView) -> Result<()> {
    let checkpoint = checkpoint_nanos(&document["abci_genesis"], view)?;
    let Some(declared) = document.get("consensus_params") else {
        // Even without declared consensus limits Python checks that the
        // checkpoint can evaluate the committed evidence policy.
        let V::Int(n) = checkpoint else {
            bail!("invalid checkpoint nanos")
        };
        crate::system::consensus_params(view, 0, n.try_into()?)?;
        return Ok(());
    };
    let nanos = super::nanos(
        document["genesis_time"]
            .as_str()
            .context("missing genesis time")?,
    )?;
    ensure!(
        checkpoint == V::Int(nanos.into()),
        "wrong genesis evidence checkpoint time"
    );
    check_limits(declared, params)
}

fn check_limits(declared: &Value, params: &ConsensusParams) -> Result<()> {
    let evidence = params
        .evidence
        .as_ref()
        .context("missing evidence parameters")?;
    let duration = evidence
        .max_age_duration
        .context("missing evidence duration")?;
    let age = i128::from(duration.seconds) * 1_000_000_000 + i128::from(duration.nanos);
    let expected = json!({
        "max_bytes":evidence.max_bytes.to_string(),
        "max_age_duration":age.to_string(),
        "max_age_num_blocks":evidence.max_age_num_blocks.to_string(),
    });
    ensure!(
        declared["evidence"] == expected,
        "wrong genesis evidence limits"
    );
    Ok(())
}

fn checkpoint_nanos(block: &Value, view: &StateView) -> Result<V> {
    if let Some(nanos) = block.get("nanos") {
        return decoded(nanos);
    }
    let V::Dict(fields) = get(view, "__evidence_policy")? else {
        bail!("missing evidence policy")
    };
    fields
        .into_iter()
        .find_map(|(k, v)| match k {
            V::String(s) if s == "growth_start_nanos" => Some(v),
            _ => None,
        })
        .context("missing evidence anchor")
}

mod state;

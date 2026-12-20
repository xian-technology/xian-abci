//! Authorize an already decoded account candidate against the parent's
//! record. The enclosing admission batch selects the policy and encoding
//! and enforces the post-transition barrier. No proof survives this call.
mod record;
#[cfg(test)]
mod tests;

use super::RegistryPolicy;
use anyhow::{Context, Result, bail, ensure};
use ed25519_dalek::{Signature, VerifyingKey};
use record::{Keys, Record};
use serde_json::Value;
use xian_fastpath_core::canonical_json;
use xian_vm_core::{VmValue, validator::verify_account_components};

const SCHEME: &str = "ed25519_ml_dsa_65_v1";
const FRAME: &[u8] = b"XIAN-ACCOUNT-AUTH\0\x01\x01";

pub(super) fn verify(
    document: &Value,
    current: Option<&VmValue>,
    policy: &RegistryPolicy,
) -> Result<()> {
    let payload = &document["payload"];
    let auth = &document["metadata"]["auth"];
    let current = current.map(Record::parse).transpose()?;
    // The compact decoder already reconstructed the signed JSON, including
    // the Base64 record for binary payments. Keep the original number tags.
    let bytes = canonical_json(payload)?;
    let message = bytes.as_bytes();
    if payload["contract"] != "_accounts" {
        require_auth(auth, SCHEME, 2)?;
        let record = current.context("hybrid account required")?;
        return proof(
            &record.active,
            record.epoch,
            b"transaction",
            message,
            &auth["signature"],
        );
    }
    transition(payload, auth, current.as_ref(), policy, message)
}

fn transition(
    payload: &Value,
    auth: &Value,
    current: Option<&Record>,
    policy: &RegistryPolicy,
    message: &[u8],
) -> Result<()> {
    let budget = payload["chi_supplied"]
        .as_u64()
        .context("missing chi budget")?;
    ensure!(
        budget >= policy.transition_chi,
        "insufficient registry chi budget"
    );
    let next = Record::proposed(&payload["kwargs"])?;
    let active_field = verify_current(payload, auth, current, policy, &next, message)?;
    proof(
        &next.active,
        next.epoch,
        b"new_active",
        message,
        &auth[active_field],
    )?;
    proof(
        &next.recovery,
        next.epoch,
        b"new_recovery",
        message,
        &auth["recovery_proof"],
    )
}

// A self-certifying create carries the new active proof in signature.
// Other operations reserve signature for the incumbent authority.
fn verify_current(
    payload: &Value,
    auth: &Value,
    current: Option<&Record>,
    policy: &RegistryPolicy,
    next: &Record,
    message: &[u8],
) -> Result<&'static str> {
    let active_field = match (payload["function"].as_str(), current) {
        (Some("create"), None) => {
            require_auth(auth, "xian_account_create_v1", 3)?;
            ensure!(
                next.epoch == 0 && payload["sender"] == next.address(),
                "invalid self-certifying account"
            );
            "signature"
        }
        (Some("enroll"), None) => {
            ensure!(policy.enrollment_open, "legacy enrollment is unavailable");
            enroll(&payload["sender"], message, auth, next)?;
            "active_proof"
        }
        (Some("rotate" | "recover"), Some(old)) => {
            replace(auth, old, next, message)?;
            "active_proof"
        }
        _ => bail!("invalid account transition for current authority"),
    };
    Ok(active_field)
}

fn replace(auth: &Value, old: &Record, next: &Record, message: &[u8]) -> Result<()> {
    require_auth(auth, SCHEME, 4)?;
    old.check_replacement(next)?;
    proof(
        &old.recovery,
        old.epoch,
        b"authority",
        message,
        &auth["signature"],
    )
}

// Each branch reads every required field, so the count also rules out extras.
fn require_auth(auth: &Value, scheme: &str, count: usize) -> Result<()> {
    ensure!(
        auth.as_object().is_some_and(|o| o.len() == count) && auth["scheme"] == scheme,
        "invalid account authentication fields"
    );
    Ok(())
}

fn decode_hex<const N: usize>(raw: &str) -> Result<[u8; N]> {
    ensure!(
        !raw.bytes().any(|b| b.is_ascii_uppercase()),
        "noncanonical account hex"
    );
    hex::decode(raw)?
        .try_into()
        .map_err(|_| anyhow::anyhow!("invalid account hex length"))
}

fn text(value: &Value) -> Result<&str> {
    value.as_str().context("missing account proof or key")
}

fn proof(keys: &Keys, epoch: u64, role: &[u8], message: &[u8], signature: &Value) -> Result<()> {
    let frame = decode_hex::<3401>(text(signature)?)?;
    let epoch = epoch.to_be_bytes();
    let proofs = frame
        .strip_prefix(FRAME)
        .and_then(|f| f.strip_prefix(&epoch))
        .context("invalid account proof frame or epoch")?;
    let transcript = [
        b"XIAN-ACCOUNT-TX\0\x01\x01".as_slice(),
        &[u8::try_from(role.len())?],
        role,
        &epoch,
        &keys.ed,
        &keys.pq,
        &u32::try_from(message.len())?.to_be_bytes(),
        message,
    ]
    .concat();
    ensure!(
        verify_account_components(&keys.ed, &keys.pq, &transcript, proofs),
        "invalid hybrid account proof"
    );
    Ok(())
}

fn enroll(sender: &Value, message: &[u8], auth: &Value, next: &Record) -> Result<()> {
    require_auth(auth, "ed25519_enroll_v1", 4)?;
    let ed = decode_hex(text(sender)?)?;
    ensure!(
        next.epoch == 0 && next.active.ed != ed && next.recovery.ed != ed,
        "invalid enrollment record"
    );
    let signature = decode_hex(text(&auth["signature"])?)?;
    let transcript = [
        b"XIAN-ACCOUNT-ENROLL\0\x01\x01".as_slice(),
        &u32::try_from(message.len())?.to_be_bytes(),
        message,
    ]
    .concat();
    VerifyingKey::from_bytes(&ed)?
        .verify_strict(&transcript, &Signature::from_bytes(&signature))?;
    Ok(())
}

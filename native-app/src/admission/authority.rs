//! Authorize an already decoded account candidate against the parent's
//! record. The enclosing admission batch selects the policy and encoding
//! and enforces the post-transition barrier. No proof survives this call.
//! The first refusal becomes a finalized receipt, so the checks follow the
//! order in xian.account_registry, including proof decoding before authority.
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
const BAD_FIELDS: &str = "unexpected or missing fields";
const BAD_HEX: &str = "invalid canonical hex or length";

pub(crate) fn validate_record(value: &VmValue) -> Result<()> {
    Record::parse(value).map(drop)
}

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
    if payload["contract"] == "_accounts" {
        transition(payload, auth, current.as_ref(), policy, message)
    } else {
        exact_fields(auth, &["scheme", "signature"])?;
        let record = current
            .filter(|_| auth["scheme"] == SCHEME)
            .context("hybrid account required")?;
        let signature = signature(&auth["signature"])?;
        ensure!(
            proof(
                &record.active,
                record.epoch,
                b"transaction",
                message,
                &signature
            ),
            "invalid hybrid transaction signature"
        );
        Ok(())
    }
}

enum Authority<'a> {
    Create,
    Enroll,
    Replace(&'a Record),
}

fn authority<'a>(
    payload: &Value,
    current: Option<&'a Record>,
    policy: &RegistryPolicy,
) -> Result<Authority<'a>> {
    let operation = payload["function"].as_str().unwrap_or_default();
    ensure!(
        matches!(operation, "create" | "enroll" | "rotate" | "recover"),
        "unsupported registry operation"
    );
    let budget = payload["chi_supplied"]
        .as_u64()
        .context("missing chi budget")?;
    ensure!(
        budget >= policy.transition_chi,
        "insufficient registry chi budget"
    );
    if operation == "enroll" {
        ensure!(policy.enrollment_open, "legacy enrollment is unavailable");
    }
    match (operation, current) {
        ("create", None) => Ok(Authority::Create),
        ("enroll", None) => Ok(Authority::Enroll),
        ("rotate" | "recover", Some(old)) => Ok(Authority::Replace(old)),
        _ => bail!("invalid account transition for current authority"),
    }
}

fn transition(
    payload: &Value,
    auth: &Value,
    current: Option<&Record>,
    policy: &RegistryPolicy,
    message: &[u8],
) -> Result<()> {
    let authority = authority(payload, current, policy)?;
    // A create carries the new active proof in signature. Other operations
    // reserve signature for the incumbent authority.
    let active_field = if matches!(authority, Authority::Create) {
        exact_fields(auth, &["scheme", "signature", "recovery_proof"])?;
        "signature"
    } else {
        exact_fields(
            auth,
            &["scheme", "signature", "active_proof", "recovery_proof"],
        )?;
        "active_proof"
    };
    let next = Record::proposed(&payload["kwargs"])?;
    let epoch = current.map_or(Some(0), |old| old.epoch.checked_add(1));
    ensure!(epoch == Some(next.epoch), "invalid next key epoch");
    let active = signature(&auth[active_field])?;
    let recovery = signature(&auth["recovery_proof"])?;
    authority.verify(&payload["sender"], auth, &next, message)?;
    ensure!(
        proof(&next.active, next.epoch, b"new_active", message, &active),
        "invalid active possession proof"
    );
    ensure!(
        proof(
            &next.recovery,
            next.epoch,
            b"new_recovery",
            message,
            &recovery
        ),
        "invalid recovery possession proof"
    );
    Ok(())
}

impl Authority<'_> {
    fn verify(&self, sender: &Value, auth: &Value, next: &Record, message: &[u8]) -> Result<()> {
        match self {
            Self::Create => ensure!(
                auth["scheme"] == "xian_account_create_v1" && sender == &next.address(),
                "invalid self-certifying account address or scheme"
            ),
            Self::Enroll => enroll(sender, message, auth, next)?,
            Self::Replace(old) => {
                ensure!(auth["scheme"] == SCHEME, "invalid authority scheme");
                let authority = signature(&auth["signature"])?;
                ensure!(
                    proof(&old.recovery, old.epoch, b"authority", message, &authority),
                    "invalid current recovery authority"
                );
                old.check_replacement(next)?;
            }
        }
        Ok(())
    }
}

fn exact_fields(value: &Value, expected: &[&str]) -> Result<()> {
    let fields = value.as_object().context(BAD_FIELDS)?;
    ensure!(
        fields.len() == expected.len() && expected.iter().all(|key| fields.contains_key(*key)),
        BAD_FIELDS
    );
    Ok(())
}

fn decode_hex<const N: usize>(raw: &str) -> Result<[u8; N]> {
    ensure!(!raw.bytes().any(|b| b.is_ascii_uppercase()), BAD_HEX);
    hex::decode(raw)
        .context(BAD_HEX)?
        .try_into()
        .map_err(|_| anyhow::anyhow!(BAD_HEX))
}

type Frame = [u8; 3401];

fn signature(value: &Value) -> Result<Frame> {
    decode_hex(value.as_str().context(BAD_HEX)?)
}

fn proof(keys: &Keys, epoch: u64, role: &[u8], message: &[u8], frame: &Frame) -> bool {
    let epoch = epoch.to_be_bytes();
    let Some(proofs) = frame
        .strip_prefix(FRAME)
        .and_then(|f| f.strip_prefix(&epoch))
    else {
        return false;
    };
    let (Ok(role_len), Ok(message_len)) = (u8::try_from(role.len()), u32::try_from(message.len()))
    else {
        return false;
    };
    let transcript = [
        b"XIAN-ACCOUNT-TX\0\x01\x01".as_slice(),
        &[role_len],
        role,
        &epoch,
        &keys.ed,
        &keys.pq,
        &message_len.to_be_bytes(),
        message,
    ]
    .concat();
    verify_account_components(&keys.ed, &keys.pq, &transcript, proofs)
}

fn enroll(sender: &Value, message: &[u8], auth: &Value, next: &Record) -> Result<()> {
    ensure!(
        auth["scheme"] == "ed25519_enroll_v1",
        "invalid enrollment scheme"
    );
    let ed = decode_hex(sender.as_str().context(BAD_HEX)?)?;
    let signature = decode_hex(auth["signature"].as_str().context(BAD_HEX)?)?;
    let transcript = [
        b"XIAN-ACCOUNT-ENROLL\0\x01\x01".as_slice(),
        &u32::try_from(message.len())?.to_be_bytes(),
        message,
    ]
    .concat();
    VerifyingKey::from_bytes(&ed)
        .and_then(|key| key.verify_strict(&transcript, &Signature::from_bytes(&signature)))
        .context("Signature was forged or corrupt")?;
    ensure!(
        next.active.ed != ed && next.recovery.ed != ed,
        "replacement keys must be fresh"
    );
    Ok(())
}

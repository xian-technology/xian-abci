//! Fresh native XIAN pools have a fixed program identity and an empty ledger.
//! Verify declarations before accepting the staged genesis root.
use super::{Entries, canonical_id, decoded};
use crate::matrict::{APPROVALS, BALANCE, FLAG, ID, POOL, field};
use anyhow::{Context, Result, bail, ensure};
use serde_json::Value;
use sha2::{Digest, Sha256};
use xian_compiler_core::{CompileOptions, XIAN_VM_V2_PROFILE, compile_contract_source};
use xian_vm_core::{VmValue, validator::is_truthy};

// Consensus pins shared with xian.matrict.validate_genesis.
const SOURCE_HASH: &str = "f92ab974221bff95d152f559791b0854d307bc82a6a157f994e7368e127f5bc0";
const CURRENCY_HASH: &str = "ad08626626ab964a65def6346f05ee61c1beea39e1c6535bbaf93b34a96dd984";

pub(super) fn validate(entries: &Entries) -> Result<()> {
    match entries.get(FLAG).copied() {
        None | Some(Value::Bool(false)) => {
            ensure!(
                !entries.contains_key(ID) && !entries.keys().any(|key| field(key).is_some()),
                "disabled native XIAN pool cannot contain capabilities or ledger entries"
            );
            return Ok(());
        }
        Some(Value::Bool(true)) => {}
        _ => bail!("native XIAN pool capability must be a boolean"),
    }
    requirements(entries)?;
    empty(entries)?;
    program(entries, POOL, SOURCE_HASH)?;
    program(entries, "currency", CURRENCY_HASH)
}

fn requirements(entries: &Entries) -> Result<()> {
    let id = entries
        .get(ID)
        .and_then(|v| v.as_str())
        .context("missing native XIAN genesis pool ID")?;
    ensure!(
        canonical_id(id) && id.bytes().any(|b| b != b'0'),
        "invalid native XIAN genesis pool ID"
    );
    ensure!(
        entries
            .get("validators.consensus_key_type")
            .and_then(|v| v.as_str())
            == Some("ml_dsa_65"),
        "native XIAN pool requires ML-DSA validators"
    );
    Ok(())
}

const COUNTERS: [&str; 3] = ["note_count", "serial_count", "escrow_atoms"];
const METADATA: [&str; 6] = [
    "__source__",
    "__xian_ir_v1__",
    "__submitted__",
    "__developer__",
    "__deployer__",
    "__initiator__",
];

fn empty(entries: &Entries) -> Result<()> {
    for (key, value) in entries {
        ensure!(
            !key.starts_with(APPROVALS),
            "native XIAN escrow cannot have approvals"
        );
        if let Some(name) = field(key) {
            ensure!(
                COUNTERS.contains(&name)
                    || METADATA.contains(&name)
                    || (*key == crate::matrict::PRIVATE_FEES && value.as_bool() == Some(true))
                    || (*key == crate::matrict::SINGLE_PROOF_FEES
                        && value.as_bool() == Some(true)
                        && entries.contains_key(crate::matrict::PRIVATE_FEES))
                    || (name == "__owner__" && value.is_null()),
                "native XIAN genesis pool must start empty and unowned"
            );
        }
    }
    zero_escrow(entries)
}

fn zero_escrow(entries: &Entries) -> Result<()> {
    for name in COUNTERS {
        let key = format!("{POOL}.{name}");
        let value = entries
            .get(key.as_str())
            .with_context(|| format!("missing {name}"))?;
        ensure!(
            decoded(value)? == VmValue::Int(0.into()),
            "expected zero genesis {name}"
        );
    }
    if let Some(balance) = entries.get(BALANCE) {
        let v = decoded(balance)?;
        ensure!(
            matches!(v, VmValue::Int(_) | VmValue::Decimal(_) | VmValue::Bool(_)) && !is_truthy(&v),
            "native XIAN genesis escrow balance must be zero"
        );
    }
    Ok(())
}

fn program(entries: &Entries, name: &str, hash: &str) -> Result<()> {
    let source = entries
        .get(format!("{name}.__source__").as_str())
        .and_then(|v| v.as_str())
        .with_context(|| format!("missing {name} source"))?;
    ensure!(
        hex::encode(Sha256::digest(source)) == hash,
        "unrecognized {name} source in native XIAN pool genesis"
    );
    let options = CompileOptions {
        vm_profile: XIAN_VM_V2_PROFILE.into(),
    };
    let compiled = compile_contract_source(name, source, &options)
        .map_err(|_| anyhow::anyhow!("could not compile {name} genesis source"))?;
    let executable = entries
        .get(format!("{name}.__xian_ir_v1__").as_str())
        .and_then(|v| v.as_str());
    ensure!(
        executable == Some(&compiled.vm_ir_json),
        "native XIAN genesis executable does not match {name} source"
    );
    Ok(())
}

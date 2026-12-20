//! Compatibility checks for the same rooted records as execution_policy.py
//! and fee_policy.py. Every batch reads its own committed parent.
use super::{BlockPolicy, POLICY_KEY, StateView, VmValue, read};
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::json;
use xian_vm_core::{
    XIAN_VM_EXECUTION_REVISION, XIAN_VM_MAX_TRANSACTION_CHI, XIAN_VM_SET_CODEC,
    XIAN_VM_SUPPORTED_BYTECODE_VERSIONS, XIAN_VM_SUPPORTED_GAS_SCHEDULES,
    validator::{encode_stored_value, policy_version},
};

const EXECUTION: &str = "__execution_policy";
const MINIMUMS: &str = "__chi_minimums";

fn record<T: DeserializeOwned>(view: &StateView, key: &str) -> Result<T> {
    let value = read(view, key)?.with_context(|| format!("missing {key}"))?;
    decode_record(&value, key)
}

fn decode_record<T: DeserializeOwned>(value: &VmValue, key: &str) -> Result<T> {
    // serde also decodes a struct from an array of positional values.
    ensure!(
        matches!(value, VmValue::Dict(_)),
        "expected {key} dictionary"
    );
    serde_json::from_slice(&encode_stored_value(value).map_err(|e| anyhow::anyhow!("{e}"))?)
        .with_context(|| format!("invalid {key}"))
}

pub(crate) fn policy(view: &StateView) -> Result<BlockPolicy> {
    let paid = Limits::read(view)?.paid;
    let ([gas], [bytecode]) = (
        XIAN_VM_SUPPORTED_GAS_SCHEDULES,
        XIAN_VM_SUPPORTED_BYTECODE_VERSIONS,
    ) else {
        bail!("ambiguous execution profile")
    };
    let expected = json!({
        "execution_revision": XIAN_VM_EXECUTION_REVISION,
        "gas_schedule": gas,
        "bytecode_version": bytecode,
        "set_codec": XIAN_VM_SET_CODEC,
        "compiler_admission_revision": xian_compiler_core::XIAN_VM_V2_ADMISSION_REVISION,
        "tx_admission_revision": xian_fastpath_core::ADMISSION_REVISION,
        "account_authorization_revision": "xian-account-authorization-3"
    });
    ensure!(
        record::<serde_json::Value>(view, EXECUTION)? == expected,
        "incompatible execution policy"
    );
    for key in ["__runtime_features.zk", "__runtime_features.matrict"] {
        ensure!(
            matches!(read(view, key)?, None | Some(VmValue::Bool(false))),
            "unsupported feature {key}"
        );
    }
    Ok(BlockPolicy {
        meter_execution: true,
        charge_fees: paid,
        distribute_fee_rewards: paid,
        zk_enabled_without_state: false,
        protected_keys: vec![EXECUTION.into(), MINIMUMS.into()],
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Fees {
    tx_fee_mode: String,
    max_tx_chi: u64,
    max_block_chi: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Minimums {
    min_tx_chi: u64,
    bytes_per_chi: u64,
}

#[derive(Deserialize)]
pub(super) struct RegistryPolicy {
    pub version: u64,
    pub transition_chi: u64,
    #[serde(default)]
    pub enrollment_open: bool,
}

impl RegistryPolicy {
    pub fn read(view: &StateView) -> Result<Option<Self>> {
        let Some(value) = read(view, POLICY_KEY)? else {
            return Ok(None);
        };
        // The VM defines the exact allowed fields and types for each version.
        policy_version(&value).context("invalid account registry policy")?;
        decode_record(&value, POLICY_KEY).map(Some)
    }
}

pub(super) struct Limits {
    pub registry: Option<RegistryPolicy>,
    paid: bool,
    pub tx: u64,
    pub block: u64,
    minimums: Minimums,
}

impl Limits {
    pub fn read(view: &StateView) -> Result<Self> {
        ensure!(
            view.overlay()
                .lock()
                .map_err(|_| anyhow::anyhow!("poisoned overlay"))?
                .items("")
                .next()
                .is_none(),
            "admission requires a committed parent"
        );
        let fees: Fees = record(view, "__fee_policy")?;
        let minimums: Minimums = record(view, MINIMUMS)?;
        ensure!(
            fees.max_tx_chi <= XIAN_VM_MAX_TRANSACTION_CHI,
            "transaction cap exceeds VM ceiling"
        );
        ensure!(
            (fees.max_tx_chi..=10_000_000).contains(&fees.max_block_chi),
            "invalid block cap"
        );
        ensure!(
            (1..=fees.max_tx_chi).contains(&minimums.min_tx_chi),
            "invalid transaction minimum"
        );
        ensure!(
            (1..=8 * 1024 * 1024).contains(&minimums.bytes_per_chi),
            "invalid bytes per chi"
        );
        let registry = RegistryPolicy::read(view)?;
        ensure!(
            registry
                .as_ref()
                .is_none_or(|p| p.transition_chi <= fees.max_tx_chi),
            "registry transition exceeds the transaction chi cap"
        );
        Ok(Self {
            registry,
            paid: match fees.tx_fee_mode.as_str() {
                "paid_metered" => true,
                "free_metered" => false,
                _ => bail!("expected a metered chain policy"),
            },
            tx: fees.max_tx_chi,
            block: fees.max_block_chi,
            minimums,
        })
    }

    pub fn minimum(&self, len: usize) -> u64 {
        self.minimums
            .min_tx_chi
            .max((len as u64).div_ceil(self.minimums.bytes_per_chi))
    }
}

//! Compatibility checks for the same rooted records as execution_policy.py
//! and fee_policy.py. Every batch reads its own committed parent.
use super::{BlockPolicy, POLICY_KEY, StateView, VmValue, read};
use crate::matrict;
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::json;
use xian_vm_core::{
    XIAN_VM_EXECUTION_REVISION, XIAN_VM_MAX_TRANSACTION_CHI, XIAN_VM_SET_CODEC,
    XIAN_VM_SUPPORTED_BYTECODE_VERSIONS, XIAN_VM_SUPPORTED_GAS_SCHEDULES,
    validator::{encode_stored_value, policy_version},
};

pub(crate) const EXECUTION: &str = "__execution_policy";
pub(crate) const FEES: &str = "__fee_policy";
pub(crate) const MINIMUMS: &str = "__chi_minimums";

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

pub(crate) fn expected_execution() -> Result<serde_json::Value> {
    let ([gas], [bytecode]) = (
        XIAN_VM_SUPPORTED_GAS_SCHEDULES,
        XIAN_VM_SUPPORTED_BYTECODE_VERSIONS,
    ) else {
        bail!("ambiguous execution profile")
    };
    Ok(json!({
        "execution_revision": XIAN_VM_EXECUTION_REVISION,
        "gas_schedule": gas,
        "bytecode_version": bytecode,
        "set_codec": XIAN_VM_SET_CODEC,
        "compiler_admission_revision": xian_compiler_core::XIAN_VM_V2_ADMISSION_REVISION,
        "tx_admission_revision": xian_fastpath_core::ADMISSION_REVISION,
        "account_authorization_revision": "xian-account-authorization-3"
    }))
}

pub(crate) fn staged_policy(view: &StateView) -> Result<()> {
    Limits::from_state(|key| read(view, key))?;
    check_execution(view)
}

pub(crate) fn validate_execution(view: &StateView) -> Result<()> {
    ensure!(
        record::<serde_json::Value>(view, EXECUTION)? == expected_execution()?,
        "incompatible execution policy"
    );
    Ok(())
}

fn check_execution(view: &StateView) -> Result<()> {
    validate_execution(view)?;
    ensure!(
        matches!(
            read(view, "__runtime_features.zk")?,
            None | Some(VmValue::Bool(false))
        ),
        "unsupported feature __runtime_features.zk"
    );
    Ok(())
}

pub(crate) fn policy(view: &StateView) -> Result<BlockPolicy> {
    let paid = Limits::read(view)?.paid;
    check_execution(view)?;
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
pub(crate) struct Fees {
    tx_fee_mode: String,
    max_tx_chi: u64,
    max_block_chi: u64,
}

impl Fees {
    pub(crate) fn parse(value: &VmValue) -> Result<Self> {
        let fees: Self = decode_record(value, FEES)?;
        ensure!(
            (1..=XIAN_VM_MAX_TRANSACTION_CHI).contains(&fees.max_tx_chi),
            "invalid transaction cap"
        );
        ensure!(
            (fees.max_tx_chi..=10_000_000).contains(&fees.max_block_chi),
            "invalid block cap"
        );
        ensure!(
            matches!(fees.tx_fee_mode.as_str(), "paid_metered" | "free_metered"),
            "expected a metered chain policy"
        );
        Ok(fees)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Minimums {
    min_tx_chi: u64,
    bytes_per_chi: u64,
}

impl Minimums {
    pub(crate) fn parse(value: &VmValue) -> Result<Self> {
        let minimums: Self = decode_record(value, MINIMUMS)?;
        ensure!(
            (1..=XIAN_VM_MAX_TRANSACTION_CHI).contains(&minimums.min_tx_chi),
            "invalid transaction minimum"
        );
        ensure!(
            (1..=8 * 1024 * 1024).contains(&minimums.bytes_per_chi),
            "invalid bytes per chi"
        );
        Ok(minimums)
    }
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
        read(view, POLICY_KEY)?
            .as_ref()
            .map(Self::parse)
            .transpose()
    }

    fn parse(value: &VmValue) -> Result<Self> {
        // The VM defines the exact allowed fields and types for each version.
        policy_version(value).context("invalid account registry policy")?;
        decode_record(value, POLICY_KEY)
    }
}

pub(crate) struct Limits {
    pub(super) registry: Option<RegistryPolicy>,
    pub(super) paid: bool,
    pub tx: u64,
    pub block: u64,
    minimums: Minimums,
}

impl Limits {
    pub(crate) fn registry_version(&self) -> Option<u64> {
        self.registry.as_ref().map(|p| p.version)
    }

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
        Self::from_state(|key| read(view, key))
    }

    /// Check related records together, after resolving any governed changes.
    pub(crate) fn from_state(get: impl Fn(&str) -> Result<Option<VmValue>>) -> Result<Self> {
        let (fees, minimums) = Self::fee_limits(&get)?;
        let registry = get(POLICY_KEY)?
            .as_ref()
            .map(RegistryPolicy::parse)
            .transpose()?;
        ensure!(
            registry
                .as_ref()
                .is_none_or(|p| p.transition_chi <= fees.max_tx_chi),
            "registry transition exceeds the transaction chi cap"
        );
        let limits = Self {
            registry,
            paid: fees.tx_fee_mode == "paid_metered",
            tx: fees.max_tx_chi,
            block: fees.max_block_chi,
            minimums,
        };
        if matrict::enabled(get(matrict::FLAG)?)? {
            limits.require_pool_policy()?;
        }
        Ok(limits)
    }

    fn fee_limits(get: &impl Fn(&str) -> Result<Option<VmValue>>) -> Result<(Fees, Minimums)> {
        let fees = Fees::parse(&get(FEES)?.context("missing fee policy")?)?;
        let minimums = Minimums::parse(&get(MINIMUMS)?.context("missing chi minimums")?)?;
        ensure!(
            minimums.min_tx_chi <= fees.max_tx_chi,
            "invalid transaction minimum"
        );
        Ok((fees, minimums))
    }

    fn require_pool_policy(&self) -> Result<()> {
        ensure!(
            self.paid && self.registry_version() == Some(2),
            "native pool requires paid metering and strict accounts"
        );
        Ok(())
    }

    pub fn minimum(&self, len: usize) -> u64 {
        self.minimums
            .min_tx_chi
            .max((len as u64).div_ceil(self.minimums.bytes_per_chi))
    }
}

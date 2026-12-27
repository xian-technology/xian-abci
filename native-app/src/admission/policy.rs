//! Compatibility checks for the same rooted records as execution_policy.py
//! and fee_policy.py. Every batch reads its own committed parent.
use super::{BlockPolicy, POLICY_KEY, StateView, VmValue, read};
use crate::matrict;
use crate::protocol;
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, de::DeserializeOwned};
use xian_vm_core::{
    XIAN_VM_MAX_TRANSACTION_CHI,
    protocols::EXECUTION_POLICY_KEY,
    validator::{CHI_MINIMUMS_KEY, ChiMinimums, encode_stored_value, policy_version},
};

pub(crate) const EXECUTION: &str = EXECUTION_POLICY_KEY;
pub(crate) const FEES: &str = "__fee_policy";
pub(crate) const MINIMUMS: &str = CHI_MINIMUMS_KEY;

fn decode_record<T: DeserializeOwned>(value: &VmValue, key: &str) -> Result<T> {
    // serde also decodes a struct from an array of positional values.
    ensure!(
        matches!(value, VmValue::Dict(_)),
        "expected {key} dictionary"
    );
    serde_json::from_slice(&encode_stored_value(value).map_err(|e| anyhow::anyhow!("{e}"))?)
        .with_context(|| format!("invalid {key}"))
}

/// A new chain's staged policies: limits, features and a one-entry
/// schedule this build implements.
pub(crate) fn staged_policy(view: &StateView) -> Result<()> {
    Limits::from_state(|key| read(view, key))?;
    check_features(view)?;
    Ok(protocol::committed(view)?.check_genesis(false)?)
}

fn check_features(view: &StateView) -> Result<()> {
    ensure!(
        matches!(
            read(view, "__runtime_features.zk")?,
            None | Some(VmValue::Bool(false))
        ),
        "unsupported feature __runtime_features.zk"
    );
    Ok(())
}

/// The policy of block `height` on the committed parent in `view`: its
/// protocol's rules, or a protocol stop when this build lacks them.
pub(crate) fn policy(view: &StateView, height: u64) -> Result<BlockPolicy> {
    let paid = Limits::read(view)?.paid;
    check_features(view)?;
    let protocol = protocol::protocol_for(&protocol::committed(view)?, height)?;
    Ok(BlockPolicy {
        meter_execution: true,
        charge_fees: paid,
        distribute_fee_rewards: paid,
        protected_keys: vec![EXECUTION.into(), MINIMUMS.into()],
        rules: &protocol.rules,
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
pub(crate) struct RegistryPolicy {
    pub version: u64,
    pub transition_chi: u64,
    // None on a strict network whose genesis has no enrollment at all.
    pub enrollment_open: Option<bool>,
}

impl RegistryPolicy {
    pub fn read(view: &StateView) -> Result<Option<Self>> {
        read(view, POLICY_KEY)?
            .as_ref()
            .map(Self::parse)
            .transpose()
    }

    pub fn parse(value: &VmValue) -> Result<Self> {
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
    pub minimums: ChiMinimums,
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

    fn fee_limits(get: &impl Fn(&str) -> Result<Option<VmValue>>) -> Result<(Fees, ChiMinimums)> {
        let fees = Fees::parse(&get(FEES)?.context("missing fee policy")?)?;
        let minimums = ChiMinimums::parse(&get(MINIMUMS)?.context("missing chi minimums")?)
            .map_err(anyhow::Error::msg)?;
        minimums
            .check_cap(fees.max_tx_chi)
            .map_err(anyhow::Error::msg)?;
        Ok((fees, minimums))
    }

    fn require_pool_policy(&self) -> Result<()> {
        ensure!(
            self.paid && self.registry_version() == Some(2),
            "native pool requires paid metering and strict accounts"
        );
        // An old Ed25519 key must not be able to reach the pool, not even once.
        ensure!(
            self.registry
                .as_ref()
                .is_none_or(|p| p.enrollment_open.is_none()),
            "native pool requires strict accounts without enrollment"
        );
        Ok(())
    }
}

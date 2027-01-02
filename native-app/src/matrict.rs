//! Identity shared by genesis, the committed pool and its query API.
use anyhow::{Result, bail};
use xian_vm_core::VmValue;

pub(crate) const SINGLE_PROOF_FEES: &str = "con_native_shielded_pool.single_proof_fees_v2";
pub(crate) const PRIVATE_FEES: &str = "con_native_shielded_pool.private_fees_v1";
pub(crate) const FLAG: &str = "__runtime_features.matrict";
pub(crate) const ID: &str = "__matrict_pool_id";
pub(crate) const POOL: &str = "con_native_shielded_pool";
pub(crate) const SUITE: &str = "xian-matrict-n50-v1";

pub(crate) fn enabled(flag: Option<VmValue>) -> Result<bool> {
    match flag {
        Some(VmValue::Bool(value)) => Ok(value),
        None => Ok(false),
        _ => bail!("invalid native pool feature flag"),
    }
}

pub(crate) const BALANCE: &str = "currency.balances:con_native_shielded_pool";
pub(crate) const APPROVALS: &str = "currency.approvals:con_native_shielded_pool:";

pub(crate) fn field(key: &str) -> Option<&str> {
    key.strip_prefix(POOL)?.strip_prefix('.')
}

pub(crate) fn protected(key: &str) -> bool {
    matches!(key, FLAG | ID | BALANCE) || field(key).is_some() || key.starts_with(APPROVALS)
}

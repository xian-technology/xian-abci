use super::{Batch, Failure};
use serde_json::{Value, json};
use sha3::{Digest, Sha3_256};
use xian_vm_core::validator::{Stop, private_fee_admission};

pub(super) fn matches(raw: &[u8]) -> bool {
    raw.starts_with(b"XPF1") || raw.starts_with(b"XPF2")
}

impl Batch<'_> {
    pub(super) fn private_frame(&self, raw: &[u8]) -> Result<(Value, Vec<String>), Failure> {
        if !self.limits.paid || self.limits.registry_version() != Some(2) {
            return Err(Failure::decode(
                "Private fees require strict accounts and paid metering",
            ));
        }
        let plan = private_fee_admission(self.view, self.chain_id, raw)
            .map_err(|Stop::Fault(reason)| Failure::Host(anyhow::Error::msg(reason)))?
            .ok_or_else(|| Failure::decode("invalid or unavailable private fee spend"))?;
        if plan
            .claims
            .iter()
            .any(|key| self.private_claims.contains(key))
        {
            return Err(Failure::decode("Conflicting private fee spends"));
        }
        let slot = format!(
            "private-fee/{}",
            hex::encode(Sha3_256::digest(&raw[465..497]))
        );
        let document = json!({
            "metadata":{"private_fee_v1":hex::encode(Sha3_256::digest(raw))},
            "payload":{"sender":slot,"nonce":0,"chi_supplied":plan.chi,"chain_id":self.chain_id,
            "contract":crate::matrict::POOL,"function":plan.operation,"kwargs":{}}
        });
        Ok((document, plan.claims))
    }
}

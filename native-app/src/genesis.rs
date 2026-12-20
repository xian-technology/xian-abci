//! Replay starts at a root already approved by InitChain. The seed marker
//! prevents accidental use of an ordinary validator home.
use std::{fs, path::Path};

use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use time::{OffsetDateTime, format_description::well_known::Rfc3339};

use crate::store::Marker;
use crate::wire::{ConsensusParams, RequestInitChain, ValidatorUpdate, public_key};

#[derive(Deserialize)]
pub struct Genesis {
    pub chain_id: String,
    genesis_time: String,
    abci_genesis: InitialState,
}

#[derive(Deserialize)]
struct InitialState {
    hash: String,
    #[serde(default, rename = "genesis", deserialize_with = "strict_genesis")]
    strict_accounts: bool,
}

// InitChain already validated the seed. Keep just the policy floor across
// restarts, where the parent root no longer equals the genesis root.
fn strict_genesis<'de, D: serde::Deserializer<'de>>(input: D) -> Result<bool, D::Error> {
    #[derive(Deserialize)]
    struct Entry {
        key: String,
        value: serde_json::Value,
    }
    // A genesis with many balances should not require a second in-memory
    // copy of the complete state just to read one entry.
    struct Policy;
    impl<'de> serde::de::Visitor<'de> for Policy {
        type Value = bool;

        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("a list of genesis entries")
        }

        fn visit_seq<A: serde::de::SeqAccess<'de>>(self, mut seq: A) -> Result<bool, A::Error> {
            let mut strict = false;
            while let Some(entry) = seq.next_element::<Entry>()? {
                if entry.key == xian_vm_core::validator::POLICY_KEY {
                    strict = entry.value["version"] == 2;
                }
            }
            Ok(strict)
        }
    }
    input.deserialize_seq(Policy)
}

impl Genesis {
    pub fn read(home: &Path) -> Result<Self> {
        let marker = fs::read_to_string(home.join("replay-seed"))
            .context("expected a disposable home created by seed.py")?;
        ensure!(
            !home.join("config/state-patches").try_exists()?,
            "state patches are unsupported"
        );
        let bytes = fs::read(home.join("config/genesis.json"))?;
        ensure!(
            marker == hex::encode(Sha256::digest(&bytes)),
            "replay genesis changed"
        );
        Ok(serde_json::from_slice(&bytes)?)
    }

    pub fn check(&self, parent: &Marker, strict: bool) -> Result<()> {
        ensure!(
            !self.abci_genesis.strict_accounts || strict,
            "strict account registry cannot return to legacy authorization"
        );
        if parent.checkpoint.height == 0 {
            let time = OffsetDateTime::parse(&self.genesis_time, &Rfc3339)?;
            ensure!(
                time.unix_timestamp_nanos() == i128::from(parent.nanos),
                "wrong genesis time"
            );
            ensure!(
                hex::decode(&self.abci_genesis.hash)? == parent.checkpoint.app_hash,
                "wrong genesis root"
            );
        }
        Ok(())
    }
}

pub fn timestamp(time: Option<prost_types::Timestamp>) -> Result<i64> {
    let time = time.context("missing block time")?;
    ensure!(
        (0..1_000_000_000).contains(&time.nanos),
        "invalid timestamp"
    );
    let nanos = i128::from(time.seconds) * 1_000_000_000 + i128::from(time.nanos);
    Ok(nanos.try_into()?)
}

pub fn validate_request(
    request: &RequestInitChain,
    chain_id: &str,
    parent: &Marker,
    validators: &[ValidatorUpdate],
    params: &ConsensusParams,
) -> Result<()> {
    ensure!(
        parent.checkpoint.height == 0 && request.initial_height == 1,
        "wrong initial height"
    );
    ensure!(request.chain_id == chain_id, "wrong chain ID");
    ensure!(
        timestamp(request.time)? == i64::try_from(parent.nanos)?,
        "wrong InitChain time"
    );
    let declared = request
        .consensus_params
        .as_ref()
        .context("missing consensus parameters")?;
    if declared.evidence.is_some() {
        ensure!(
            declared.evidence == params.evidence,
            "wrong evidence parameters"
        );
    }
    let first = validators
        .first()
        .and_then(|v| v.pub_key.as_ref())
        .and_then(|k| k.sum.as_ref())
        .context("missing genesis key")?;
    let suite = match first {
        public_key::Sum::Ed25519(_) => "ed25519",
        public_key::Sum::Mldsa65(_) => "ml_dsa_65",
    };
    let names = &declared
        .validator
        .as_ref()
        .context("missing validator parameters")?
        .pub_key_types;
    ensure!(names == &[suite], "wrong validator key type");
    // Match in either order. The state-derived set is unique.
    ensure!(
        validators.len() == request.validators.len()
            && validators.iter().all(|v| request.validators.contains(v)),
        "wrong genesis validators"
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::wire::{Checkpoint, PublicKey, ValidatorParams};
    use prost_types::Timestamp;
    use tempfile::tempdir;

    #[test]
    fn only_a_strict_registry_sets_the_genesis_requirement() {
        for entries in [
            serde_json::json!([]),
            serde_json::json!([
                {"key":"_accounts.policy","value":{"version":1,"enrollment_open":true,"transition_chi":500}},
                {"key":"other.policy","value":{"version":2}}
            ]),
        ] {
            let state: InitialState = serde_json::from_value(serde_json::json!({
                "hash":"01", "genesis":entries
            }))
            .unwrap();
            assert!(!state.strict_accounts);
        }
    }

    #[test]
    fn strict_genesis_stays_strict_on_reopen() {
        let marker = Marker {
            checkpoint: Checkpoint {
                height: 7,
                app_hash: vec![1],
            },
            nanos: 1,
            block_id: vec![],
        };
        let genesis: Genesis = serde_json::from_str(
            r#"{
            "chain_id":"local","genesis_time":"1970-01-01T00:00:00Z",
            "abci_genesis":{"hash":"01","genesis":[
                {"key":"currency.balances:alice","value":42},
                {"key":"_accounts.policy","value":{"version":2,"transition_chi":4096}}
            ]}
        }"#,
        )
        .unwrap();
        genesis.check(&marker, true).unwrap();
        assert!(genesis.check(&marker, false).is_err());
    }

    #[test]
    fn only_a_matching_seed_with_an_approved_root_can_start() {
        let home = tempdir().unwrap();
        let path = home.path();
        let data = br#"{"chain_id":"local","genesis_time":"1970-01-01T00:00:00.000000001Z","abci_genesis":{"hash":"a1"}}"#;
        fs::create_dir(path.join("config")).unwrap();
        fs::write(path.join("config/genesis.json"), data).unwrap();
        assert!(Genesis::read(path).is_err());
        fs::write(path.join("replay-seed"), hex::encode(Sha256::digest(data))).unwrap();
        let genesis = Genesis::read(path).unwrap();
        let mut marker = Marker {
            checkpoint: Checkpoint {
                height: 0,
                app_hash: vec![0xa1],
            },
            nanos: 1,
            block_id: vec![],
        };
        genesis.check(&marker, false).unwrap();
        marker.nanos = 2;
        assert!(genesis.check(&marker, false).is_err());
        marker.nanos = 1;
        marker.checkpoint.app_hash[0] = 0xff;
        assert!(genesis.check(&marker, false).is_err());
        fs::write(path.join("replay-seed"), "wrong").unwrap();
        assert!(Genesis::read(path).is_err());
    }

    #[test]
    fn reject_missing_noncanonical_or_out_of_range_times() {
        assert!(timestamp(None).is_err());
        assert_eq!(timestamp(Some(Timestamp::default())).unwrap(), 0);
        for (seconds, nanos) in [(0, -1), (1, 1_000_000_000), (i64::MAX, 0)] {
            assert!(timestamp(Some(Timestamp { seconds, nanos })).is_err());
        }
        assert_eq!(
            timestamp(Some(Timestamp {
                seconds: 1,
                nanos: 999_999_999
            }))
            .unwrap(),
            1_999_999_999
        );
    }

    #[test]
    fn init_rechecks_the_exact_membership_independent_of_order() {
        let validators = [1, 2].map(|i| ValidatorUpdate {
            pub_key: Some(PublicKey {
                sum: Some(public_key::Sum::Ed25519(vec![i; 32])),
            }),
            power: 5,
        });
        let mut req = RequestInitChain {
            chain_id: "test".into(),
            time: Some(Timestamp {
                seconds: 0,
                nanos: 1,
            }),
            initial_height: 1,
            validators: validators.to_vec(),
            consensus_params: Some(ConsensusParams {
                validator: Some(ValidatorParams {
                    pub_key_types: vec!["ed25519".into()],
                }),
                ..Default::default()
            }),
        };
        let parent = Marker {
            checkpoint: Checkpoint::default(),
            nanos: 1,
            block_id: vec![],
        };
        let check = |req: &RequestInitChain| {
            validate_request(
                req,
                "test",
                &parent,
                &validators,
                &ConsensusParams::default(),
            )
        };
        req.validators.reverse();
        check(&req).unwrap();
        req.validators[0] = req.validators[1].clone();
        assert!(check(&req).is_err());
        req.validators = validators.to_vec();
        req.validators[0].power += 1;
        assert!(check(&req).is_err());
        req.validators = validators.to_vec();
        req.initial_height = 2;
        assert!(check(&req).is_err());
        req.initial_height = 1;
        req.time = None;
        assert!(check(&req).is_err());
    }
}

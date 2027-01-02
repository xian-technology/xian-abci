//! A private replay home pins its own genesis file. An empty store only
//! becomes usable after InitChain verifies the staged state and request.
use std::{fs, os::unix::fs::DirBuilderExt, path::Path};

mod declared;
mod policy;
mod rows;

use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use time::{OffsetDateTime, format_description::well_known::Rfc3339};

use crate::matrict::{FLAG, ID, PRIVATE_FEES, SINGLE_PROOF_FEES};
use crate::store::{Marker, Store};
use crate::system;
use crate::wire::{
    Checkpoint, ConsensusParams, RequestInitChain, ResponseInitChain, ValidatorUpdate,
};
use xian_vm_core::{
    protocols::{EXECUTION_POLICY_KEY, Schedule},
    validator::{StateView, decode_stored_value, parse_wire_json},
};

/// Prepare a new private home without committing any application state.
/// Write the identity marker last so an interrupted setup cannot be opened.
pub fn create(source: &Path, home: &Path) -> Result<()> {
    prepare(source, home, Store::create)
}

/// A snapshot installs its own data.mdb. Leave the destination absent so
/// startup fails until the certified installation has completed.
pub fn prepare_snapshot(source: &Path, home: &Path) -> Result<()> {
    prepare(source, home, |_| Ok(()))
}

pub fn check_home(home: &Path) -> Result<()> {
    Genesis::read(home).map(drop)
}

fn prepare(source: &Path, home: &Path, initialize: impl FnOnce(&Path) -> Result<()>) -> Result<()> {
    let bytes = fs::read(source)?;
    let _: Genesis = serde_json::from_slice(&bytes)?;
    create_directories(home)?;
    fs::write(home.join("config/genesis.json"), &bytes)?;
    initialize(&home.join("xian/lmdb"))?;
    fs::write(
        home.join("replay-seed"),
        hex::encode(Sha256::digest(&bytes)),
    )?;
    Ok(())
}

fn create_directories(home: &Path) -> Result<()> {
    fs::create_dir_all(home.parent().context("missing parent directory")?)?;
    fs::DirBuilder::new().mode(0o700).create(home)?;
    fs::create_dir(home.join("config"))?;
    Ok(())
}

#[derive(Deserialize)]
pub struct Genesis {
    pub chain_id: String,
    genesis_time: String,
    abci_genesis: InitialState,
    #[serde(skip)]
    source: Vec<u8>,
}

#[derive(Deserialize)]
struct InitialState {
    hash: String,
    #[serde(default, rename = "genesis", deserialize_with = "profile")]
    profile: Profile,
}

#[derive(Default)]
struct Profile {
    flag: serde_json::Value,
    pool_id: serde_json::Value,
    private_fees: serde_json::Value,
    single_proof_fees: serde_json::Value,
    strict_accounts: bool,
    /// The declared schedule exactly as written; key order is significant.
    schedule: Option<Box<serde_json::value::RawValue>>,
}

// Keep the policy floor across restarts after the root has advanced.
fn profile<'de, D: serde::Deserializer<'de>>(input: D) -> Result<Profile, D::Error> {
    #[derive(Deserialize)]
    struct Entry {
        key: String,
        value: Box<serde_json::value::RawValue>,
    }
    // A genesis with many balances should not require a second in-memory
    // copy of the complete state just to read three entries.
    struct Policy;
    impl<'de> serde::de::Visitor<'de> for Policy {
        type Value = Profile;

        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("a list of genesis entries")
        }

        fn visit_seq<A: serde::de::SeqAccess<'de>>(self, mut seq: A) -> Result<Profile, A::Error> {
            let mut profile = Profile::default();
            let value = |entry: &Entry| {
                serde_json::from_str::<serde_json::Value>(entry.value.get())
                    .map_err(serde::de::Error::custom)
            };
            while let Some(entry) = seq.next_element::<Entry>()? {
                match entry.key.as_str() {
                    xian_vm_core::validator::POLICY_KEY => {
                        profile.strict_accounts = value(&entry)?["version"] == 2
                    }
                    FLAG => profile.flag = value(&entry)?,
                    SINGLE_PROOF_FEES => profile.single_proof_fees = value(&entry)?,
                    PRIVATE_FEES => profile.private_fees = value(&entry)?,
                    ID => profile.pool_id = value(&entry)?,
                    EXECUTION_POLICY_KEY => profile.schedule = Some(entry.value),
                    _ => {}
                }
            }
            Ok(profile)
        }
    }
    input.deserialize_seq(Policy)
}

impl Genesis {
    pub fn strict_accounts(&self) -> bool {
        self.abci_genesis.profile.strict_accounts
    }

    /// The schedule the genesis file declares, read from its raw text.
    pub fn schedule(&self) -> Result<Option<Schedule>> {
        let Some(raw) = &self.abci_genesis.profile.schedule else {
            return Ok(None);
        };
        let value = decode_stored_value(raw.get().as_bytes())
            .map_err(|error| anyhow::anyhow!("invalid genesis execution schedule: {error}"))?;
        Ok(Some(Schedule::from_value(&value)?))
    }

    // Match persisted_profile on every reopen. An absent flag is distinct
    // from an explicit false, including after the genesis root has advanced.
    pub fn check_identity(&self, view: &StateView) -> Result<()> {
        let profile = &self.abci_genesis.profile;
        for (key, value) in [
            (FLAG, &profile.flag),
            (ID, &profile.pool_id),
            (PRIVATE_FEES, &profile.private_fees),
            (SINGLE_PROOF_FEES, &profile.single_proof_fees),
        ] {
            ensure!(
                system::get(view, key)? == policy::decoded(value)?,
                "committed native XIAN pool identity differs from genesis"
            );
        }
        Ok(())
    }

    pub fn read(home: &Path) -> Result<Self> {
        let marker = fs::read_to_string(home.join("replay-seed"))
            .context("expected a disposable replay home")?;
        let bytes = fs::read(home.join("config/genesis.json"))?;
        ensure!(
            marker == hex::encode(Sha256::digest(&bytes)),
            "replay genesis changed"
        );
        let mut genesis: Self = serde_json::from_slice(&bytes)?;
        ensure!(!genesis.chain_id.is_empty(), "missing genesis chain ID");
        genesis.source = bytes;
        Ok(genesis)
    }

    pub fn check(&mut self, parent: &Marker, strict: bool) -> Result<()> {
        self.source = Vec::new();
        ensure!(
            !self.strict_accounts() || strict,
            "strict account registry cannot return to legacy authorization"
        );
        if parent.checkpoint.height == 0 {
            ensure!(
                nanos(&self.genesis_time)? == parent.nanos,
                "wrong genesis time"
            );
            ensure!(
                hex::decode(&self.abci_genesis.hash)? == parent.checkpoint.app_hash,
                "wrong genesis root"
            );
        }
        Ok(())
    }

    fn marker(&self) -> Result<Marker> {
        let app_hash = hex::decode(&self.abci_genesis.hash)?;
        ensure!(app_hash.len() == 32, "invalid genesis application hash");
        Ok(Marker {
            checkpoint: Checkpoint {
                height: 0,
                app_hash,
            },
            nanos: nanos(&self.genesis_time)?,
            block_id: Vec::new(),
        })
    }

    pub fn initialize(
        &mut self,
        store: &mut Store,
        request: &RequestInitChain,
    ) -> Result<ResponseInitChain> {
        let view = store.view();
        if store.initialized() {
            return self.response(request, store.committed(), &view, None);
        }

        let marker = self.marker()?;
        let document = stage(&self.source, &view, self.schedule()?.as_ref())?;
        let reply = self.response(request, &marker, &view, Some(&document))?;
        drop(document);
        store.initialize(view, marker)?;
        self.source = Vec::new();
        Ok(reply)
    }

    fn response(
        &self,
        request: &RequestInitChain,
        parent: &Marker,
        view: &StateView,
        document: Option<&serde_json::Value>,
    ) -> Result<ResponseInitChain> {
        ensure!(
            parent.checkpoint.height == 0,
            "InitChain is only valid before the first block"
        );
        let validators = system::genesis_validators(view)?;
        let params = system::consensus_params(
            view,
            parent.checkpoint.height.try_into()?,
            parent.nanos.try_into()?,
        )?;
        if let Some(document) = document {
            declared::validate(document, &validators, &params, view)?;
        }
        validate_request(request, &self.chain_id, parent, &validators, &params)?;
        Ok(ResponseInitChain {
            validators,
            app_hash: parent.checkpoint.app_hash.clone(),
            consensus_params: Some(params),
        })
    }
}

fn stage(
    source: &[u8],
    view: &StateView,
    schedule: Option<&Schedule>,
) -> Result<serde_json::Value> {
    #[derive(Deserialize)]
    struct File<'a> {
        #[serde(borrow)]
        abci_genesis: &'a serde_json::value::RawValue,
    }
    // Validate the V2 wire grammar before serde can coerce numeric tokens.
    parse_wire_json(source).map_err(|error| anyhow::anyhow!("{error}"))?;
    let document: serde_json::Value = serde_json::from_slice(source)?;
    check_heights(&document)?;
    let block = &document["abci_genesis"];
    let file: File = serde_json::from_slice(source)?;
    rows::stage(file.abci_genesis.get().as_bytes(), view)?;
    policy::validate(block, view, schedule)?;
    Ok(document)
}

fn check_heights(document: &serde_json::Value) -> Result<()> {
    // Match the Malachite genesis reader. Consensus starts at one, while
    // the application must not contain a positive-height checkpoint.
    if let Some(value) = document.get("initial_height") {
        let height = value.as_i64().or_else(|| value.as_str()?.parse().ok());
        ensure!(matches!(height, Some(0 | 1)), "invalid initial height");
    }
    if let Some(number) = document["abci_genesis"].get("number") {
        ensure!(
            number == 0 || number == "0",
            "expected fresh genesis at application height zero"
        );
    }
    Ok(())
}

fn nanos(value: &str) -> Result<u64> {
    let time = OffsetDateTime::parse(value, &Rfc3339)?;
    let ns = i64::try_from(time.unix_timestamp_nanos())?;
    Ok(ns.try_into()?)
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
    let suite = declared::suite(validators)?;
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
    use crate::wire::{Checkpoint, PublicKey, ValidatorParams, public_key};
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
            assert!(!state.profile.strict_accounts);
        }
    }

    #[test]
    fn reopening_preserves_the_exact_pool_flag_and_id() {
        use crate::system::{tests::fixture, write};
        use serde_json::json;
        use xian_vm_core::VmValue as V;

        let id = "ad".repeat(32);
        for (rows, flag, pool_id) in [
            (json!([]), V::None, V::None),
            (json!([{"key":FLAG,"value":false}]), V::Bool(false), V::None),
            (
                json!([{"key":FLAG,"value":true},{"key":ID,"value":id}]),
                V::Bool(true),
                V::String(id),
            ),
        ] {
            let genesis: Genesis = serde_json::from_value(json!({
                "chain_id":"local", "genesis_time":"1970-01-01T00:00:00Z",
                "abci_genesis":{"hash":"01","genesis":rows}
            }))
            .unwrap();
            let view = fixture();
            write(&view, FLAG, flag.clone()).unwrap();
            write(&view, ID, pool_id).unwrap();
            genesis.check_identity(&view).unwrap();
            let other = if flag == V::None {
                V::Bool(false)
            } else {
                V::None
            };
            write(&view, FLAG, other).unwrap();
            assert!(genesis.check_identity(&view).is_err());
            write(&view, FLAG, flag).unwrap();
            write(&view, ID, V::String("ea".repeat(32))).unwrap();
            assert!(genesis.check_identity(&view).is_err());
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
        let mut genesis: Genesis = serde_json::from_str(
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
        let mut genesis = Genesis::read(path).unwrap();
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

#[cfg(test)]
mod fresh_tests {
    use super::*;
    use crate::{Replica, Request};
    use serde_json::json;
    use tempfile::tempdir;

    #[test]
    fn new_home_is_private_exclusive_and_cannot_process_blocks_early() -> Result<()> {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempdir()?;
        let source = dir.path().join("genesis.json");
        let home = dir.path().join("copies/trial");
        let data = json!({
            "chain_id":"local",
            "genesis_time":"1970-01-01T00:00:00.000000001Z",
            "abci_genesis":{"hash":"01".repeat(32),"genesis":[]}
        });
        fs::write(&source, data.to_string())?;
        create(&source, &home)?;
        assert_eq!(fs::metadata(&home)?.permissions().mode() & 0o777, 0o700);
        let mut replica = Replica::open(&home)?;
        assert_eq!(
            replica.info()?.info.unwrap().last_block_app_hash,
            Vec::<u8>::new()
        );
        assert_eq!(
            replica.process(Default::default()).status(),
            crate::wire::response_process_proposal::ProposalStatus::Reject
        );
        assert!(
            replica
                .handle(Request::FinalizeBlock(Default::default()))
                .is_err()
        );
        fs::write(&source, data.to_string() + " ")?;
        assert!(create(&source, &home).is_err());
        assert_eq!(
            fs::read(home.join("config/genesis.json"))?,
            data.to_string().as_bytes()
        );
        Ok(())
    }

    #[test]
    fn a_fresh_home_stops_before_listening_when_genesis_needs_another_protocol() -> Result<()> {
        let dir = tempdir()?;
        let source = dir.path().join("genesis.json");
        let schedule = crate::protocol::tests::genesis_text();
        let document = |schedule: &str| {
            format!(
                r#"{{"chain_id":"local","genesis_time":"1970-01-01T00:00:00Z","abci_genesis":{{"hash":"{}","genesis":[{{"key":"__execution_policy","value":{schedule}}}]}}}}"#,
                "01".repeat(32)
            )
        };
        let home = dir.path().join("runs");
        fs::write(&source, document(&schedule))?;
        create(&source, &home)?;
        Replica::open(&home)?;

        let home = dir.path().join("stops");
        let unknown = schedule.replacen(r#""protocol":1"#, r#""protocol":7"#, 1);
        fs::write(&source, document(&unknown))?;
        create(&source, &home)?;
        let error = crate::run(&home).unwrap_err();
        assert_eq!(
            crate::protocol::stop_of(&error).unwrap().to_string(),
            format!(
                "protocol stop: the chain runs protocol 7 from height 1; this build supports \
                 protocols {}; install a release that supports protocol 7",
                crate::protocol::tests::supported()
            )
        );
        assert!(!home.join("replay.sock").exists());

        let home = dir.path().join("reordered");
        let reordered =
            schedule
                .replacen(r#"{"version":1,"#, "{", 1)
                .replacen("]}", r#"],"version":1}"#, 1);
        fs::write(&source, document(&reordered))?;
        create(&source, &home)?;
        let error = Replica::open(&home).err().unwrap();
        assert!(crate::protocol::stop_of(&error).is_none());
        assert_eq!(
            error.to_string(),
            "execution schedule is not in canonical form"
        );
        Ok(())
    }

    #[test]
    fn fresh_height_is_checked_before_staging_rows() -> Result<()> {
        let dir = tempdir()?;
        Store::create(dir.path())?;
        let store = Store::open(dir.path())?;
        for initial in [json!(0), json!(1), json!("1")] {
            check_heights(&json!({"initial_height":initial,"abci_genesis":{"number":0}}))?;
            check_heights(&json!({"initial_height":initial,"abci_genesis":{"number":"0"}}))?;
        }
        for (initial, number) in [(2, 0), (1, 1), (1, -1)] {
            let document = json!({"initial_height":initial,"abci_genesis":{"number":number}});
            let view = store.view();
            let error = stage(&serde_json::to_vec(&document)?, &view, None).unwrap_err();
            assert!(error.to_string().contains("height"), "{error}");
        }
        Ok(())
    }
}

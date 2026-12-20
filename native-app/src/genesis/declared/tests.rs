use super::*;
use crate::system::{self, tests::fixture, write};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::json;
use sha2::{Digest, Sha256};
use xian_vm_core::VmValue as V;

const ALICE: &str = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a";
const BOB: &str = "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c";

fn text(s: &str) -> V {
    V::String(s.into())
}

fn int(n: i64) -> V {
    V::Int(n.into())
}

struct Case {
    view: StateView,
    doc: Value,
    params: ConsensusParams,
}

impl Case {
    fn new() -> Self {
        let view = fixture();
        write(
            &view,
            "validators.active_validators",
            V::List(vec![text(ALICE), text(BOB)]),
        )
        .unwrap();
        write(&view, &format!("validators.powers:{BOB}"), int(15)).unwrap();
        write(
            &view,
            "__evidence_policy",
            decoded(&json!({
                "version":2,
                "growth_start_nanos":11,
                "security_checkpoint_nanos":11,
                "security_checkpoint_height":0,
                "previous_security_checkpoint_height":null,
                "max_age_num_blocks":12,
                "max_bytes":42,
                "base_max_age_duration":3000000007_i64,
                "target_max_age_duration":3000000007_i64,
            }))
            .unwrap(),
        )
        .unwrap();
        let entry = |member, power: i64| json!({"power":power.to_string(), "pub_key":{"type":"ed25519","value":STANDARD.encode(hex::decode(member).unwrap())}});
        let doc = json!({
            "genesis_time":"1970-01-01T00:00:00.000000011Z",
            "abci_genesis":{"genesis":[]},
            "consensus_params":{"evidence":{"max_bytes":"42","max_age_num_blocks":"12","max_age_duration":"3000000007"}},
            "validators":[entry(BOB,15), entry(ALICE,10)],
        });
        let params = system::consensus_params(&view, 0, 11).unwrap();
        Self { view, doc, params }
    }

    fn check(&self) -> Result<()> {
        validate(
            &self.doc,
            &system::genesis_validators(&self.view)?,
            &self.params,
            &self.view,
        )
    }

    fn strict(&mut self) {
        let raw = vec![7; 1952];
        let address = hex::encode(&Sha256::digest(&raw)[..20]);
        self.doc["consensus_params"]["validator"] = json!({"pub_key_types":["ml_dsa_65"]});
        self.doc["validators"] = json!([{"power":"10","address":address.to_uppercase(),"pub_key":{"type":"ml_dsa_65","value":STANDARD.encode(&raw)}}]);
        for (k, v) in [
            ("validators.active_validators", V::List(vec![text(ALICE)])),
            ("validators.consensus_key_type", text("ml_dsa_65")),
            (
                &format!("validators.consensus_public_keys:{ALICE}"),
                text(&hex::encode(&raw)),
            ),
            (&format!("validators.consensus_keys:{address}"), text(ALICE)),
            (
                "_accounts.policy",
                V::Dict(vec![
                    (text("version"), int(2)),
                    (text("transition_chi"), int(4096)),
                ]),
            ),
        ] {
            write(&self.view, k, v).unwrap();
        }
    }
}

#[test]
fn matches_independent_of_order_and_checks_optional_baseline() {
    let mut c = Case::new();
    c.check().unwrap();
    c.doc["validators"][1]["power"] = json!(10);
    let baseline = |p| V::Dict(vec![(text(BOB), int(p)), (text(ALICE), int(10))]);
    write(&c.view, "validators.__consensus__", baseline(15)).unwrap();
    c.check().unwrap();
    for invalid in [baseline(14), V::Dict(vec![]), V::Bool(true)] {
        write(&c.view, "validators.__consensus__", invalid).unwrap();
        assert!(c.check().is_err());
    }
}

#[test]
fn rejects_disagreement_in_suite_key_power_or_membership() {
    let mut c = Case::new();
    let original = c.doc.clone();
    for (field, value) in [
        ("/validators/0/pub_key/type", json!("ml_dsa_65")),
        ("/validators/0/pub_key/value", json!("bad")),
        ("/validators/0/power", json!("10")),
        ("/validators/0", original["validators"][1].clone()),
        ("/validators", json!([])),
        (
            "/consensus_params",
            json!({"validator":{"pub_key_types":[]}, "evidence":original["consensus_params"]["evidence"]}),
        ),
    ] {
        c.doc = original.clone();
        *c.doc.pointer_mut(field).unwrap() = value;
        assert!(c.check().is_err(), "{field}");
    }
    c.doc = original;
    c.doc["abci_genesis"]["rewards"] = json!([{"key":"validators.foo","value":0}]);
    assert!(c.check().is_err());
}

#[test]
fn evidence_limits_are_exact_strings_at_checkpoint_time() {
    let mut c = Case::new();
    c.doc["abci_genesis"]["nanos"] = json!(12);
    assert!(c.check().is_err());
    c.doc["abci_genesis"]["nanos"] = json!(11);
    c.check().unwrap();
    c.doc["consensus_params"]["evidence"]["max_bytes"] = json!(42);
    assert!(c.check().is_err());
    c.doc.as_object_mut().unwrap().remove("consensus_params");
    c.check().unwrap();
    c.doc["abci_genesis"]["nanos"] = json!(10);
    assert!(c.check().is_err());
}

#[test]
fn strict_requires_member_and_reward_custody_and_matching_address() {
    let mut c = Case::new();
    c.strict();
    assert!(c.check().is_err());
    write(
        &c.view,
        &format!("_accounts.records:{ALICE}"),
        V::Dict(vec![]),
    )
    .unwrap();
    c.check().unwrap();
    write(
        &c.view,
        &format!("validators.reward_keys:{ALICE}"),
        text(BOB),
    )
    .unwrap();
    assert!(c.check().is_err());
    write(
        &c.view,
        &format!("_accounts.records:{BOB}"),
        V::Dict(vec![]),
    )
    .unwrap();
    c.check().unwrap();
    c.doc["validators"][0]["address"] = json!("BAD");
    assert!(c.check().is_err());
    c.doc["validators"][0]["address"] = json!("");
    c.doc["validators"][0]["power"] = json!(10);
    assert!(c.check().is_err());
    c.doc["validators"][0]["power"] = json!("10");
    c.check().unwrap();
    c.doc["abci_genesis"]["genesis"] =
        json!([{"key":format!("validators.powers:{ALICE}"), "value":0}]);
    write(&c.view, &format!("validators.powers:{ALICE}"), int(0)).unwrap();
    assert!(c.check().is_err());
}

#[test]
fn ml_default_power_only_applies_when_the_entry_is_absent() {
    let mut c = Case::new();
    c.strict();
    write(&c.view, "_accounts.policy", V::None).unwrap();
    c.doc["validators"][0]["address"] = Value::Null;
    c.check().unwrap();
    let key = format!("validators.powers:{ALICE}");
    c.doc["abci_genesis"]["genesis"] = json!([{"key":key,"value":null}]);
    assert!(c.check().is_err());
    c.doc["abci_genesis"]["genesis"][0]["value"] = json!(10);
    c.check().unwrap();
    c.doc["validators"][0]["power"] = json!("+10");
    assert!(c.check().is_err());
}

#[test]
fn tagged_genesis_nanoseconds_keep_subsecond_precision() {
    let mut c = Case::new();
    c.doc["genesis_time"] = json!("2026-01-01T00:00:00.000000001Z");
    c.doc["abci_genesis"]["nanos"] = json!({"__big_int__":"1767225600000000001"});
    c.check().unwrap();
    c.doc["abci_genesis"]["nanos"] = json!({"__big_int__":"1767225600000000002"});
    assert!(c.check().is_err());
}

#[test]
fn undeclared_limits_still_require_a_valid_height_zero_anchor() {
    let mut c = Case::new();
    c.doc.as_object_mut().unwrap().remove("consensus_params");
    c.doc["abci_genesis"]["nanos"] = json!("11");
    assert!(c.check().is_err());
    c.doc["abci_genesis"]["nanos"] = json!(11);
    let V::Dict(mut fields) = get(&c.view, "__evidence_policy").unwrap() else {
        unreachable!()
    };
    let (_, value) = fields
        .iter_mut()
        .find(|(k, _)| k == &text("security_checkpoint_height"))
        .unwrap();
    *value = int(1);
    write(&c.view, "__evidence_policy", V::Dict(fields)).unwrap();
    assert!(c.check().is_err());
}

#[test]
fn strict_ed25519_and_invalid_reward_owners_are_rejected() {
    let mut c = Case::new();
    write(
        &c.view,
        "_accounts.policy",
        V::Dict(vec![
            (text("version"), int(2)),
            (text("transition_chi"), int(4096)),
        ]),
    )
    .unwrap();
    assert!(c.check().is_err());
    c.strict();
    write(&c.view, &format!("validators.reward_keys:{ALICE}"), int(1)).unwrap();
    assert!(c.check().unwrap_err().to_string().contains("reward key"));
}

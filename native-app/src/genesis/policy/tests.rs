use super::validate;
use crate::system::{tests::fixture, write};
use serde_json::{Value, json};
use xian_vm_core::protocols::Schedule;
use xian_vm_core::validator::decode_stored_value;

const ADDRESS: &str = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a";

fn row(key: &str, value: Value) -> Value {
    json!({"key": key, "value": value})
}

fn genesis() -> Value {
    json!({"genesis":[
        row("__execution_policy", json!(crate::protocol::tests::genesis_text())),
        row("__evidence_policy", json!({
            "version":2, "max_age_num_blocks":100, "base_max_age_duration":86400000000000_i64,
            "max_bytes":10, "target_max_age_duration":86400000000000_i64,
            "growth_start_nanos":1, "security_checkpoint_height":0, "security_checkpoint_nanos":1,
            "previous_security_checkpoint_height": null
        })),
        row("__fee_policy", json!({"tx_fee_mode":"paid_metered","max_tx_chi":500,"max_block_chi":1000})),
        row("__chi_minimums", json!({"min_tx_chi":250,"bytes_per_chi":16})),
        row("chi_cost.S:value", json!(1)),
        row("validators.config:unbonding_period_days", json!(0)),
    ],"rewards":[]})
}

fn check(block: &Value) -> anyhow::Result<()> {
    let v = fixture();
    for section in ["genesis", "rewards"] {
        for entry in block[section].as_array().unwrap() {
            // serde_json::Value sorts keys, so a schedule row holds its
            // stored text as a string here (the file keeps its own order).
            let text = match &entry["value"] {
                Value::String(text) if entry["key"] == "__execution_policy" => text.clone(),
                other => other.to_string(),
            };
            let value = decode_stored_value(text.as_bytes()).unwrap();
            write(&v, entry["key"].as_str().unwrap(), value)?;
        }
    }
    let schedule = block["genesis"]
        .as_array()
        .unwrap()
        .iter()
        .find(|entry| entry["key"] == "__execution_policy")
        .map(|entry| {
            let text = entry["value"]
                .as_str()
                .map_or(entry["value"].to_string(), str::to_owned);
            Schedule::from_value(&decode_stored_value(text.as_bytes()).unwrap())
        })
        .transpose()?;
    validate(block, &v, schedule.as_ref())
}

#[test]
fn execution_and_evidence_must_be_declared_and_preserved() {
    check(&genesis()).unwrap();
    for index in 0..2 {
        let mut block = genesis();
        let original = block["genesis"].as_array_mut().unwrap().remove(index);
        block["rewards"] = json!([original]);
        assert!(check(&block).is_err());
        block["genesis"]
            .as_array_mut()
            .unwrap()
            .push(original.clone());
        check(&block).unwrap();
        block["genesis"][5]["value"] = json!({});
        assert!(check(&block).is_err());
        block["genesis"][5] = original;
        block["rewards"][0]["value"] = json!({});
        assert!(check(&block).is_err());
    }
}

#[test]
fn a_new_chain_starts_with_one_canonical_entry_this_build_implements() {
    let refused = |text: String| {
        let mut block = genesis();
        block["genesis"][0]["value"] = json!(text);
        check(&block).unwrap_err().to_string()
    };
    let canonical = crate::protocol::tests::genesis_text();
    let reordered = canonical.replacen(
        r#""min_lead_blocks":20,"cancel_cutoff_blocks":5"#,
        r#""cancel_cutoff_blocks":5,"min_lead_blocks":20"#,
        1,
    );
    assert_ne!(reordered, canonical);
    assert_eq!(
        refused(reordered),
        "execution schedule is not in canonical form"
    );
    assert_eq!(
        refused(crate::protocol::tests::upgraded(50).encode()),
        "a new chain's execution schedule must have exactly one entry"
    );
    assert_eq!(
        refused(canonical.replacen("xvm-gas-8", "xvm-gas-9", 1)),
        format!(
            "the chain runs protocol 1 from height 1 with components this build does not \
             implement; this build has its own components for protocols {}; install the \
             release this chain was made for",
            crate::protocol::tests::supported()
        )
    );
    let mut block = genesis();
    block["genesis"].as_array_mut().unwrap().remove(0);
    assert_eq!(
        check(&block).unwrap_err().to_string(),
        "missing genesis execution schedule"
    );
}

#[test]
fn genesis_validates_the_effective_rate_and_declared_retention() {
    let mut block = genesis();
    block["rewards"] = json!([row("chi_cost.S:value", json!(false))]);
    assert!(check(&block).is_err());
    block["genesis"][4]["value"] = json!(0);
    block["rewards"][0]["value"] = json!(50);
    check(&block).unwrap();
    block["genesis"][5]["value"] = json!(1);
    assert!(check(&block).is_err());
}

#[test]
fn reject_duplicate_or_overridden_settings_even_if_identical() {
    let mut block = genesis();
    for entry in genesis()["genesis"].as_array().unwrap() {
        block["genesis"].as_array_mut().unwrap().push(entry.clone());
        assert_eq!(check(&block).is_ok(), entry["key"] == "chi_cost.S:value");
        block["genesis"].as_array_mut().unwrap().pop();
    }
    for key in [
        "__runtime_features.zk",
        "__runtime_features.matrict",
        "__fee_policy",
        "__chi_minimums",
        "currency.__source__",
        "currency.__xian_ir_v1__",
        "_accounts.policy",
        "_accounts.records:a",
        "_accounts.legacy:a",
        "validators.consensus_key_type",
        "currency.balances:con_native_shielded_pool",
        "currency.approvals:con_native_shielded_pool:abc",
    ] {
        block["rewards"] = json!([row(key, json!(false))]);
        assert!(check(&block).is_err(), "{key}");
    }
}

#[test]
fn disabled_features_and_absent_registry_cannot_supply_state() {
    for entry in [
        row("__runtime_features.zk", Value::Null),
        row("__runtime_features.matrict", json!(0)),
        row("__runtime_features.matrict", json!(true)),
        row("__matrict_pool_id", Value::Null),
        row("con_native_shielded_pool.note_count", json!(0)),
        row("_accounts.policy", Value::Null),
        row("_accounts.invalid", json!(true)),
        row(&format!("_accounts.records:{ADDRESS}"), json!({})),
    ] {
        let mut block = genesis();
        block["genesis"].as_array_mut().unwrap().push(entry.clone());
        assert!(check(&block).is_err(), "{entry}");
    }
}

#[test]
fn strict_custody_covers_each_balance_even_before_overrides() {
    let mut block = genesis();
    block["genesis"].as_array_mut().unwrap().push(row(
        "_accounts.policy",
        json!({"version":2,"transition_chi":500}),
    ));
    let balance = format!("currency.balances:{ADDRESS}");
    block["rewards"] = json!([row(&balance, json!({"__fixed__":"0"}))]);
    check(&block).unwrap();
    block["genesis"]
        .as_array_mut()
        .unwrap()
        .push(row(&balance, json!(1)));
    assert!(check(&block).is_err());
    let keys = |seed| {
        let ed = ed25519_dalek::SigningKey::from_bytes(&[seed; 32]).verifying_key();
        json!({"ed25519":hex::encode(ed.to_bytes()),"ml_dsa_65":hex::encode([seed;1952])})
    };
    let record = json!({"version":1,"epoch":0,"active":keys(1),"recovery":keys(2)});
    block["genesis"]
        .as_array_mut()
        .unwrap()
        .push(row(&format!("_accounts.records:{ADDRESS}"), record));
    check(&block).unwrap();
    block["rewards"] = json!([row(
        &format!("currency.balances: {} ", ADDRESS.to_uppercase()),
        json!(1)
    )]);
    assert!(check(&block).is_err());
    block["rewards"] = json!([row("currency.balances:contract_name", json!(5))]);
    check(&block).unwrap();
    block["genesis"][8]["value"]["version"] = json!(2);
    assert!(check(&block).is_err());
}

fn listed(policy: Value, owner: &str, value: Value) -> Value {
    let mut block = genesis();
    block["genesis"].as_array_mut().unwrap().extend([
        row("_accounts.policy", policy),
        row(&format!("_accounts.legacy:{owner}"), value),
        row(&format!("currency.balances:{ADDRESS}"), json!(10)),
    ]);
    block
}

fn open() -> Value {
    json!({"version":2,"transition_chi":500,"enrollment_open":true})
}

#[test]
fn a_listed_address_replaces_the_record_of_a_funded_account() {
    check(&listed(open(), ADDRESS, json!(true))).unwrap();
    let other = hex::encode(
        ed25519_dalek::SigningKey::from_bytes(&[9; 32])
            .verifying_key()
            .to_bytes(),
    );
    let error = check(&listed(open(), &other, json!(true))).unwrap_err();
    assert_eq!(
        error.to_string(),
        format!("missing strict genesis custody for {ADDRESS}")
    );
}

#[test]
fn only_an_open_strict_genesis_lists_usable_canonical_keys_once() {
    let refused = |block: &Value, expected: &str| {
        let error = check(block).unwrap_err().to_string();
        assert!(error.contains(expected), "{error}");
    };
    for policy in [
        json!({"version":1,"transition_chi":500,"enrollment_open":true}),
        json!({"version":2,"transition_chi":500}),
        json!({"version":2,"transition_chi":500,"enrollment_open":false}),
    ] {
        refused(
            &listed(policy, ADDRESS, json!(true)),
            "listed accounts require open enrollment",
        );
    }
    for value in [json!(false), json!(1), Value::Null, json!("true")] {
        refused(
            &listed(open(), ADDRESS, value),
            "invalid listing of account",
        );
    }
    for owner in [&ADDRESS.to_uppercase(), &ADDRESS[1..], "dao", ""] {
        refused(
            &listed(open(), owner, json!(true)),
            "invalid genesis account record key",
        );
    }
    // The identity, a second spelling of it, and a point off the curve.
    for owner in [
        format!("01{}", "00".repeat(31)),
        format!("ee{}7f", "ff".repeat(30)),
        format!("02{}", "00".repeat(31)),
    ] {
        refused(
            &listed(open(), &owner, json!(true)),
            &format!("listed account {owner} is not a usable Ed25519 key"),
        );
    }
    let mut both = listed(open(), ADDRESS, json!(true));
    let keys = |seed| {
        let ed = ed25519_dalek::SigningKey::from_bytes(&[seed; 32]).verifying_key();
        json!({"ed25519":hex::encode(ed.to_bytes()),"ml_dsa_65":hex::encode([seed;1952])})
    };
    let record = json!({"version":1,"epoch":0,"active":keys(1),"recovery":keys(2)});
    let rows = both["genesis"].as_array_mut().unwrap();
    rows.push(row(&format!("_accounts.records:{ADDRESS}"), record));
    refused(&both, "both a record and a listing");
}

#[test]
fn legacy_registry_accepts_disabled_flags_but_not_unknown_entries() {
    let mut block = genesis();
    let rows = block["genesis"].as_array_mut().unwrap();
    rows.push(row(
        "_accounts.policy",
        json!({"version":1,"enrollment_open":true,"transition_chi":500}),
    ));
    for flag in ["__runtime_features.zk", "__runtime_features.matrict"] {
        rows.push(row(flag, json!(false)));
    }
    rows.push(row(&format!("currency.balances:{ADDRESS}"), json!(1)));
    check(&block).unwrap();
    block["genesis"]
        .as_array_mut()
        .unwrap()
        .push(row("_accounts.unknown", json!(1)));
    assert!(check(&block).is_err());
}

#[test]
fn evidence_target_may_exceed_the_safe_json_integer_limit() {
    let mut block = genesis();
    block["genesis"][1]["value"]["target_max_age_duration"] =
        json!({"__big_int__":"9007199254740992"});
    check(&block).unwrap();
    block["genesis"][1]["value"]["target_max_age_duration"] = json!(false);
    assert!(check(&block).is_err());
}

#[test]
fn strict_accounts_distinguish_hex_from_contract_balances() {
    let mut block = genesis();
    block["genesis"].as_array_mut().unwrap().push(row(
        "_accounts.policy",
        json!({"version":2,"transition_chi":500}),
    ));
    for owner in ["a".repeat(63), "g".repeat(64)] {
        block["rewards"] = json!([row(&format!("currency.balances:{owner}"), json!(1))]);
        check(&block).unwrap();
    }
    block["rewards"] = json!([row(&format!("currency.balances:\x1f{ADDRESS}"), json!(1))]);
    assert!(check(&block).is_err());
}

fn pool_genesis() -> Value {
    let mut block = genesis();
    block["genesis"].as_array_mut().unwrap().extend([
        row("__runtime_features.matrict", json!(true)),
        row("__matrict_pool_id", json!("ab".repeat(32))),
        row(
            "_accounts.policy",
            json!({"version":2,"transition_chi":500}),
        ),
        row("validators.consensus_key_type", json!("ml_dsa_65")),
        row("con_native_shielded_pool.note_count", json!(0)),
        row("con_native_shielded_pool.serial_count", json!(0)),
        row("con_native_shielded_pool.escrow_atoms", json!(0)),
    ]);
    block
}

#[test]
fn enabled_genesis_requires_the_pinned_programs() {
    let mut block = pool_genesis();
    assert!(
        check(&block)
            .unwrap_err()
            .to_string()
            .contains("missing con_native_shielded_pool source")
    );
    block["genesis"].as_array_mut().unwrap().push(row(
        "con_native_shielded_pool.__source__",
        json!("incorrect"),
    ));
    assert!(
        check(&block)
            .unwrap_err()
            .to_string()
            .contains("unrecognized con_native_shielded_pool source")
    );
}

#[test]
fn genesis_counters_and_escrow_distinguish_zero_from_missing_or_empty_values() {
    for name in ["escrow_atoms", "serial_count", "note_count"] {
        let key = format!("con_native_shielded_pool.{name}");
        let mut block = pool_genesis();
        block["genesis"]
            .as_array_mut()
            .unwrap()
            .retain(|v| v["key"] != key);
        for value in [
            Value::Null,
            json!(false),
            json!(1),
            json!({"__fixed__":"0"}),
        ] {
            block["genesis"]
                .as_array_mut()
                .unwrap()
                .push(row(&key, value));
            assert!(check(&block).unwrap_err().to_string().contains(name));
            block["genesis"].as_array_mut().unwrap().pop();
        }
        assert!(check(&block).unwrap_err().to_string().contains(name));
    }
    for (balance, accepted) in [
        (json!({"__fixed__":"0"}), true),
        (json!(0), true),
        (json!(1), false),
        (Value::Null, false),
        (json!(""), false),
    ] {
        let mut block = pool_genesis();
        block["genesis"].as_array_mut().unwrap().extend([
            row("con_native_shielded_pool.__owner__", Value::Null),
            row("currency.balances:con_native_shielded_pool", balance),
        ]);
        assert_eq!(
            check(&block)
                .unwrap_err()
                .to_string()
                .contains("missing con_native_shielded_pool source"),
            accepted
        );
    }
}

#[test]
fn pool_metadata_is_protected_even_when_values_are_identical() {
    for key in [
        "__matrict_pool_id",
        "con_native_shielded_pool.__owner__",
        "con_native_shielded_pool.note_count",
    ] {
        let mut block = pool_genesis();
        let entry = block["genesis"]
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r["key"] == key)
            .cloned()
            .unwrap_or_else(|| row(key, Value::Null));
        block["rewards"] = json!([entry]);
        assert!(
            check(&block)
                .unwrap_err()
                .to_string()
                .contains("rewards cannot override")
        );
        block["genesis"]
            .as_array_mut()
            .unwrap()
            .extend([entry.clone(), entry]);
        assert!(
            check(&block)
                .unwrap_err()
                .to_string()
                .contains("duplicate genesis key")
        );
    }
}

#[test]
fn enabled_genesis_requires_a_nonzero_lowercase_hex_pool_id() {
    for id in [
        "00".repeat(32),
        "AB".repeat(32),
        "gg".repeat(32),
        "ab".repeat(31),
    ] {
        let mut block = pool_genesis();
        let entry = block["genesis"]
            .as_array_mut()
            .unwrap()
            .iter_mut()
            .find(|row| row["key"] == "__matrict_pool_id")
            .unwrap();
        entry["value"] = json!(id);
        assert!(
            check(&block)
                .unwrap_err()
                .to_string()
                .contains("invalid native XIAN genesis pool ID")
        );
    }
}

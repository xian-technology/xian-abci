use super::*;
use crate::system::{tests::fixture, write};
use serde_json::{Value, json};
use xian_vm_core::validator::decode_stored_value;

fn vm(value: Value) -> V {
    decode_stored_value(value.to_string().as_bytes()).unwrap()
}
fn fees(cap: u64) -> Value {
    json!({"tx_fee_mode":"paid_metered","max_tx_chi":cap,"max_block_chi":10_000_000})
}
fn minimums(min: u64) -> Value {
    json!({"min_tx_chi":min,"bytes_per_chi":8388608})
}

#[test]
fn protected_keys_and_source_artifacts_are_excluded() {
    for key in [
        "",
        "_accounts.records:alice",
        "_accounts.__source__",
        "validators.consensus_key_type",
        "validators.__consensus__",
        "__execution_policy",
        "__evidence_policy",
        "__n.alice:",
        "__latest_block",
        "__fee_policyx",
        "__runtime_features.matrict",
        "__matrict_pool_id",
        "currency.balances:con_native_shielded_pool",
        "currency.approvals:con_native_shielded_pool:other",
        "con_native_shielded_pool.ledger",
        "con_token.__code__",
        "con_token.__xian_ir_v1__",
        "con_token.__source__.other",
    ] {
        assert!(validate(key, &V::None).is_err(), "{key}");
    }
    for key in [
        "validators.config:other",
        "currency.balances:con_native_shielded_pool2",
        "currency.approvals:alice:con_native_shielded_pool",
        "con_token.__source__",
        "a.b.__source__",
        "_accounts2.records:alice",
        "con_token.__source__x",
    ] {
        validate(key, &V::String("ok".into())).unwrap();
    }
}

#[test]
fn key_limits_include_utf8_and_the_generated_ir_key() {
    let contract = "x".repeat(511 - ".__xian_ir_v1__".len());
    validate(&format!("{contract}.__source__"), &V::None).unwrap();
    assert!(validate(&format!("{contract}x.__source__"), &V::None).is_err());
    let prefix = "ü".repeat(255);
    validate(&format!("{prefix}1"), &V::None).unwrap();
    assert!(validate(&format!("{prefix}12"), &V::None).is_err());
}

#[test]
fn governed_values_must_already_be_canonical() {
    for (key, value) in [
        ("__fee_policy", fees(0)),
        ("__fee_policy", fees(1_000_001)),
        (
            "__fee_policy",
            json!({"tx_fee_mode":"paid_metered","max_tx_chi":1,"max_block_chi":10_000_001}),
        ),
        (
            "__fee_policy",
            json!({"tx_fee_mode":"Paid_metered","max_tx_chi":1,"max_block_chi":2}),
        ),
        ("__fee_policy", json!(["paid_metered", 1, 2])),
        ("__chi_minimums", minimums(0)),
        ("__chi_minimums", json!({"min_tx_chi":1,"bytes_per_chi":0})),
        ("__chi_minimums", minimums(1_000_001)),
        (
            "__chi_minimums",
            json!({"bytes_per_chi":8388609,"min_tx_chi":1}),
        ),
        (
            "__chi_minimums",
            json!({"bytes_per_chi":1,"min_tx_chi":true}),
        ),
        ("__runtime_features.matrict", json!(false)),
        ("__runtime_features.zk", json!(true)),
        ("__runtime_features.zk", json!(0)),
        ("__runtime_features.future", json!(false)),
        ("_accounts.policy", json!({"version":1,"transition_chi":1})),
        ("_accounts.policy", json!({"version":2,"transition_chi":0})),
        ("validators.config:unbonding_period_days", json!(-1)),
        ("validators.config:unbonding_period_days", json!(106751)),
        ("chi_cost.S:value", json!(true)),
        ("chi_cost.S:value", json!(0)),
        (
            "chi_cost.S:value",
            json!({"__big_int__":format!("1{}","0".repeat(61))}),
        ),
    ] {
        assert!(validate(key, &vm(value)).is_err(), "{key}");
    }
    for (key, value) in [
        ("__fee_policy", fees(1_000_000)),
        ("__chi_minimums", minimums(1_000_000)),
        ("__runtime_features.zk", json!(false)),
        ("_accounts.policy", json!({"version":2,"transition_chi":1})),
        ("validators.config:unbonding_period_days", json!(106750)),
        ("validators.config:unbonding_period_days", json!(0)),
        ("chi_cost.S:value", json!({"__big_int__":"9".repeat(61)})),
    ] {
        validate(key, &vm(value)).unwrap();
    }
}

#[test]
fn time_checkpoint_records_must_be_ones_every_block_can_read() {
    let check_value = |name: &str, value: &Value| {
        validate(&format!("time_checkpoints.{name}"), &vm(value.clone())).is_ok()
    };
    let max = json!({"__big_int__": i64::MAX.to_string()});
    let too_large = json!({"__big_int__": "9223372036854775808"});
    for (name, good, bad) in [
        (
            "protocol_version",
            vec![json!(1)],
            vec![json!(true), json!(0), json!(2), json!("1")],
        ),
        (
            "keeper_ready",
            vec![json!(true), json!(false)],
            vec![json!(0), json!(1), json!("true")],
        ),
        (
            "queue_head",
            vec![json!(0), max.clone()],
            vec![json!(-1), json!(true), json!("0")],
        ),
        (
            "job_heights:4",
            vec![json!(1), max.clone()],
            vec![json!(0), json!(true), json!("4")],
        ),
        (
            "job_next:4",
            vec![json!(0), max],
            vec![json!(-1), json!(true), json!("0")],
        ),
        ("anchors:4", vec![json!("x")], vec![]),
    ] {
        assert!(good.iter().all(|value| check_value(name, value)), "{name}");
        assert!(check_value(name, &Value::Null), "{name}");
        assert!(!bad.iter().any(|value| check_value(name, value)), "{name}");
        assert_eq!(
            check_value(name, &too_large),
            name.starts_with("anchors"),
            "{name}"
        );
    }
    validate("my_time_checkpoints.queue_head", &vm(json!(-1))).unwrap();
}

#[test]
fn activation_refuses_a_queue_head_without_a_job() {
    let view = fixture();
    let apply = |items: &[(&str, Value)]| check(&view, &changes(items));
    let (head, job3, job4) = (
        "time_checkpoints.queue_head",
        "time_checkpoints.job_heights:3",
        "time_checkpoints.job_heights:4",
    );
    stage(&view, "time_checkpoints.protocol_version", json!(1));
    stage(&view, "time_checkpoints.keeper_ready", json!(true));
    stage(&view, head, json!(0));
    stage(&view, job3, json!(9));
    apply(&[(head, json!(3))]).unwrap();
    apply(&[(head, json!(4)), (job4, json!(9))]).unwrap();
    apply(&[(job3, Value::Null)]).unwrap();
    assert!(apply(&[(head, json!(4))]).is_err());
    assert!(apply(&[(head, json!(3)), (job3, Value::Null)]).is_err());
}

#[test]
fn staking_clock_records_must_be_ones_every_block_can_read() {
    let head = "validator_penalties.time_anchor_head";
    let job = "validator_penalties.time_anchor_jobs:4";
    let max = json!({"__big_int__": i64::MAX.to_string()});
    let too_large = json!({"__big_int__": "9223372036854775808"});
    let decimal = json!({"__fixed__": "4"});
    for value in [
        json!(0),
        json!(-1),
        json!(true),
        json!("1"),
        json!({"height": 4}),
        decimal.clone(),
        too_large.clone(),
    ] {
        assert!(validate(head, &vm(value.clone())).is_err(), "{value}");
    }
    for value in [
        json!(7),
        json!("x"),
        json!([]),
        json!({}),
        json!({"kind": "exit"}),
    ] {
        assert!(validate(job, &vm(value.clone())).is_err(), "{value}");
    }
    for height in [
        json!(-1),
        json!(true),
        json!("4"),
        Value::Null,
        decimal,
        too_large,
    ] {
        let value = json!({ "height": height });
        assert!(validate(job, &vm(value.clone())).is_err(), "{value}");
    }
    for (key, value) in [
        (head, json!(1)),
        (head, max.clone()),
        (head, Value::Null),
        (
            job,
            json!({"kind": "exit", "reference": "alice", "height": 0}),
        ),
        (job, json!({ "height": max })),
        (job, Value::Null),
        ("validator_penalties.time_anchor_counter", json!(0)),
        ("my_validator_penalties.time_anchor_head", json!("x")),
    ] {
        validate(key, &vm(value)).unwrap();
    }
}

#[test]
fn activation_refuses_a_staking_clock_head_without_a_job() {
    let view = fixture();
    let apply = |items: &[(&str, Value)]| check(&view, &changes(items));
    let (head, job3, job4, job5) = (
        "validator_penalties.time_anchor_head",
        "validator_penalties.time_anchor_jobs:3",
        "validator_penalties.time_anchor_jobs:4",
        "validator_penalties.time_anchor_jobs:5",
    );
    let job = json!({"height": 9});
    stage(&view, head, json!(3));
    stage(&view, job3, job.clone());
    stage(&view, job5, job.clone());
    apply(&[(head, json!(5))]).unwrap();
    apply(&[(head, json!(4)), (job4, job)]).unwrap();
    apply(&[(job5, Value::Null)]).unwrap();
    apply(&[(head, Value::Null), (job3, Value::Null)]).unwrap();
    assert!(apply(&[(head, json!(4))]).is_err());
    assert!(apply(&[(job3, Value::Null)]).is_err());
    // A chain that is already stuck on a bad record only accepts its repair.
    stage(&view, head, json!("x"));
    apply(&[(head, Value::Null)]).unwrap();
    apply(&[("other.key", json!(1))]).unwrap();
}

fn stage(view: &StateView, key: &str, value: Value) {
    write(view, key, vm(value)).unwrap();
}
fn registry(chi: u64) -> Value {
    json!({"version":1,"enrollment_open":true,"transition_chi":chi})
}
fn changes(items: &[(&str, Value)]) -> BTreeMap<String, V> {
    items
        .iter()
        .map(|(key, value)| (key.to_string(), vm(value.clone())))
        .collect()
}

#[test]
fn activation_combines_prior_overlay_and_same_bundle_without_mutation() {
    let view = fixture();
    stage(&view, "__fee_policy", fees(500));
    stage(&view, "__chi_minimums", minimums(300));
    stage(&view, "_accounts.policy", registry(200));
    let apply = |items: &[(&str, Value)]| check(&view, &changes(items));
    assert!(apply(&[("__fee_policy", fees(299))]).is_err());
    assert!(apply(&[("__chi_minimums", minimums(501))]).is_err());
    assert!(apply(&[("_accounts.policy", registry(501))]).is_err());
    assert!(
        apply(&[
            ("__fee_policy", fees(199)),
            ("__chi_minimums", minimums(199))
        ])
        .is_err()
    );
    apply(&[
        ("__fee_policy", fees(199)),
        ("__chi_minimums", minimums(199)),
        ("_accounts.policy", registry(199)),
    ])
    .unwrap();
    assert_eq!(view.get("__fee_policy").unwrap(), Some(vm(fees(500))));
}

#[test]
fn strict_accounts_and_validator_suite_are_independent_authority_gates() {
    let view = fixture();
    stage(&view, "__fee_policy", fees(500));
    stage(&view, "__chi_minimums", minimums(100));
    let strict = json!({"version":2,"transition_chi":500});
    let apply = |key: &str, value: Value| check(&view, &changes(&[(key, value)]));
    assert!(apply("_accounts.policy", strict.clone()).is_err());
    apply("_accounts.policy", registry(100)).unwrap();
    apply("validators.powers:alice", json!(1)).unwrap();
    stage(&view, "validators.consensus_key_type", json!("ml_dsa_65"));
    assert!(apply("validators.powers:alice", json!(1)).is_err());
    stage(&view, "validators.consensus_key_type", json!("ed25519"));
    stage(&view, "_accounts.policy", strict.clone());
    apply("_accounts.policy", strict).unwrap();
    assert!(apply("_accounts.policy", registry(100)).is_err());
    assert!(apply("validator_key_proofs.__source__", json!("src")).is_err());
    assert!(apply("validators.config:unbonding_period_days", json!(4)).is_err());
    apply("other.validators", json!(true)).unwrap();
}

#[test]
fn enrollment_can_only_be_closed() {
    let view = fixture();
    stage(&view, "__fee_policy", fees(500));
    stage(&view, "__chi_minimums", minimums(100));
    let plain = json!({"version":2,"transition_chi":500});
    let open = json!({"version":2,"transition_chi":500,"enrollment_open":true});
    let closed = json!({"version":2,"transition_chi":500,"enrollment_open":false});
    for (current, next, allowed) in [
        (&open, &closed, true),
        (&open, &open, true),
        (&closed, &closed, true),
        (&closed, &open, false),
        (&plain, &open, false),
        (&plain, &closed, false),
        (&open, &plain, false),
        (&closed, &plain, false),
    ] {
        // The view holds the overlay, so an earlier patch of the block counts.
        stage(&view, "_accounts.policy", current.clone());
        let result = check(&view, &changes(&[("_accounts.policy", next.clone())]));
        assert_eq!(result.is_ok(), allowed, "{current} to {next}");
    }
    assert!(
        validate(
            &format!("_accounts.legacy:{}", "ab".repeat(32)),
            &vm(json!(true))
        )
        .is_err()
    );
}

#[test]
fn enabled_pool_pins_currency_and_paid_mode_at_activation() {
    let view = fixture();
    stage(&view, "__fee_policy", fees(500));
    stage(&view, "__chi_minimums", minimums(100));
    stage(
        &view,
        "_accounts.policy",
        json!({"version":2,"transition_chi":500}),
    );
    let mut free = fees(500);
    free["tx_fee_mode"] = json!("free_metered");
    let apply = |items: &[(&str, Value)]| check(&view, &changes(items));
    let source = ("currency.__source__", json!("new source"));
    apply(std::slice::from_ref(&source)).unwrap();
    apply(&[("__fee_policy", free.clone())]).unwrap();
    stage(&view, "__runtime_features.matrict", json!(true));
    assert!(apply(&[("a.b", json!(1)), source]).is_err());
    assert!(apply(&[("currency.__owner__", json!("alice"))]).is_err());
    assert!(apply(&[("__fee_policy", free)]).is_err());
    apply(&[
        ("__fee_policy", fees(600)),
        ("currency.balances:alice", json!(1)),
    ])
    .unwrap();
    apply(&[("my_currency.__source__", json!("source"))]).unwrap();
}

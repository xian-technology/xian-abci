use super::*;
use ed25519_dalek::{Signer, SigningKey};
use serde_json::json;
use std::sync::Arc;
use tempfile::TempDir;
use xian_fastpath_core::canonical_json;
use xian_vm_core::lmdb_env::{LmdbEnv, OpenOptions};
use xian_vm_core::validator::decode_stored_value;

struct Fixture {
    env: Arc<LmdbEnv>,
    view: StateView,
    meta: BlockMeta,
    _dir: TempDir,
}

impl Fixture {
    fn new() -> Self {
        let dir = tempfile::tempdir().unwrap();
        let options = OpenOptions {
            map_size: 1 << 20,
            max_dbs: 1,
            readahead: false,
            writemap: false,
            sync: true,
            metasync: true,
            readonly: false,
            lock: true,
        };
        let env = Arc::new(LmdbEnv::open(dir.path(), options).unwrap());
        let view = StateView::new(env.clone(), Default::default());
        let meta = BlockMeta {
            chain_id: VmValue::String("local".into()),
            nanos: 1_700_000_000_000_000_000,
            height: VmValue::Int(42.into()),
            hash: VmValue::String("face".into()),
        };
        let f = Self {
            env,
            view,
            meta,
            _dir: dir,
        };
        f.put_raw(
            "__execution_policy",
            &crate::protocol::tests::genesis_text(),
        );
        f.put(
            "__fee_policy",
            json!({"tx_fee_mode": "paid_metered", "max_tx_chi": 500, "max_block_chi": 900}),
        );
        f.put(
            "__chi_minimums",
            json!({"min_tx_chi":250, "bytes_per_chi":16}),
        );
        f
    }

    fn put(&self, key: &str, value: Value) {
        self.put_raw(key, &value.to_string());
    }

    // serde_json::Value sorts keys; the schedule must keep its own order.
    fn put_raw(&self, key: &str, text: &str) {
        self.env
            .write(|txn| txn.put(key.as_bytes(), text.as_bytes()))
            .unwrap();
    }

    fn stops(&self, raws: &[Vec<u8>], expected: &str) {
        let error = admit(&self.view, &self.meta, raws).err().unwrap();
        assert!(format!("{error:#}").contains(expected), "{error:#}");
        assert!(process(&self.view, &self.meta, raws).is_err());
    }

    fn refuses(&self, raws: &[Vec<u8>], expected: &str) {
        let entries = admit(&self.view, &self.meta, raws).unwrap();
        let error = entries.into_iter().find_map(Result::err).unwrap();
        assert!(error.contains(expected), "{error}");
        assert!(process(&self.view, &self.meta, raws).is_err());
    }
}

fn wire(id: u8, nonce: u64, budget: u64) -> Vec<u8> {
    let signer = SigningKey::from_bytes(&[id; 32]);
    let payload = json!({
        "sender": hex::encode(signer.verifying_key().to_bytes()),
        "chain_id":"local", "contract":"currency", "function":"transfer",
        "kwargs":{"amount":1, "to":"bob"}, "chi_supplied":budget, "nonce":nonce
    });
    let signature = signer.sign(canonical_json(&payload).unwrap().as_bytes());
    let document =
        json!({"payload":payload, "metadata":{"signature":hex::encode(signature.to_bytes())}});
    hex::encode(canonical_json(&document).unwrap()).into_bytes()
}

#[test]
fn paid_policy_matches_the_execution_profile() {
    let f = Fixture::new();
    let policy = policy(&f.view, 43).unwrap();
    assert!(policy.meter_execution && policy.charge_fees && policy.distribute_fee_rewards);
    assert_eq!(
        policy.protected_keys,
        ["__execution_policy", "__chi_minimums"]
    );
}

#[test]
fn the_block_height_selects_the_protocol_rules_or_a_stop() {
    use xian_vm_core::protocols::P1;
    let f = Fixture::new();
    let text = crate::protocol::tests::genesis_text();
    let upgraded = crate::protocol::tests::upgraded(50).encode();
    f.put_raw("__execution_policy", &upgraded);
    assert!(std::ptr::eq(policy(&f.view, 49).unwrap().rules, &P1.rules));
    let error = policy(&f.view, 50).unwrap_err();
    let stop = crate::protocol::stop_of(&error).unwrap();
    assert!(
        stop.0
            .starts_with("the chain runs protocol 3 from height 50"),
        "{stop}"
    );
    // A schedule that is not in canonical form is refused, not a stop.
    f.put("__execution_policy", serde_json::from_str(&text).unwrap());
    let error = policy(&f.view, 43).unwrap_err();
    assert!(crate::protocol::stop_of(&error).is_none());
    assert_eq!(
        error.to_string(),
        "execution schedule is not in canonical form"
    );
}

#[test]
fn wrong_execution_and_unmetered_chains_are_out_of_scope() {
    let f = Fixture::new();
    f.put("__execution_policy", json!({}));
    assert!(policy(&f.view, 43).is_err());
    let f = Fixture::new();
    f.put(
        "__fee_policy",
        json!({"tx_fee_mode":"system_unmetered","max_tx_chi":500,"max_block_chi":900}),
    );
    assert!(policy(&f.view, 43).is_err());
}

#[test]
fn rechecks_authority_and_committed_nonces_each_block() {
    let f = Fixture::new();
    let raws = [wire(1, 0, 250), wire(2, 0, 250), wire(1, 1024, 400)];
    // No sender has a balance. Only execution decides whether to charge them.
    process(&f.view, &f.meta, &raws).unwrap();
    let batch = admit(&f.view, &f.meta, &raws)
        .unwrap()
        .into_iter()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    assert_eq!(batch[0].document["payload"]["nonce"], 0);
    assert_eq!(batch[2].nonce, 1024);
    assert_eq!(batch[2].tx.sender(), batch[0].tx.sender());
    f.refuses(&[wire(1, 0, 250), wire(1, 0, 250)], "greater than 0");
    f.refuses(&[wire(1, 1024, 250)], "at most 1023");
    let sender = batch[0].tx.sender();
    f.put(&format!("__n.{sender}:"), json!(0));
    f.refuses(&raws, "greater than 0");
    process(&f.view, &f.meta, &raws[2..]).unwrap();
    f.put(&format!("_accounts.records:{sender}"), json!({}));
    f.refuses(&raws[2..], "hybrid");
}

#[test]
fn validates_each_signature_chain_and_budget() {
    let mut f = Fixture::new();
    let mut raw = hex::decode(wire(1, 0, 250)).unwrap();
    let start = br#"{"metadata":{"signature":""#.len();
    raw[start] = if raw[start] == b'0' { b'1' } else { b'0' };
    f.refuses(&[hex::encode(raw).into_bytes()], "Bad signature");
    f.refuses(&[wire(1, 0, 249)], "minimum of 250");
    f.refuses(&[wire(1, 0, 501)], "per-transaction limit of 500");
    f.refuses(
        &[wire(1, 0, 500), wire(1, 1, 401)],
        "per-block limit of 900",
    );
    f.meta.chain_id = VmValue::String("other".into());
    f.refuses(&[wire(1, 0, 250)], "Wrong chain_id");
}

#[test]
fn enforces_signed_wire_size_minimum_and_governed_changes() {
    let f = Fixture::new();
    let raw = wire(1, 0, 500);
    f.put(
        "__chi_minimums",
        json!({"min_tx_chi":250,"bytes_per_chi":2}),
    );
    process(&f.view, &f.meta, std::slice::from_ref(&raw)).unwrap();
    let minimum = (raw.len() as u64).div_ceil(2);
    f.refuses(&[wire(1, 0, minimum - 1)], &format!("minimum of {minimum}"));
    f.put(
        "__chi_minimums",
        json!({"min_tx_chi":250,"bytes_per_chi":1}),
    );
    f.refuses(&[raw], "minimum");
    f.put(
        "__chi_minimums",
        json!({"min_tx_chi":250,"bytes_per_chi":0}),
    );
    assert!(policy(&f.view, 43).is_err());
}

#[test]
fn rejects_stale_views_and_unsupported_authority() {
    let f = Fixture::new();
    f.put(
        "_accounts.policy",
        json!({"version":2, "transition_chi":500}),
    );
    f.refuses(&[wire(1, 0, 250)], "hybrid");
    f.put(
        "_accounts.policy",
        json!({"version":1, "transition_chi":500, "enrollment_open":true}),
    );
    process(&f.view, &f.meta, &[wire(1, 0, 250)]).unwrap();
    f.view.overlay().lock().unwrap().write("key", None);
    f.stops(&[], "committed parent");
}

#[test]
fn refuses_nonstandard_features_and_invalid_state() {
    for feature in ["__runtime_features.zk", "__runtime_features.matrict"] {
        let f = Fixture::new();
        f.put(feature, json!(false));
        policy(&f.view, 43).unwrap();
        f.put(feature, json!(true));
        assert!(policy(&f.view, 43).is_err());
    }
    let mut f = Fixture::new();
    let raw = wire(1, 0, 250);
    let doc: Value = serde_json::from_slice(&hex::decode(&raw).unwrap()).unwrap();
    let sender = doc["payload"]["sender"].as_str().unwrap();
    f.put(&format!("__n.{sender}:"), json!(false));
    f.refuses(&[wire(1, 0, 249)], "minimum of 250");
    // A prior refusal must not mask a fatal read in direct finalization.
    let mixed = [wire(1, 0, 249), raw];
    let error = admit(&f.view, &f.meta, &mixed).err().unwrap();
    assert_eq!(error.to_string(), "invalid committed nonce");
    let refusal = process(&f.view, &f.meta, &mixed).unwrap_err();
    assert!(refusal.to_string().contains("minimum of 250"));
    f.stops(&mixed[1..], "invalid committed nonce");
    f.meta.chain_id = VmValue::None;
    f.stops(&[], "missing chain ID");
}

#[test]
fn validates_governed_fee_bounds_before_summing_chi() {
    let f = Fixture::new();
    for (tx, block) in [
        (0, 900),
        (500, 499),
        (500, 10_000_001),
        (1_000_001, 10_000_000),
    ] {
        f.put(
            "__fee_policy",
            json!({"tx_fee_mode":"paid_metered", "max_tx_chi":tx,"max_block_chi":block}),
        );
        assert!(policy(&f.view, 43).is_err());
    }
    f.put(
        "__fee_policy",
        json!({"tx_fee_mode":"paid_metered", "max_tx_chi":1_000_000,"max_block_chi":10_000_000}),
    );
    policy(&f.view, 43).unwrap();
    for (chi, bytes) in [(0, 1), (1_000_001, 1), (250, 8_388_609)] {
        f.put(
            "__chi_minimums",
            json!({"min_tx_chi":chi,"bytes_per_chi":bytes}),
        );
        assert!(policy(&f.view, 43).is_err());
    }
    f.put(
        "__chi_minimums",
        json!({"min_tx_chi":1,"bytes_per_chi":8_388_608}),
    );
    policy(&f.view, 43).unwrap();
    f.put(
        "__chi_minimums",
        json!({"min_tx_chi":1,"bytes_per_chi":32,"unknown":0}),
    );
    assert!(policy(&f.view, 43).is_err());
}

#[test]
fn free_metered_preserves_budgets_without_fee_charges_or_rewards() {
    let f = Fixture::new();
    f.put(
        "__fee_policy",
        json!({"tx_fee_mode":"free_metered","max_tx_chi":500,"max_block_chi":900}),
    );
    let policy = policy(&f.view, 43).unwrap();
    assert!(policy.meter_execution);
    assert!(!policy.charge_fees);
    assert!(!policy.distribute_fee_rewards);
    process(&f.view, &f.meta, &[wire(1, 0, 500), wire(1, 1, 400)]).unwrap();
    f.refuses(&[wire(1, 0, 249)], "minimum of 250");
    f.refuses(&[wire(1, 0, 501)], "per-transaction limit of 500");
    f.refuses(
        &[wire(1, 0, 500), wire(1, 1, 401)],
        "per-block limit of 900",
    );
}

#[test]
fn rejects_sequence_and_tagged_alternatives_to_canonical_chain_records() {
    let f = Fixture::new();
    for invalid in [
        json!(["paid_metered", 500, 900]),
        json!({"tx_fee_mode":{"paid_metered":null},"max_tx_chi":500,"max_block_chi":900}),
    ] {
        f.put("__fee_policy", invalid);
        assert!(policy(&f.view, 43).is_err());
    }
    let f = Fixture::new();
    f.put("__chi_minimums", json!([250, 16]));
    assert!(policy(&f.view, 43).is_err());
}

#[test]
fn strict_registry_is_supported_but_never_accepts_classical_calls() {
    let f = Fixture::new();
    let sender = hex::encode(SigningKey::from_bytes(&[1; 32]).verifying_key().to_bytes());
    f.put(&format!("_accounts.legacy:{sender}"), json!(true));
    for registry in [
        json!({"version":2, "transition_chi":500}),
        json!({"version":2, "transition_chi":500, "enrollment_open":true}),
        json!({"version":2, "transition_chi":500, "enrollment_open":false}),
    ] {
        f.put(POLICY_KEY, registry);
        policy(&f.view, 43).unwrap();
        process(&f.view, &f.meta, &[]).unwrap();
        f.refuses(&[wire(1, 0, 250)], "hybrid");
    }
}

#[test]
fn both_registry_versions_require_valid_fields_and_feasible_transition_costs() {
    let f = Fixture::new();
    for invalid in [
        json!({"version":1,"enrollment_open":true,"transition_chi":501}),
        json!({"version":1,"transition_chi":500}),
        json!({"version":2,"transition_chi":0}),
        json!({"version":2,"enrollment_open":null,"transition_chi":1}),
        json!({"version":2,"enrollment_open":1,"transition_chi":1}),
        json!({"version":2,"transition_chi":-1}),
        json!({"version":3,"transition_chi":1}),
    ] {
        f.put(POLICY_KEY, invalid);
        assert!(policy(&f.view, 43).is_err());
        assert!(process(&f.view, &f.meta, &[]).is_err());
    }
}

#[test]
fn rejected_inputs_leave_budget_and_nonce_for_later_calls() {
    let f = Fixture::new();
    let raws = [
        wire(1, 0, 500),
        wire(1, 1, 401),
        wire(1, 0, 400),
        wire(1, 1, 400),
    ];
    assert!(process(&f.view, &f.meta, &raws).is_err());
    let batch = admit(&f.view, &f.meta, &raws).unwrap();
    let [Ok(first), Err(limit), Err(duplicate), Ok(last)] = batch.as_slice() else {
        panic!("expected two calls and two refusals");
    };
    assert_eq!((first.nonce, last.nonce), (0, 1));
    assert_eq!(
        limit,
        "Invalid transaction in block: Block chi_supplied 901 would exceed the chain's per-block limit of 900 chi"
    );
    assert_eq!(
        duplicate,
        "Invalid transaction in block: Transaction nonce is invalid. Must be greater than 0, got 0"
    );
}

#[test]
fn check_tx_is_independent_and_compares_exact_fee_reservations() {
    let f = Fixture::new();
    let sender = hex::encode(SigningKey::from_bytes(&[1; 32]).verifying_key().to_bytes());
    let balance = format!("currency.balances:{sender}");
    let tx = wire(1, 0, 250);
    f.put("chi_cost.S:value", json!(1000));
    for (value, code) in [
        ("0.249999999999999999", 1),
        ("0.25", 0),
        ("0.250000000000000001", 0),
    ] {
        f.put(&balance, json!({"__fixed__":value}));
        let batch = Batch::for_chain(&f.view, "local").unwrap();
        for _ in 0..2 {
            assert_eq!(batch.check_tx(&tx, false).unwrap().code, code);
        }
        assert_eq!(
            batch.check_tx(&tx, true).unwrap().log,
            "TransactionException: Hybrid authorization required"
        );
    }
}

#[test]
fn a_balance_that_is_no_number_pays_for_nothing() {
    // A state patch can leave one behind. It must not end the application.
    let f = Fixture::new();
    let sender = hex::encode(SigningKey::from_bytes(&[1; 32]).verifying_key().to_bytes());
    f.put("chi_cost.S:value", json!(1000));
    let refusal = || {
        let batch = Batch::for_chain(&f.view, "local").unwrap();
        let refused = batch.check_tx(&wire(1, 0, 250), false).unwrap();
        assert_eq!(refused.code, 1);
        refused.log
    };
    let missing = refusal();
    assert!(missing.contains("balance cannot cover"), "{missing}");
    for value in [json!("x"), json!(true), json!([5]), json!({"a":5})] {
        f.put(&format!("currency.balances:{sender}"), value);
        assert_eq!(
            refusal(),
            "TransactionException: Sender balance is not a number."
        );
    }
}

#[test]
fn accepted_checks_name_the_sender_and_nonce_for_the_mempool() {
    let f = Fixture::new();
    let sender = hex::encode(SigningKey::from_bytes(&[1; 32]).verifying_key().to_bytes());
    f.put(&format!("currency.balances:{sender}"), json!(1000));
    f.put("chi_cost.S:value", json!(1));
    let batch = Batch::for_chain(&f.view, "local").unwrap();
    let accepted = batch.check_tx(&wire(1, 7, 250), false).unwrap();
    assert_eq!(
        (accepted.code, accepted.sender, accepted.nonce),
        (0, sender, 7)
    );
    let refused = batch.check_tx(&wire(1, 7, 1), false).unwrap();
    assert_ne!(refused.code, 0);
    assert_eq!((refused.sender.as_str(), refused.nonce), ("", 0));
}

#[test]
fn pack_only_charges_accepted_bytes_and_chi() {
    let f = Fixture::new();
    let first = wire(1, 0, 500);
    let next = wire(2, 0, 400);
    let size = (first.len() + next.len()) as i64;
    let inputs = vec![
        vec![],
        first.clone(),
        wire(1, 0, 250),
        wire(2, 0, 401),
        next.clone(),
    ];
    let select = |limit| {
        Batch::for_chain(&f.view, "local")
            .unwrap()
            .select(inputs.clone(), limit, &[])
            .unwrap()
    };
    assert!(select(-1).is_empty());
    assert_eq!(select(size - 1), std::slice::from_ref(&first));
    assert_eq!(select(size), [first, next]);
}

#[test]
fn a_held_candidate_never_skips_a_nonce() {
    let f = Fixture::new();
    let (first, second) = (wire(1, 0, 250), wire(1, 1, 250));
    let select = |inputs: &[Vec<u8>], hold: &[bool]| {
        Batch::for_chain(&f.view, "local")
            .unwrap()
            .select(inputs.to_vec(), i64::MAX, hold)
            .unwrap()
    };
    let gap = std::slice::from_ref(&second);
    assert_eq!(select(gap, &[]), gap);
    assert_eq!(select(gap, &[false]), gap);
    assert!(select(gap, &[true]).is_empty());
    let reversed = [second.clone(), first.clone()];
    assert_eq!(
        select(&reversed, &[true, true]),
        std::slice::from_ref(&first)
    );
    assert_eq!(
        select(&[first.clone(), second.clone()], &[true, true]),
        [first, second]
    );
}

#[test]
fn enabled_pool_requires_strict_paid_execution() {
    let f = Fixture::new();
    f.put(
        "_accounts.policy",
        json!({"version":2,"transition_chi":500}),
    );
    f.put("__matrict_pool_id", json!("ab".repeat(32)));
    f.put("__runtime_features.matrict", json!(true));
    assert!(policy(&f.view, 43).unwrap().charge_fees);
    f.put("__runtime_features.zk", json!(true));
    assert!(policy(&f.view, 43).is_err());
    f.put("__runtime_features.zk", json!(false));
    policy(&f.view, 43).unwrap();
    f.put("__runtime_features.matrict", json!(1));
    assert!(policy(&f.view, 43).is_err());
    f.put("__runtime_features.matrict", json!(true));
    f.put(
        "__fee_policy",
        json!({"tx_fee_mode":"free_metered","max_tx_chi":500,"max_block_chi":900}),
    );
    assert!(policy(&f.view, 43).is_err());
    f.put("__runtime_features.matrict", json!(false));
    assert!(!policy(&f.view, 43).unwrap().charge_fees);
}

/// The boundary table pinned by xian-abci `tests/unit/test_fee_policy.py`.
#[test]
fn chi_minimum_boundaries_are_pinned() {
    fn limits(cap: u64, minimums: &str) -> Result<Limits> {
        let fees = format!(
            r#"{{"tx_fee_mode":"paid_metered","max_tx_chi":{cap},"max_block_chi":10000000}}"#
        );
        let (fees, minimums) = (
            decode_stored_value(fees.as_bytes()).unwrap(),
            decode_stored_value(minimums.as_bytes()).unwrap(),
        );
        Limits::from_state(|key| {
            Ok(match key {
                "__fee_policy" => Some(fees.clone()),
                "__chi_minimums" => Some(minimums.clone()),
                _ => None,
            })
        })
    }
    type Sizes = &'static [(usize, u64)];
    let accepted: &[((u64, u64), Sizes)] = &[
        ((1, 1), &[(0, 1), (1, 1), (2, 2)]),
        ((250, 16), &[(0, 250), (4000, 250), (4001, 251)]),
        ((1, 3), &[(10, 4)]),
        ((1, 8_388_608), &[(8_388_608, 1), (8_388_609, 2)]),
        ((1_000_000, 8_388_608), &[(0, 1_000_000)]),
        ((1_000_000, 1), &[(1_000_001, 1_000_001)]),
    ];
    for ((floor, per_chi), cases) in accepted {
        let record = format!(r#"{{"min_tx_chi":{floor},"bytes_per_chi":{per_chi}}}"#);
        let limits = limits(1_000_000, &record).unwrap();
        for (size, chi) in *cases {
            assert_eq!(limits.minimums.required(*size), *chi, "{record} {size}");
        }
    }
    for record in [
        r#"{"min_tx_chi":0,"bytes_per_chi":16}"#,
        r#"{"min_tx_chi":1000001,"bytes_per_chi":16}"#,
        r#"{"min_tx_chi":250,"bytes_per_chi":0}"#,
        r#"{"min_tx_chi":250,"bytes_per_chi":8388609}"#,
        r#"{"min_tx_chi":-1,"bytes_per_chi":16}"#,
        r#"{"min_tx_chi":true,"bytes_per_chi":16}"#,
        r#"{"min_tx_chi":250,"bytes_per_chi":false}"#,
        r#"{"min_tx_chi":{"__big_int__":"18446744073709551616"},"bytes_per_chi":16}"#,
        r#"{"min_tx_chi":250,"bytes_per_chi":{"__big_int__":"18446744073709551632"}}"#,
        r#"{"min_tx_chi":{"__fixed__":"250"},"bytes_per_chi":16}"#,
        r#"{"min_tx_chi":"250","bytes_per_chi":16}"#,
        r#"{"min_tx_chi":250,"bytes_per_chi":16,"extra":0}"#,
        r#"{"min_tx_chi":250}"#,
        "[250,16]",
        "null",
    ] {
        assert!(limits(1_000_000, record).is_err(), "{record}");
    }
    limits(500, r#"{"min_tx_chi":500,"bytes_per_chi":1}"#).unwrap();
    assert!(limits(500, r#"{"min_tx_chi":501,"bytes_per_chi":1}"#).is_err());
}

#[cfg(feature = "test-protocols")]
#[test]
fn a_test_build_runs_test_protocol_two_from_its_height() {
    use xian_vm_core::protocols::{P1, TEST_P2};
    let f = Fixture::new();
    let upgraded = crate::protocol::tests::upgraded(50).encode().replace(
        r#""protocol":3,"components":{"execution_revision":"xvm-execution-23","gas_schedule":"xvm-gas-8-test-3""#,
        r#""protocol":2,"components":{"execution_revision":"xvm-execution-23","gas_schedule":"xvm-gas-8-test-2""#,
    );
    f.put_raw("__execution_policy", &upgraded);
    assert!(std::ptr::eq(policy(&f.view, 49).unwrap().rules, &P1.rules));
    let rules = policy(&f.view, 50).unwrap().rules;
    assert!(std::ptr::eq(rules, &TEST_P2.rules));
    assert_eq!(
        rules.transaction_base_chi,
        P1.rules.transaction_base_chi + 1
    );
}

#[test]
fn an_enrollment_reads_the_listing_of_its_sender() {
    let f = Fixture::new();
    f.put(
        POLICY_KEY,
        json!({"version":2, "transition_chi":500, "enrollment_open":true}),
    );
    let (listed, other) = ("aa".repeat(32), "bb".repeat(32));
    f.put(&format!("_accounts.legacy:{listed}"), json!(true));
    let enroll = |sender: &str| {
        let document = json!({
            "payload": {
                "contract":"_accounts", "function":"enroll", "chi_supplied":500, "sender":sender
            },
            "metadata": {"auth":{}}
        });
        let batch = Batch::for_chain(&f.view, "local").unwrap();
        let refusal = batch.authorize(&document, &Wire::Envelope).err().unwrap();
        refusal.block_message().unwrap()
    };
    assert!(enroll(&other).contains("account is not listed for enrollment"));
    // The listed one goes on to its proofs, which this document does not have.
    assert!(!enroll(&listed).contains("not listed"));
}

#[test]
fn a_pool_refuses_a_policy_that_names_enrollment() {
    let f = Fixture::new();
    f.put(crate::matrict::FLAG, json!(true));
    f.put(POLICY_KEY, json!({"version":2, "transition_chi":500}));
    Limits::read(&f.view).unwrap();
    for open in [true, false] {
        f.put(
            POLICY_KEY,
            json!({"version":2, "transition_chi":500, "enrollment_open":open}),
        );
        let error = Limits::read(&f.view).err().unwrap();
        assert!(format!("{error:#}").contains("strict accounts without enrollment"));
    }
}

fn strict() -> Fixture {
    let f = Fixture::new();
    f.put("chi_cost.S:value", json!(1000));
    f.put(POLICY_KEY, json!({"version":2, "transition_chi":500}));
    f
}

fn keys(seed: u8) -> Vec<u8> {
    let record = authority::tests::record(0, seed);
    ["active", "recovery"]
        .iter()
        .flat_map(|role| [&record[role]["ed25519"], &record[role]["ml_dsa_65"]])
        .flat_map(|key| hex::decode(key.as_str().unwrap()).unwrap())
        .collect()
}

fn address(keys: &[u8]) -> String {
    compact_account::account_address(keys.try_into().unwrap())
}

/// A transfer of the account with the key pairs `seed` and `seed + 1`. The
/// role "opening" gives its first transaction, "transaction" a later one.
fn compact(seed: u8, nonce: u64, budget: u64, role: &str) -> Vec<u8> {
    compact_with(&keys(seed), seed, nonce, budget, role)
}

fn compact_with(keys: &[u8], seed: u8, nonce: u64, budget: u64, role: &str) -> Vec<u8> {
    let payload = json!({
        "sender": address(keys),
        "chain_id":"local", "contract":"currency", "function":"transfer",
        "kwargs":{"amount":1, "to":"bob"}, "chi_supplied":budget, "nonce":nonce
    });
    let frame = hex::decode(authority::tests::proof(seed, 0, &payload, role)).unwrap();
    let body = canonical_json(&payload).unwrap().into_bytes();
    if role == "opening" {
        [compact_account::OPENING_TAG, &frame, keys, &body].concat()
    } else {
        [compact_account::TAG, &frame, &body].concat()
    }
}

#[test]
fn an_opening_needs_no_record_or_exactly_its_own() {
    let f = strict();
    let record = record_key(&address(&keys(1)));
    let (first, second) = (compact(1, 0, 300, "opening"), compact(1, 1, 300, "opening"));
    let both = [first.clone(), second];
    process(&f.view, &f.meta, &both).unwrap();
    // The parent has no record yet, so an ordinary spend must wait a block.
    let early = [first.clone(), compact(1, 1, 300, "transaction")];
    f.refuses(&early, "hybrid account required");
    f.put(&record, authority::tests::record(0, 1));
    process(&f.view, &f.meta, &both).unwrap();
    process(&f.view, &f.meta, &early).unwrap();
    for other in [
        authority::tests::record(1, 1),
        authority::tests::record(1, 5),
        authority::tests::record(0, 5),
    ] {
        f.put(&record, other);
        f.refuses(
            std::slice::from_ref(&first),
            "the account already has other keys",
        );
    }
    f.put(
        POLICY_KEY,
        json!({"version":1, "transition_chi":500, "enrollment_open":true}),
    );
    f.refuses(&[first], "incorrect wire encoding");
}

#[test]
fn an_opening_must_show_money_before_the_node_checks_its_proof() {
    let f = strict();
    let raw = compact(1, 3, 300, "opening");
    let mut forged = raw.clone();
    forged[100] ^= 1;
    let mut bad_keys = keys(1);
    bad_keys[..32].fill(0);
    let no_point = compact_with(&bad_keys, 1, 3, 300, "opening");
    let check = |raw: &[u8]| {
        let batch = Batch::for_chain(&f.view, "local").unwrap();
        batch.check_tx(raw, true).unwrap().log
    };
    for wire in [&raw, &forged, &no_point] {
        let refusal = check(wire);
        assert!(refusal.contains("balance cannot cover"), "{refusal}");
    }
    for keys in [keys(1), bad_keys] {
        f.put(&format!("currency.balances:{}", address(&keys)), json!(1));
    }
    assert_eq!(check(&raw), "");
    assert!(check(&forged).contains("invalid hybrid transaction signature"));
    assert!(check(&no_point).contains("must be canonical and prime order"));
    let ordinary = compact(1, 3, 300, "transaction");
    assert!(check(&ordinary).contains("hybrid account required"));
}

#[test]
fn the_keys_of_an_opening_cost_nothing_but_fill_the_block() {
    let f = strict();
    f.put(
        &record_key(&address(&keys(1))),
        authority::tests::record(0, 1),
    );
    let batch = || Batch::for_chain(&f.view, "local").unwrap();
    let [first, later] = ["opening", "transaction"].map(|role| {
        let raw = compact(1, 0, 300, role);
        let size = raw.len();
        let pack = |limit: usize| batch().select(vec![raw.clone()], limit as i64, &[]);
        assert_eq!(pack(size).unwrap(), std::slice::from_ref(&raw));
        assert!(pack(size - 1).unwrap().is_empty());
        (size, batch().check(&raw).ok().unwrap().minimum)
    });
    assert_eq!(first.1, later.1);
    assert_eq!(first.0, later.0 + compact_account::OPENING_KEY_BYTES);
}

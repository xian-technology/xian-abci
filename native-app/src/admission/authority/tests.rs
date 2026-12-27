use super::RegistryPolicy;
use ed25519_dalek::{Signer, SigningKey};
use libcrux_ml_dsa::ml_dsa_65::{generate_key_pair, sign};
use serde_json::{Value, json};
use sha3::{Digest, Sha3_256};
use xian_fastpath_core::canonical_json;
use xian_vm_core::{VmValue, validator::decode_stored_value};

const STRICT: RegistryPolicy = RegistryPolicy {
    version: 2,
    transition_chi: 500,
    enrollment_open: None,
};
const STRICT_OPEN: RegistryPolicy = RegistryPolicy {
    enrollment_open: Some(true),
    ..STRICT
};
const OPEN: RegistryPolicy = RegistryPolicy {
    version: 1,
    transition_chi: 500,
    enrollment_open: Some(true),
};

fn verify(tx: &Value, current: Option<&VmValue>, policy: &RegistryPolicy) -> anyhow::Result<()> {
    super::verify(tx, current, policy, false)
}

fn pair(seed: u8) -> Value {
    let ed = SigningKey::from_bytes(&[seed; 32]);
    let pq = generate_key_pair([seed; 32]);
    json!({"ed25519":hex::encode(ed.verifying_key().to_bytes()),"ml_dsa_65":hex::encode(pq.verification_key.as_slice())})
}

pub(crate) fn record(epoch: u64, seed: u8) -> Value {
    let epoch = if epoch >= 1 << 53 {
        json!({"__big_int__":epoch.to_string()})
    } else {
        json!(epoch)
    };
    json!({"version":1,"epoch":epoch,"active":pair(seed),"recovery":pair(seed+1)})
}

fn stored(record: &Value) -> VmValue {
    decode_stored_value(&serde_json::to_vec(record).unwrap()).unwrap()
}

// Build a fresh proof from the published transcript, independent of the verifier.
pub(crate) fn proof(seed: u8, epoch: u64, payload: &Value, role: &str) -> String {
    let keys = generate_key_pair([seed; 32]);
    let ed = SigningKey::from_bytes(&[seed; 32]);
    let data = canonical_json(payload).unwrap();
    let message = [
        b"XIAN-ACCOUNT-TX\0\x01\x01".as_slice(),
        &[role.len() as u8],
        role.as_bytes(),
        &epoch.to_be_bytes(),
        ed.verifying_key().as_bytes(),
        keys.verification_key.as_slice(),
        &(data.len() as u32).to_be_bytes(),
        data.as_bytes(),
    ]
    .concat();
    let pq = sign(&keys.signing_key, &message, b"", [0; 32]).unwrap();
    hex::encode(
        [
            b"XIAN-ACCOUNT-AUTH\0\x01\x01".as_slice(),
            &epoch.to_be_bytes(),
            &ed.sign(&message).to_bytes(),
            pq.as_slice(),
        ]
        .concat(),
    )
}

fn call(payload: Value, auth: Value) -> Value {
    json!({"metadata":{"auth":auth,"tx_format":"xian_account_v1"},"payload":payload})
}

fn payload() -> Value {
    json!({"chain_id":"local","contract":"currency","function":"transfer","kwargs":{"to":"é","amount":7},
    "chi_supplied":500,"sender":hex::encode([9;32]),"nonce":2})
}

fn rejected(tx: &Value, current: Option<&VmValue>, policy: &RegistryPolicy, expected: &str) {
    assert_eq!(
        verify(tx, current, policy).unwrap_err().to_string(),
        expected
    );
}

// xian-contracting/tests/fixtures/account_proofs.json: every role, epoch and frame case.
#[test]
fn proofs_match_the_shared_vectors() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../xian-contracting/tests/fixtures/account_proofs.json"
    );
    let vectors: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let keys = super::record::Keys {
        ed: super::decode_hex(vectors["keys"]["ed25519"].as_str().unwrap()).unwrap(),
        pq: super::decode_hex(vectors["keys"]["ml_dsa_65"].as_str().unwrap()).unwrap(),
    };
    for case in vectors["cases"].as_array().unwrap() {
        let mut frame = hex::decode(
            vectors["frames"][case["frame"].as_str().unwrap()]
                .as_str()
                .unwrap(),
        )
        .unwrap();
        if let Some(flip) = case["flip"].as_i64() {
            let index = if flip < 0 {
                frame.len() as i64 + flip
            } else {
                flip
            };
            frame[index as usize] ^= 1;
        }
        let cut = case["truncate"].as_u64().unwrap_or(0) as usize;
        frame.truncate(frame.len() - cut);
        frame.resize(
            frame.len() + case["extend"].as_u64().unwrap_or(0) as usize,
            0,
        );
        let payload = hex::decode(case["payload"].as_str().unwrap()).unwrap();
        let epoch = case["epoch"].as_str().unwrap().parse().unwrap();
        let role =
            xian_vm_core::validator::AccountRole::parse(case["role"].as_str().unwrap()).unwrap();
        let verified = super::signature(&json!(hex::encode(&frame)))
            .is_ok_and(|frame| super::proof(&keys, epoch, role, &payload, &frame));
        assert_eq!(
            verified,
            case["valid"].as_bool().unwrap(),
            "{}",
            case["name"]
        );
    }
}

#[test]
fn active_signature_binds_both_components_to_the_committed_epoch_and_payload() {
    let state = stored(&record(u64::MAX, 1));
    let payload = payload();
    let auth = json!({"scheme":"ed25519_ml_dsa_65_v1","signature":proof(1,u64::MAX,&payload,"transaction")});
    let mut tx = call(payload, auth);
    verify(&tx, Some(&state), &STRICT).unwrap();
    rejected(&tx, None, &STRICT, "hybrid account required");
    rejected(
        &tx,
        Some(&stored(&record(0, 1))),
        &STRICT,
        "invalid hybrid transaction signature",
    );
    tx["payload"]["nonce"] = json!(3);
    rejected(
        &tx,
        Some(&state),
        &STRICT,
        "invalid hybrid transaction signature",
    );
    tx["metadata"]["auth"]["scheme"] = json!("other");
    rejected(&tx, Some(&state), &STRICT, "hybrid account required");
    tx["metadata"]["auth"]["more"] = json!(false);
    rejected(&tx, None, &STRICT, "unexpected or missing fields");
}

fn transition(operation: &str, epoch: u64) -> Value {
    transition_signed_by(operation, epoch, 8)
}

fn transition_signed_by(operation: &str, epoch: u64, legacy_seed: u8) -> Value {
    let mut payload = payload();
    payload["contract"] = json!("_accounts");
    payload["function"] = json!(operation);
    let next = record(epoch, 3);
    if operation == "create" {
        let mut hash = Sha3_256::new();
        hash.update(b"XIAN_ACCOUNT_ADDRESS_V1\0");
        for role in ["active", "recovery"] {
            for field in ["ed25519", "ml_dsa_65"] {
                hash.update(hex::decode(next[role][field].as_str().unwrap()).unwrap());
            }
        }
        payload["sender"] = json!(hex::encode(hash.finalize()));
    }
    let old = SigningKey::from_bytes(&[legacy_seed; 32]);
    if operation == "enroll" {
        payload["sender"] = json!(hex::encode(old.verifying_key().to_bytes()));
    }
    payload["kwargs"] = json!({"record":next});
    let active = proof(3, epoch, &payload, "new_active");
    let recovery = proof(4, epoch, &payload, "new_recovery");
    let mut auth = json!({"recovery_proof":recovery});
    if operation == "create" {
        auth["scheme"] = json!("xian_account_create_v1");
        auth["signature"] = json!(active);
    } else {
        auth["active_proof"] = json!(active);
        if operation == "enroll" {
            let data = canonical_json(&payload).unwrap();
            let message = [
                b"XIAN-ACCOUNT-ENROLL\0\x01\x01".as_slice(),
                &(data.len() as u32).to_be_bytes(),
                data.as_bytes(),
            ]
            .concat();
            auth["scheme"] = json!("ed25519_enroll_v1");
            auth["signature"] = json!(hex::encode(old.sign(&message).to_bytes()));
        } else {
            auth["scheme"] = json!("ed25519_ml_dsa_65_v1");
            auth["signature"] = json!(proof(2, epoch - 1, &payload, "authority"));
        }
    }
    call(payload, auth)
}

#[test]
fn a_strict_account_needs_no_registration() {
    for policy in [&STRICT, &STRICT_OPEN] {
        rejected(
            &transition("create", 0),
            None,
            policy,
            "a new account needs no registration, its first transaction carries its keys",
        );
    }
}

#[test]
fn new_accounts_use_self_certification_or_open_enrollment() {
    let create = transition("create", 0);
    let enroll = transition("enroll", 0);
    verify(&create, None, &OPEN).unwrap();
    verify(&enroll, None, &OPEN).unwrap();
    assert!(verify(&enroll, None, &STRICT).is_err());
    let existing = stored(&record(0, 1));
    assert!(verify(&create, Some(&existing), &OPEN).is_err());
    assert!(verify(&enroll, Some(&existing), &OPEN).is_err());
}

#[test]
fn replacement_requires_recovery_authority_and_both_new_proofs() {
    let current = stored(&record(u64::MAX - 1, 1));
    for operation in ["recover", "rotate"] {
        let tx = transition(operation, u64::MAX);
        verify(&tx, Some(&current), &STRICT).unwrap();
        rejected(
            &tx,
            None,
            &STRICT,
            "invalid account transition for current authority",
        );
        rejected(
            &tx,
            Some(&stored(&record(u64::MAX, 1))),
            &STRICT,
            "invalid next key epoch",
        );
        let mut signed_by_active = tx.clone();
        signed_by_active["metadata"]["auth"]["signature"] =
            json!(proof(1, u64::MAX - 1, &tx["payload"], "authority"));
        assert!(verify(&signed_by_active, Some(&current), &STRICT).is_err());
        for (field, expected) in [
            ("signature", "invalid current recovery authority"),
            ("active_proof", "invalid active possession proof"),
            ("recovery_proof", "invalid recovery possession proof"),
        ] {
            let mut changed = tx.clone();
            changed["metadata"]["auth"][field] =
                json!(proof(3, u64::MAX, &tx["payload"], "transaction"));
            rejected(&changed, Some(&current), &STRICT, expected);
        }
    }
}

#[test]
fn replacement_proof_checks_freshness_before_possession() {
    let current = stored(&record(0, 2));
    let mut tx = transition("rotate", 1);
    // The current recovery key signs correctly but is reused as next active.
    tx["metadata"]["auth"]["signature"] = json!(proof(3, 0, &tx["payload"], "authority"));
    tx["metadata"]["auth"]["active_proof"] = json!("00".repeat(3401));
    rejected(
        &tx,
        Some(&current),
        &STRICT,
        "replacement keys must be fresh",
    );
}

#[test]
fn the_two_roles_cannot_share_even_one_component() {
    use super::record::Record;
    let original = record(0, 1);
    let next = record(1, 3);
    let current = Record::parse(&stored(&original)).unwrap();
    let roles = ["active", "recovery"];
    for field in ["ed25519", "ml_dsa_65"] {
        let mut repeated = original.clone();
        repeated["active"][field] = repeated["recovery"][field].clone();
        assert!(Record::parse(&stored(&repeated)).is_err());
        for old in roles {
            for new in roles {
                let mut reused = next.clone();
                reused[new][field] = original[old][field].clone();
                let proposed = Record::parse(&stored(&reused)).unwrap();
                assert!(current.check_replacement(&proposed).is_err());
            }
        }
    }
}

#[test]
fn record_grammar_requires_canonical_keys_and_unsigned_integer_fields() {
    use super::record::Record;
    let original = record(0, 1);
    let rejects = |value: &Value| assert!(Record::parse(&stored(value)).is_err());
    rejects(&json!([]));
    let mut extra = original.clone();
    extra["alias"] = json!("extra");
    rejects(&extra);
    for epoch in [
        json!(-1),
        json!(false),
        json!({"__big_int__":"18446744073709551616"}),
    ] {
        let mut invalid = original.clone();
        invalid["epoch"] = epoch;
        rejects(&invalid);
    }
    let mut wrong = original.clone();
    wrong["version"] = json!(true);
    rejects(&wrong);
    for key in [
        json!(false),
        json!(""),
        json!("00".repeat(32)),
        json!("AA".repeat(32)),
    ] {
        let mut invalid = original.clone();
        invalid["active"]["ed25519"] = key;
        rejects(&invalid);
    }
    let mut missing = original;
    missing["active"]
        .as_object_mut()
        .unwrap()
        .remove("ml_dsa_65");
    missing["active"]["other"] = json!(null);
    rejects(&missing);
}

#[test]
fn transitions_bind_policy_budget_account_and_authentication_fields() {
    let tx = transition("create", 0);
    verify(&tx, None, &OPEN).unwrap();
    let unaffordable = RegistryPolicy {
        transition_chi: 501,
        ..OPEN
    };
    assert!(verify(&tx, None, &unaffordable).is_err());
    let mut changed = tx.clone();
    changed["metadata"]["auth"]["active_proof"] = tx["metadata"]["auth"]["signature"].clone();
    assert!(verify(&changed, None, &OPEN).is_err());
    let mut changed = tx.clone();
    changed["metadata"]["auth"]["scheme"] = json!("ed25519_ml_dsa_65_v1");
    assert!(verify(&changed, None, &OPEN).is_err());
    let mut changed = tx.clone();
    changed["payload"]["sender"] = json!("aa".repeat(32));
    assert!(verify(&changed, None, &OPEN).is_err());
    let mut changed = tx;
    changed["payload"]["kwargs"]["extra"] = json!(1);
    assert!(verify(&changed, None, &OPEN).is_err());
}

#[test]
fn legacy_enrollment_starts_at_zero_with_two_fresh_keys() {
    rejected(
        &transition("enroll", 1),
        None,
        &OPEN,
        "invalid next key epoch",
    );
    for seed in [3, 4] {
        let reused = transition_signed_by("enroll", 0, seed);
        rejected(&reused, None, &OPEN, "replacement keys must be fresh");
    }
}

#[test]
fn a_strict_network_enrolls_only_listed_accounts_while_it_is_open() {
    const UNAVAILABLE: &str = "legacy enrollment is unavailable";
    let enroll = transition("enroll", 0);
    super::verify(&enroll, None, &STRICT_OPEN, true).unwrap();
    rejected(
        &enroll,
        None,
        &STRICT_OPEN,
        "account is not listed for enrollment",
    );
    let closed = RegistryPolicy {
        enrollment_open: Some(false),
        ..STRICT
    };
    for policy in [&STRICT, &closed] {
        let error = super::verify(&enroll, None, policy, true).unwrap_err();
        assert_eq!(error.to_string(), UNAVAILABLE);
    }
    // The record ends it: a second enrollment, even with the old key, is refused.
    let error = super::verify(&enroll, Some(&stored(&record(0, 3))), &STRICT_OPEN, true);
    assert_eq!(
        error.unwrap_err().to_string(),
        "invalid account transition for current authority"
    );
    // Being listed gives no other operation and no weaker check.
    assert!(super::verify(&transition("rotate", 1), None, &STRICT_OPEN, true).is_err());
    let reused = transition_signed_by("enroll", 0, 3);
    let error = super::verify(&reused, None, &STRICT_OPEN, true).unwrap_err();
    assert_eq!(error.to_string(), "replacement keys must be fresh");
}

#[test]
fn signed_legacy_enrollment_requires_the_original_sender() {
    let mut tx = transition("enroll", 0);
    tx["payload"]["sender"] = json!(hex::encode(
        SigningKey::from_bytes(&[7; 32]).verifying_key().as_bytes()
    ));
    rejected(&tx, None, &OPEN, "Signature was forged or corrupt");
    tx["metadata"]["auth"]["scheme"] = json!("other");
    rejected(&tx, None, &OPEN, "invalid enrollment scheme");
}

// A rejection is part of the finalized reply. Match account_registry.py even
// when several checks would reject the same decoded transaction.
#[test]
fn authorization_refusals_follow_reference_order() {
    let current = stored(&record(0, 1));
    let mut tx = transition("rotate", 1);
    tx["payload"]["kwargs"]["record"] = record(1, 1);
    rejected(
        &tx,
        Some(&current),
        &STRICT,
        "invalid current recovery authority",
    );
    tx["metadata"]["auth"]["scheme"] = json!("other");
    rejected(&tx, Some(&current), &STRICT, "invalid authority scheme");
    tx["metadata"]["auth"]["recovery_proof"] = json!("00");
    rejected(
        &tx,
        Some(&current),
        &STRICT,
        "invalid canonical hex or length",
    );
    tx["payload"]["kwargs"]["record"]["epoch"] = json!(5);
    rejected(&tx, Some(&current), &STRICT, "invalid next key epoch");
    tx["payload"]["kwargs"]["record"]["epoch"] = json!(-1);
    rejected(
        &tx,
        Some(&current),
        &STRICT,
        "expected unsigned 64-bit integer",
    );
    tx["payload"]["kwargs"]["record"]["active"]["ed25519"] = json!("00".repeat(32));
    rejected(
        &tx,
        Some(&current),
        &STRICT,
        "Ed25519 key must be canonical and prime order",
    );
    tx["metadata"]["auth"]["unknown"] = json!(true);
    rejected(&tx, Some(&current), &STRICT, "unexpected or missing fields");
    tx["payload"]["function"] = json!("enroll");
    rejected(
        &tx,
        Some(&current),
        &STRICT,
        "legacy enrollment is unavailable",
    );
    tx["payload"]["chi_supplied"] = json!(1);
    rejected(
        &tx,
        Some(&current),
        &STRICT,
        "insufficient registry chi budget",
    );
    tx["payload"]["function"] = json!("other");
    rejected(
        &tx,
        Some(&current),
        &STRICT,
        "unsupported registry operation",
    );
}

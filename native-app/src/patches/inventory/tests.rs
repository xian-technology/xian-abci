use super::*;
use serde_json::json;
use tempfile::tempdir;
use xian_vm_core::validator::encode_stored_value;

// Python StatePatchManager._load_bundle_file and _hash_from_execution_payload
// with proposal 88 and emergency=True. Keep both inputs deliberately unsorted.
const RAW: &str = r#"{
    "version":1,"patch_id":"a_0-hash","activation_height":63,
    "summary":"déjà 😀","extra":"unhashed",
    "changes":[
        {"key":"z.key","value":{"z":"\u007f","a":{"__big_int__":"9007199254740992"}},"extra":false},
        {"key":"n.key","value":{"__fixed__":"1.75"},"comment":"©"},
        {"key":"a.delete"}
    ]
}"#;

const SOURCE: &str = r#"{"version":1,"patch_id":"abc","activation_height":1,
    "chain_id":"local", "governance_contract":"council", "uri":"local://patch",
    "changes":[{"key":"con_test.__source__","value":"@export\ndef check():\n    return 17\n","comment":"new 😀"}]}"#;

#[test]
fn hashes_sorted_json_but_hands_the_store_typed_values() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("test.json");
    fs::write(&path, RAW).unwrap();
    let inventory = Inventory::load(&path).unwrap();
    let b = inventory.get("a_0-hash").unwrap();
    assert_eq!(b.governance_contract, "governance");
    assert_eq!(b.chain_id, None);
    assert_eq!(b.activation_height, 63);
    assert_eq!(
        b.bundle_hash,
        "a27a342e1437b2835a0a7c98d1ceabc02052570fa86fe9116fc2aceb44a4cf7d"
    );
    assert_eq!(
        b.execution_hash(88, true),
        "ce326a61cca4f6c0711d38e895a59e2f05f169c830a109bc291270a995d1a1c6"
    );
    assert_eq!(b.changes[0], ("a.delete".into(), VmValue::None));
    assert_eq!(
        encode_stored_value(&b.changes[1].1).unwrap(),
        br#"{"__fixed__":"1.75"}"#
    );
    assert_eq!(
        encode_stored_value(&b.changes[2].1).unwrap(),
        br#"{"a":{"__big_int__":"9007199254740992"},"z":"\u007f"}"#
    );
}

#[test]
fn source_hashes_authored_text_then_execution_hashes_compiled_artifacts() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("contract.json"), SOURCE).unwrap();
    let inventory = Inventory::load(dir.path()).unwrap();
    let b = inventory.get("abc").unwrap();
    assert_eq!(b.governance_contract, "council");
    assert_eq!(b.chain_id.as_deref(), Some("local"));
    assert_eq!(
        b.bundle_hash,
        "542d623ec0f032ba0c7ebec62d720e5db9e566cd790e8f5c181c21c807ad2767"
    );
    assert_eq!(
        b.execution_hash(88, true),
        "809fb0ac24c8d335972f88b6252049014a8315d2623f88a05396e698e5c4c6b9"
    );
    assert_eq!(
        b.changes[0],
        (
            "con_test.__source__".into(),
            VmValue::String("@export\ndef check():\n    return 17".into())
        )
    );
    assert_eq!(b.changes[1].0, "con_test.__xian_ir_v1__");
    let VmValue::String(ir) = &b.changes[1].1 else {
        panic!()
    };
    assert_eq!(
        hex::encode(Sha256::digest(ir)),
        "150e78036fab8d1221da9a0a6e5058204cc7d1b82b3190baa61146d3e713cfda"
    );
}

#[test]
fn loading_is_atomic_and_ignores_non_bundles() {
    let dir = tempdir().unwrap();
    let home = dir.path();
    assert!(
        Inventory::load(&home.join("missing"))
            .unwrap()
            .get("abc")
            .is_none()
    );
    fs::write(home.join("README"), "ignored").unwrap();
    fs::write(home.join("one.json"), RAW).unwrap();
    let inventory = Inventory::load(home).unwrap();
    assert!(inventory.get("a_0-hash").is_some());
    fs::write(home.join("two.json"), RAW).unwrap();
    assert!(Inventory::load(home).is_err());
    fs::write(
        home.join("two.json"),
        SOURCE.replace("return 17", "return ("),
    )
    .unwrap();
    assert!(Inventory::load(home).is_err());
}

#[test]
fn invalid_bundle_fields_fail_at_load() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("test.json");
    for (field, invalid) in [
        ("version", json!(true)),
        ("version", json!(2)),
        ("activation_height", json!(0)),
        ("activation_height", json!(-1)),
        ("activation_height", json!(false)),
        ("patch_id", json!("ab")),
        ("patch_id", json!("A01")),
        ("patch_id", json!("_01")),
        ("patch_id", json!("a/b")),
        ("patch_id", json!("a".repeat(129))),
        ("governance_contract", json!("")),
        ("chain_id", json!("")),
        ("chain_id", json!(1)),
        ("changes", json!(false)),
        ("changes", json!([])),
        ("changes", json!([1])),
        ("changes", json!([{"key":""}])),
        ("changes", json!([{"key":"a.x"},{"key":"a.x"}])),
        (
            "changes",
            json!([{"key":"a.x","value":{"__big_int__":"1"}}]),
        ),
        ("changes", json!([{"key":"a.__source__","value":false}])),
        ("changes", json!([{"key":"a.__code__"}])),
    ] {
        let mut payload: serde_json::Value = serde_json::from_str(RAW).unwrap();
        payload[field] = invalid;
        fs::write(&path, payload.to_string()).unwrap();
        assert!(Inventory::load(&path).is_err(), "{payload}");
    }
}

#[test]
fn generated_ir_comment_uses_original_metadata_order() {
    let dir = tempdir().unwrap();
    let raw = SOURCE.replace("\"new 😀\"", r#"{"z":[null, true, "é"],"a":1}"#);
    fs::write(dir.path().join("contract.json"), raw).unwrap();
    let inventory = Inventory::load(dir.path()).unwrap();
    let b = inventory.get("abc").unwrap();
    assert_eq!(
        b.execution_hash(88, true),
        "b34988657c48b86af109e62060dbc744ff14e4ae9cb4235b3ce00c4c9d1fdbe7"
    );
}

#[test]
fn patch_metadata_stays_untyped() {
    // Metadata may contain wrapper-shaped objects. Already-decoded VM types
    // and non-text keys have no representation in the original JSON tree.
    assert!(wire::json(&VmValue::Bytes(vec![1])).is_err());
    assert!(wire::json(&VmValue::Dict(vec![(VmValue::None, VmValue::None)])).is_err());
    let dir = tempdir().unwrap();
    let path = dir.path().join("test.json");
    let id = "1".repeat(128);
    let payload = RAW.replace("a_0-hash", &id).replace("\"unhashed\"", "-0");
    fs::write(&path, &payload).unwrap();
    assert!(Inventory::load(&path).is_err());
    fs::write(&path, payload.replace("-0", "0")).unwrap();
    assert!(Inventory::load(&path).unwrap().get(&id).is_some());
}

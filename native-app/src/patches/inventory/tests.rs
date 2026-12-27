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

/// A chain that applied nothing yet.
fn never(_: &str) -> Result<Option<String>> {
    Ok(None)
}

fn change(bundle: &Bundle, index: usize) -> (String, VmValue) {
    let plan = bundle.plan.as_ref().unwrap();
    let (key, value) = plan.changes.iter().nth(index).unwrap();
    (key.clone(), value.clone())
}

#[test]
fn hashes_sorted_json_but_hands_the_store_typed_values() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("test.json");
    fs::write(&path, RAW).unwrap();
    let inventory = Inventory::load(&path, never).unwrap();
    let b = inventory.get("a_0-hash").unwrap();
    assert_eq!(b.governance_contract, "governance");
    assert_eq!(b.chain_id, None);
    assert_eq!(b.activation_height, 63);
    assert_eq!(
        b.bundle_hash,
        "a27a342e1437b2835a0a7c98d1ceabc02052570fa86fe9116fc2aceb44a4cf7d"
    );
    assert_eq!(
        b.execution_hash(b.plan.as_ref().unwrap(), 88, true),
        "ce326a61cca4f6c0711d38e895a59e2f05f169c830a109bc291270a995d1a1c6"
    );
    assert_eq!(change(b, 0), ("a.delete".into(), VmValue::None));
    assert_eq!(
        encode_stored_value(&change(b, 1).1).unwrap(),
        br#"{"__fixed__":"1.75"}"#
    );
    assert_eq!(
        encode_stored_value(&change(b, 2).1).unwrap(),
        br#"{"a":{"__big_int__":"9007199254740992"},"z":"\u007f"}"#
    );
}

#[test]
fn source_hashes_authored_text_then_execution_hashes_compiled_artifacts() {
    let dir = tempdir().unwrap();
    fs::write(dir.path().join("contract.json"), SOURCE).unwrap();
    let inventory = Inventory::load(dir.path(), never).unwrap();
    let b = inventory.get("abc").unwrap();
    assert_eq!(b.governance_contract, "council");
    assert_eq!(b.chain_id.as_deref(), Some("local"));
    assert_eq!(
        b.bundle_hash,
        "542d623ec0f032ba0c7ebec62d720e5db9e566cd790e8f5c181c21c807ad2767"
    );
    assert_eq!(
        b.execution_hash(b.plan.as_ref().unwrap(), 88, true),
        "809fb0ac24c8d335972f88b6252049014a8315d2623f88a05396e698e5c4c6b9"
    );
    assert_eq!(
        change(b, 0),
        (
            "con_test.__source__".into(),
            VmValue::String("@export\ndef check():\n    return 17".into())
        )
    );
    assert_eq!(change(b, 1).0, "con_test.__xian_ir_v1__");
    let VmValue::String(ir) = &change(b, 1).1 else {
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
        Inventory::load(&home.join("missing"), never)
            .unwrap()
            .get("abc")
            .is_none()
    );
    fs::write(home.join("README"), "ignored").unwrap();
    fs::write(home.join("one.json"), RAW).unwrap();
    let inventory = Inventory::load(home, never).unwrap();
    assert!(inventory.get("a_0-hash").is_some());
    fs::write(home.join("two.json"), RAW).unwrap();
    assert!(Inventory::load(home, never).is_err());
    fs::write(
        home.join("two.json"),
        SOURCE.replace("return 17", "return ("),
    )
    .unwrap();
    assert!(Inventory::load(home, never).is_err());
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
        ("changes", json!([{"key":"time_checkpoints.keeper_ready"}])),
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
        assert!(Inventory::load(&path, never).is_err(), "{payload}");
    }
}

#[test]
fn source_comments_reject_all_non_text_values() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("contract.json");
    for comment in [
        r#"{"z":2,"a":1}"#,
        r#"{"a":1,"z":2}"#,
        r#"[{"a":1}]"#,
        "0",
        "false",
        "null",
    ] {
        fs::write(&path, SOURCE.replace("\"new 😀\"", comment)).unwrap();
        let err = Inventory::load(&path, never).err().expect(comment);
        assert!(format!("{err:#}").contains("comment"));
    }
}

#[test]
fn omitted_and_empty_source_comments_have_the_same_hashes() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("contract.json");
    for comment in ["", r#","comment":"""#] {
        fs::write(&path, SOURCE.replace(r#","comment":"new 😀""#, comment)).unwrap();
        let inventory = Inventory::load(&path, never).unwrap();
        let b = inventory.get("abc").unwrap();
        assert_eq!(
            b.bundle_hash,
            "2d0000d48265f7f0b4ba5ffa058951c2abb140bce0c4a6c3f4caf296ce84632b"
        );
        assert_eq!(
            b.execution_hash(b.plan.as_ref().unwrap(), 88, true),
            "5ff3a33f0404099cdbd963a6252a6718fff158f7c2d5e377eb2e969fc1efa7d1"
        );
    }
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
    let payload = RAW
        .replace("a_0-hash", &id)
        .replace("\"©\"", r#"{"reason":"metadata"}"#)
        .replace("\"unhashed\"", "-0");
    fs::write(&path, &payload).unwrap();
    assert!(Inventory::load(&path, never).is_err());
    fs::write(&path, payload.replace("-0", "0")).unwrap();
    assert!(Inventory::load(&path, never).unwrap().get(&id).is_some());
}

#[test]
fn a_source_that_no_call_could_load_is_refused_at_startup() {
    let dir = tempdir().unwrap();
    let load = |code: &str| {
        let source = format!("{code}\n@export\ndef ping():\n    return 1\n");
        let bundle = json!({"version":1,"patch_id":"abc","activation_height":1,
            "changes":[{"key":"governance.__source__","value":source}]});
        fs::write(dir.path().join("patch.json"), bundle.to_string()).unwrap();
        Inventory::load(dir.path(), never).map(|_| ())
    };
    load("rate = 1 // 1").unwrap();
    // Only the chain knows these values, so the inventory cannot refuse them.
    load("state = Variable()\nrate = 1 // state.get()").unwrap();
    load("assert ctx.submission_name is None").unwrap();
    for (code, reason) in [
        ("rate = 1 // 0", "division by zero"),
        (
            "big = [0] * 10000\nwhile True:\n    big = sorted(big)",
            "Out of chi.",
        ),
    ] {
        let error = format!("{:#}", load(code).unwrap_err());
        assert!(
            error.ends_with(&format!(
                "invalid source patch for governance: contract cannot load: {reason}"
            )),
            "{error}"
        );
    }
}

#[test]
fn an_applied_file_is_not_judged_again() {
    let dir = tempdir().unwrap();
    // This release refuses the file, as one with a stricter compiler would.
    let refused = SOURCE.replace("return 17", "return (");
    fs::write(dir.path().join("patch.json"), &refused).unwrap();
    let load = |hash: Option<&str>| {
        let hash = hash.map(str::to_owned);
        Inventory::load(dir.path(), move |id| {
            assert_eq!(id, "abc");
            Ok(hash.clone())
        })
    };
    // Computed by StatePatchManager for the same file.
    let recorded = "625adf6eda3413ae9e61ef22b23534ce73d95b09220f19e01cf2f4469d646759";
    let inventory = load(Some(recorded)).unwrap();
    let bundle = inventory.get("abc").unwrap();
    assert_eq!(bundle.bundle_hash, recorded);
    assert_eq!(bundle.authored_count, 1);
    assert!(bundle.plan.is_none());
    // Not applied, or applied with other content: judged as always.
    for other in [None, Some("00")] {
        assert!(load(other).is_err());
    }
    assert!(Inventory::load(dir.path(), |_| bail!("unreadable state")).is_err());
}

#[test]
fn a_bundle_cannot_contain_an_import_cycle() {
    let dir = tempdir().unwrap();
    let load = |contracts: &[(&str, &str)]| {
        let changes: Vec<_> = contracts
            .iter()
            .map(|(name, import)| {
                let source = format!("import {import}\n@export\ndef ping():\n    return 1\n");
                json!({"key": format!("{name}.__source__"), "value": source})
            })
            .collect();
        let bundle = json!({"version":1,"patch_id":"abc","activation_height":1,"changes":changes});
        fs::write(dir.path().join("patch.json"), bundle.to_string()).unwrap();
        Inventory::load(dir.path(), never).map(|_| ())
    };
    // Only the chain knows what a contract outside the bundle imports.
    load(&[("con_a", "con_b")]).unwrap();
    let error = format!(
        "{:#}",
        load(&[("con_a", "con_b"), ("con_b", "con_a")]).unwrap_err()
    );
    assert!(
        error.ends_with("import graph contains a cycle: con_a -> con_b -> con_a"),
        "{error}"
    );
}

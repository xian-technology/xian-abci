use super::*;
use crate::system::tests::fixture;

fn meta() -> BlockMeta {
    BlockMeta {
        height: V::Int(8.into()),
        hash: V::String("ab".repeat(32)),
        chain_id: V::String("local".into()),
        nanos: 1_800_000_000_000_000_000,
    }
}

fn status(view: &StateView, status: &str) {
    write(
        view,
        "governance.patches:patch:status",
        V::String(status.into()),
    )
    .unwrap();
}

#[test]
fn only_active_approved_records_require_a_bundle() {
    let v = fixture();
    let inventory = Inventory::default();
    let apply = |height| inventory.apply(&v, height, &meta());
    let key = "governance.scheduled_patches:8:patch";
    write(&v, key, V::Bool(true)).unwrap();
    for state in ["pending", "rejected", "applied"] {
        status(&v, state);
        assert_eq!(apply(8).unwrap(), 0);
    }
    status(&v, "approved");
    apply(7).unwrap();
    apply(8).unwrap_err();
    apply(80).unwrap();
    for flag in [V::Bool(false), V::Int(0.into()), V::None] {
        write(&v, key, flag).unwrap();
        apply(8).unwrap();
    }
}

use serde_json::{Value, json};
use std::fs;

fn inventory(bundles: Vec<Value>) -> Inventory {
    let dir = tempfile::tempdir().unwrap();
    for (i, bundle) in bundles.iter().enumerate() {
        let path = dir.path().join(format!("{i}.json"));
        fs::write(path, bundle.to_string()).unwrap();
    }
    Inventory::load(dir.path(), |_| Ok(None)).unwrap()
}

fn bundle(id: &str, changes: Value) -> Value {
    json!({
        "version":1,"patch_id":id,"activation_height":8,"chain_id":"local",
        "changes":changes,
    })
}

fn approve(view: &StateView, inventory: &Inventory, id: &str) {
    let hash = inventory.get(id).unwrap().bundle_hash.clone();
    write(
        view,
        &format!("governance.scheduled_patches:8:{id}"),
        V::Bool(true),
    )
    .unwrap();
    for (field, value) in [
        ("status", V::String("approved".into())),
        ("proposal_id", V::Int(31.into())),
        ("activation_height", V::Int(8.into())),
        ("bundle_hash", V::String(hash)),
    ] {
        write(view, &format!("governance.patches:{id}:{field}"), value).unwrap();
    }
}

#[test]
fn same_height_approvals_are_snapshotted_before_writes_and_applied_in_id_order() {
    let v = fixture();
    let inv = inventory(vec![
        bundle("zeta", json!([{"key":"sample.value","value":2}])),
        bundle(
            "alpha",
            json!([
                {"key":"governance.patches:zeta:status","value":"cancelled"},
                {"key":"sample.value","value":1},
                {"key":"sample.remove","value":null}
            ]),
        ),
    ]);
    write(&v, "sample.remove", V::Bool(true)).unwrap();
    approve(&v, &inv, "zeta");
    approve(&v, &inv, "alpha");
    assert_eq!(inv.apply(&v, 8, &meta()).unwrap(), 0);
    assert_eq!(get(&v, "sample.value").unwrap(), V::Int(2.into()));
    assert!(!v.contains("sample.remove").unwrap());
    assert_eq!(
        get(&v, "governance.patches:zeta:status").unwrap(),
        V::String("applied".into())
    );
    assert_eq!(
        get(&v, "governance.patches:zeta:applied_at_nanos").unwrap(),
        V::Int(meta().nanos.into())
    );
    assert_eq!(
        get(&v, "governance.patches:zeta:applied_block_hash").unwrap(),
        meta().hash
    );
}

#[test]
fn a_matching_hash_does_not_override_the_bundle_target() {
    for (field, wrong) in [
        ("chain_id", json!("elsewhere")),
        ("governance_contract", json!("foreign")),
        ("activation_height", json!(9)),
    ] {
        let mut file = bundle("patch", json!([{"key":"sample.value","value":1}]));
        file[field] = wrong;
        let inv = inventory(vec![file]);
        let v = fixture();
        approve(&v, &inv, "patch");
        inv.apply(&v, 8, &meta()).unwrap_err();
        assert!(!v.contains("sample.value").unwrap());
    }
}

#[test]
fn incomplete_or_inconsistent_approval_prevents_all_writes() {
    let inv = inventory(vec![
        bundle("alpha", json!([{"key":"sample.value","value":1}])),
        bundle("zeta", json!([{"key":"sample.value","value":2}])),
    ]);
    for (field, wrong) in [
        ("proposal_id", V::None),
        ("activation_height", V::Int(9.into())),
        ("bundle_hash", V::String("bad".into())),
    ] {
        let v = fixture();
        approve(&v, &inv, "alpha");
        approve(&v, &inv, "zeta");
        write(&v, &format!("governance.patches:zeta:{field}"), wrong).unwrap();
        inv.apply(&v, 8, &meta()).unwrap_err();
        assert!(!v.contains("sample.value").unwrap());
        assert_eq!(
            get(&v, "governance.patches:alpha:status").unwrap(),
            V::String("approved".into())
        );
    }
}

#[test]
fn a_patch_that_would_close_an_import_cycle_is_rejected_and_the_block_continues() {
    let source = |import: &str| format!("import {import}\n@export\ndef f():\n    return 1\n");
    let change = |name: &str, import: &str| json!([{"key": format!("{name}.__source__"), "value": source(import)}]);
    let inv = inventory(vec![
        bundle("alpha", change("con_a", "con_b")),
        bundle("beta", change("con_b", "con_a")),
        bundle("gamma", change("con_c", "con_a")),
    ]);
    let v = fixture();
    for id in ["alpha", "beta", "gamma"] {
        approve(&v, &inv, id);
        assert_eq!(applied(&v, id).unwrap(), None);
    }

    assert_eq!(inv.apply(&v, 8, &meta()).unwrap(), 0);

    let status = |id| get(&v, &format!("governance.patches:{id}:status")).unwrap();
    assert_eq!(status("beta"), V::String("rejected".into()));
    assert_eq!(applied(&v, "beta").unwrap(), None);
    assert!(!v.contains("con_b.__source__").unwrap());
    assert!(
        !v.contains("governance.patches:beta:execution_hash")
            .unwrap()
    );
    for (id, name) in [("alpha", "con_a"), ("gamma", "con_c")] {
        let hash = &inv.get(id).unwrap().bundle_hash;
        assert_eq!(applied(&v, id).unwrap().as_ref(), Some(hash));
        assert!(v.contains(&format!("{name}.__source__")).unwrap());
    }
}

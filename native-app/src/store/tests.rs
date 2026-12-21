use super::*;
use tempfile::{TempDir, tempdir};

// Captured from xian.state_root.StateRootCache and stage_latest_block's
// stored_bytes. The keys exercise all node inclusions and one exclusion.
const GENESIS: &[u8] = br#"{"hash":"b9dd0c051329243cf6511fe819e44b214dd7a8608b0b78c6eebb1f05c3beeedf","height":0,"nanos":{"__big_int__":"1823111111999999999"}}"#;
const FIRST: &[u8] = br#"{"hash":"095bbf5fbf3a8368ec99d3db960d4e7ded568db0431aea638809c500fb6382ce","height":1,"nanos":{"__big_int__":"1823111112000000000"},"consensus_block_id":"dededededededededededededededededededededededededededededededede"}"#;
const TIME: u64 = 1823111112000000000;
const ID: [u8; 32] = [0xde; 32];

const KEYS: [&str; 9] = [
    "__execution_policy",
    "__fee_policy",
    "__chi_minimums",
    "__evidence_policy",
    "__matrict_pool_id",
    "__n.sender:",
    "__runtime_features.feature",
    "__pn.sender:",
    "currency.balances:abc",
];

fn genesis() -> TempDir {
    let dir = tempdir().unwrap();
    let env = LmdbEnv::open(dir.path(), OPTIONS).unwrap();
    env.write(|txn| {
        for (i, key) in KEYS.iter().enumerate() {
            txn.put(key.as_bytes(), (i + 1).to_string().as_bytes())?;
        }
        txn.put(LATEST, GENESIS)
    })
    .unwrap();
    dir
}

fn stage(store: &mut Store) -> CommitBlock {
    let view = store.view();
    {
        let mut writes = view.overlay().lock().unwrap();
        writes.write("__n.sender:", Some(Arc::from(&b"10"[..])));
        writes.write("currency.balances:abc", None);
        writes.write("currency.balances:b", Some(Arc::from(&b"20"[..])));
    }
    let checkpoint = store.stage(view, &ID, TIME).unwrap();
    CommitBlock {
        checkpoint: Some(checkpoint),
        block_id: ID.to_vec(),
    }
}

#[test]
fn commit_reopens_with_python_bytes_and_duplicate_is_idempotent() -> Result<()> {
    let dir = genesis();
    let mut store = Store::open(dir.path())?;
    assert_eq!(store.committed().checkpoint.height, 0);
    assert_eq!(store.committed().nanos, TIME - 1);
    assert!(store.committed().block_id.is_empty());
    let request = stage(&mut store);
    assert_eq!(store.committed().checkpoint.height, 0);
    assert_eq!(store.view().get("currency.balances:b").unwrap(), None);
    let response = store.commit(&request)?;
    assert_eq!(request.checkpoint.as_ref(), Some(&response));
    assert_eq!(store.committed().checkpoint, response);
    drop(store);
    let mut store = Store::open(dir.path())?;
    assert_eq!(store.committed().block_id, ID);
    assert_eq!(store.committed().nanos, TIME);
    assert_eq!(store.view().get("currency.balances:abc").unwrap(), None);
    assert_eq!(store.commit(&request)?, response);
    drop(store);
    LmdbEnv::open(dir.path(), OPTIONS)?.read(|txn| {
        assert_eq!(txn.get(LATEST)?, Some(FIRST));
        Ok(())
    })?;
    Ok(())
}

#[test]
fn refuses_missing_corrupt_or_concurrently_open_state() -> Result<()> {
    let empty = tempdir()?;
    assert!(Store::open(empty.path()).is_err());
    assert!(!empty.path().join("data.mdb").exists());
    let dir = genesis();
    let store = Store::open(dir.path())?;
    assert!(Store::open(dir.path()).is_err());
    drop(store);
    LmdbEnv::open(dir.path(), OPTIONS)?.write(|txn| txn.put(&[0xff], b"1"))?;
    assert!(Store::open(dir.path()).is_err());
    LmdbEnv::open(dir.path(), OPTIONS)?.write(|txn| {
        txn.delete(&[0xff])?;
        txn.put(b"__n.sender:", b"7")
    })?;
    assert!(Store::open(dir.path()).is_err());
    Ok(())
}

#[test]
fn dropped_or_mismatched_commit_leaves_original_checkpoint() -> Result<()> {
    let dir = genesis();
    let mut store = Store::open(dir.path())?;
    let request = stage(&mut store);
    assert!(
        store
            .commit(&CommitBlock {
                block_id: vec![0; 32],
                ..request.clone()
            })
            .is_err()
    );
    assert!(
        store
            .commit(&CommitBlock {
                checkpoint: None,
                ..request.clone()
            })
            .is_err()
    );
    assert!(store.stage(store.view(), &ID, TIME + 1).is_err());
    drop(store);
    let mut store = Store::open(dir.path())?;
    assert_eq!(store.committed().checkpoint.height, 0);
    assert!(store.commit(&request).is_err());
    assert_eq!(stage(&mut store), request);
    store.commit(&request)?;
    Ok(())
}

#[test]
fn failed_write_does_not_publish_any_changes_and_can_be_retried() -> Result<()> {
    let dir = genesis();
    let mut store = Store::open(dir.path())?;
    let request = stage(&mut store);
    store.env.write(|txn| txn.put(LATEST, b"other writer"))?;
    assert!(store.commit(&request).is_err());
    assert_eq!(store.committed().checkpoint.height, 0);
    assert_eq!(store.view().get("currency.balances:b").unwrap(), None);
    store.env.write(|txn| txn.put(LATEST, GENESIS))?;
    store.commit(&request)?;
    drop(store);
    Store::open(dir.path())?;
    Ok(())
}

#[test]
fn rejects_aliases_and_invalid_inputs_before_commit() -> Result<()> {
    let dir = genesis();
    let mut store = Store::open(dir.path())?;
    let view = store.view();
    assert!(store.stage(view.clone(), &ID, TIME).is_err());
    assert!(store.stage(store.view(), &ID, TIME - 1).is_err());
    assert!(store.stage(store.view(), &ID[..31], TIME).is_err());
    view.overlay().lock().unwrap().write(&"a".repeat(512), None);
    assert!(store.stage(view, &ID, TIME).is_err());
    let unexpected = CommitBlock {
        block_id: Vec::new(),
        checkpoint: Some(store.committed().checkpoint.clone()),
    };
    assert!(store.commit(&unexpected).is_err());
    let valid = stage(&mut store);
    store.commit(&valid)?;
    Ok(())
}

#[test]
fn rejects_malformed_markers_and_linked_data() -> Result<()> {
    let dir = genesis();
    let link = dir.path().join("alias");
    std::fs::hard_link(dir.path().join("data.mdb"), &link)?;
    assert!(Store::open(dir.path()).is_err());
    std::fs::remove_file(link)?;
    let bad_id = std::str::from_utf8(FIRST)?.replace(&hex::encode(ID), "aa");
    for invalid in [
        b"null".as_slice(),
        b"{}",
        br#"{"height":false}"#,
        br#"{"height":0,"hash":17}"#,
        bad_id.as_bytes(),
        b"{\"height\":-1}",
    ] {
        LmdbEnv::open(dir.path(), OPTIONS)?.write(|txn| txn.put(LATEST, invalid))?;
        assert!(Store::open(dir.path()).is_err());
    }
    Ok(())
}

#[test]
fn map_growth_retries_the_whole_transaction() -> Result<()> {
    let dir = genesis();
    let mut store = Store::open(dir.path())?;
    store.env.set_map_size(1024 * 1024)?;
    let view = store.view();
    let payload: Arc<[u8]> = format!(r#""{}""#, "x".repeat(2 * 1024 * 1024))
        .into_bytes()
        .into();
    view.overlay()
        .lock()
        .unwrap()
        .write("con_large.value", Some(payload.clone()));
    let checkpoint = store.stage(view, &ID, TIME)?;
    store.commit(&CommitBlock {
        checkpoint: Some(checkpoint),
        block_id: ID.to_vec(),
    })?;
    assert!(store.env.map_size()? > payload.len());
    drop(store);
    let store = Store::open(dir.path())?;
    store.env.read(|txn| {
        assert_eq!(txn.get(b"con_large.value")?, Some(payload.as_ref()));
        Ok(())
    })?;
    Ok(())
}

#[test]
fn only_an_empty_database_can_wait_for_init_chain() -> Result<()> {
    let dir = tempdir()?;
    drop(LmdbEnv::open(dir.path(), OPTIONS)?);
    let mut store = Store::open(dir.path())?;
    assert!(store.committed().checkpoint.app_hash.is_empty());
    assert!(store.stage(store.view(), &ID, TIME).is_err());
    drop(store);
    LmdbEnv::open(dir.path(), OPTIONS)?.write(|txn| txn.put(b"key", b"1"))?;
    assert!(Store::open(dir.path()).is_err());
    Ok(())
}

#[test]
fn genesis_requires_the_store_to_stay_empty_until_commit() -> Result<()> {
    let dir = tempdir()?;
    Store::create(dir.path())?;
    let mut store = Store::open(dir.path())?;
    let view = store.view();
    for (i, key) in KEYS.iter().enumerate() {
        let bytes = (i + 1).to_string().into_bytes();
        view.overlay()
            .lock()
            .unwrap()
            .write(key, Some(bytes.into()));
    }
    store.env.write(|txn| txn.put(b"unexpected", b"1"))?;
    let error = store
        .initialize(view, Marker::decode(GENESIS)?)
        .unwrap_err();
    assert!(
        error.to_string().contains("committed parent changed"),
        "{error}"
    );
    assert!(!store.initialized());
    assert_eq!(store.env.read(|txn| txn.entries())?, 1);
    Ok(())
}

fn inspection_fixture(days: Option<u32>) -> Result<(TempDir, String)> {
    inspection_store(days, &crate::protocol::tests::genesis_text())
}

fn inspection_store(days: Option<u32>, schedule: &str) -> Result<(TempDir, String)> {
    use serde_json::json;

    let dir = tempdir()?;
    let path = dir.path();
    let env = LmdbEnv::open(path, OPTIONS)?;
    let evidence = json!({
        "version": 2, "max_age_num_blocks": 100, "max_bytes": 10,
        "base_max_age_duration": 86_400_000_000_000_i64,
        "target_max_age_duration": 86_400_000_000_000_i64,
        "growth_start_nanos": 1, "security_checkpoint_height": 0,
        "security_checkpoint_nanos": 1, "previous_security_checkpoint_height": null
    });
    env.write(|txn| {
        txn.put(b"__execution_policy", schedule.as_bytes())?;
        txn.put(b"__evidence_policy", evidence.to_string().as_bytes())?;
        if let Some(days) = days {
            txn.put(
                crate::system::evidence::PERIOD.as_bytes(),
                days.to_string().as_bytes(),
            )?;
        }
        Ok(())
    })?;
    let mut tree = storage_state_root(&env, &hashed_keys()).unwrap();
    let root = hex::encode(tree.root_hash());
    let marker = json!({
        "consensus_block_id": "DE \t".repeat(32), "height": 1,
        "hash": root.to_uppercase(), "nanos": {"__big_int__": TIME.to_string()},
        "extra": true
    })
    .to_string();
    assert!(Marker::decode(marker.as_bytes()).is_err());
    env.write(|txn| txn.put(LATEST, marker.as_bytes()))?;
    Ok((dir, root))
}

// Inspection follows Python's offline marker contract. Opening the live
// replica still requires canonical bytes suitable for its parent check.
#[test]
fn inspect_checkpoint_without_lock_file_or_marker_rewrite() -> Result<()> {
    use serde_json::json;
    use std::{fs, os::unix::fs::PermissionsExt};

    let (dir, root) = inspection_fixture(None)?;
    let path = dir.path();
    fs::remove_file(path.join("lock.mdb"))?;
    let data = path.join("data.mdb");
    fs::set_permissions(&data, fs::Permissions::from_mode(0o444))?;
    let before = fs::read(&data)?;
    let expected = json!({
        "height": 1, "app_hash": root, "block_id": hex::encode(ID), "time_nanos": TIME,
        "protocol": 1
    });
    for _ in 0..2 {
        assert_eq!(
            serde_json::to_value(crate::inspection::inspect(path)?)?,
            expected
        );
    }
    assert_eq!(fs::read(data)?, before);
    assert!(!path.join("lock.mdb").exists());
    Ok(())
}

#[test]
fn inspect_checkpoint_rejects_bad_markers_and_root_mismatch() -> Result<()> {
    use crate::inspection::inspect;
    use serde_json::json;

    let (dir, root) = inspection_fixture(None)?;
    let path = dir.path();
    let marker = json!({
        "height": 1, "hash": root, "nanos": 1, "consensus_block_id": hex::encode(ID)
    });
    let put = |value: &serde_json::Value| {
        LmdbEnv::open(path, OPTIONS)?.write(|txn| txn.put(LATEST, value.to_string().as_bytes()))
    };
    put(&marker)?;
    assert_eq!(inspect(path)?.time_nanos, 1);
    for (field, invalid) in [
        ("height", json!(0)),
        ("height", json!(true)),
        ("nanos", json!(0)),
        ("nanos", json!("1")),
        ("consensus_block_id", json!("DE".repeat(31))),
        ("consensus_block_id", json!("D E".repeat(32))),
        ("hash", json!("00".repeat(32))),
    ] {
        let mut bad = marker.clone();
        bad[field] = invalid;
        put(&bad)?;
        assert!(inspect(path).is_err(), "unexpected acceptance of {bad}");
    }
    put(&marker)?;
    LmdbEnv::open(path, OPTIONS)?.write(|txn| txn.put(b"demo.value", b"42"))?;
    assert_eq!(
        inspect(path).unwrap_err().to_string(),
        "snapshot application root mismatch"
    );
    Ok(())
}

#[test]
fn inspect_checkpoint_requires_coverage_for_the_unbonding_period() -> Result<()> {
    use crate::inspection::inspect;

    // One day of retention covers zero days of unbonding plus the margin.
    let (covered, root) = inspection_fixture(Some(0))?;
    assert_eq!(inspect(covered.path())?.app_hash, root);
    let (short, _) = inspection_fixture(Some(1))?;
    assert_eq!(
        inspect(short.path()).unwrap_err().to_string(),
        "unbonding period exceeds evidence retention"
    );
    Ok(())
}

#[test]
fn inspect_checkpoint_refuses_a_next_height_this_build_cannot_run() -> Result<()> {
    use crate::{inspection::inspect, protocol::tests::upgraded};

    // The snapshot is at height 1: protocol 3 from height 3 can still be
    // reached, from height 2 it cannot.
    let (runnable, _) = inspection_store(None, &upgraded(3).encode())?;
    assert_eq!(inspect(runnable.path())?.protocol, 1);
    let (stopped, _) = inspection_store(None, &upgraded(2).encode())?;
    let error = inspect(stopped.path()).unwrap_err();
    assert_eq!(
        crate::protocol::stop_of(&error).unwrap().0,
        format!(
            "the chain runs protocol 3 from height 2; this build supports protocols {}; \
             install a release that supports protocol 3",
            crate::protocol::tests::supported()
        )
    );
    let (reordered, _) = inspection_store(
        None,
        &crate::protocol::tests::genesis_text()
            .replacen("{\"version\":1,", "{", 1)
            .replacen("]}", "],\"version\":1}", 1),
    )?;
    assert_eq!(
        inspect(reordered.path()).unwrap_err().to_string(),
        "execution schedule is not in canonical form"
    );
    Ok(())
}

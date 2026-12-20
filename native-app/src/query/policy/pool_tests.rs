use super::*;
use crate::{
    Replica, create,
    matrict::{FLAG, ID, POOL},
    system::write,
    wire::RequestQuery,
};

fn query(app: &Replica, path: &str, notes: V, serial: V) -> Result<V, String> {
    let req = RequestQuery {
        path: format!("/matrict/{path}"),
        ..Default::default()
    };
    let ctx = Context::new(app, &req);
    let put = |name: &str, value| write(&ctx.view, name, value).unwrap();
    put(FLAG, V::Bool(true));
    put(ID, text("ab".repeat(32)));
    put(&format!("{POOL}.note_count"), notes);
    put(&format!("{POOL}.serial_count"), int(1));
    put(&format!("{POOL}.serial_index:0"), serial);
    put(
        &format!("{POOL}.deliveries:0"),
        dict([("packet", text("delivery")), ("output_index", int(0))]),
    );
    super::query(&ctx)
}

#[test]
fn committed_pool_requires_complete_rows_and_valid_counts() {
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("genesis.json");
    std::fs::write(
        &source,
        r#"{"chain_id":"local","genesis_time":"","abci_genesis":{"hash":""}}"#,
    )
    .unwrap();
    let home = dir.path().join("replica");
    create(&source, &home).unwrap();
    let app = Replica::open(&home).unwrap();
    let ask = |key, notes| query(&app, key, notes, text("fa".repeat(32)));
    let V::Dict(fields) = ask("serials", int(1)).unwrap() else {
        panic!()
    };
    assert!(fields.contains(&(text("serials"), V::List(vec![text("fa".repeat(32))]))));
    assert_eq!(
        ask("serials/start=0/limit=256", int(1)).unwrap(),
        V::Dict(fields)
    );
    for path in [
        "notes",
        "serials/start=00",
        "serials/start=+0",
        "serials/start=2",
        "serials/owner=1",
        "serials/limit=0",
        "serials/limit=257",
        "serials/limit=1/limit=2",
    ] {
        assert!(ask(path, int(1)).is_err(), "{path}");
    }
    assert!(ask("status", int(1u64 << 32)).is_ok());
    for invalid in [int(-1), int((1u64 << 32) + 1), V::Bool(true), V::None] {
        assert!(ask("status", invalid).is_err());
    }
    for invalid in [
        V::None,
        text("FA".repeat(32)),
        text("fa".repeat(31)),
        text("g0".repeat(32)),
    ] {
        assert!(query(&app, "serials", int(1), invalid).is_err());
    }
}

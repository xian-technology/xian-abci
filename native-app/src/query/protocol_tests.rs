use super::*;
use crate::{create, protocol::tests::upgraded, system::write, wire::RequestQuery};

fn replica() -> (tempfile::TempDir, Replica) {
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
    (dir, app)
}

fn ask(app: &Replica, path: &str, schedule: Option<&str>) -> ResponseQuery {
    let req = RequestQuery {
        path: path.into(),
        ..Default::default()
    };
    let ctx = Context::new(app, &req);
    if let Some(text) = schedule {
        let value = decode_stored_value(text.as_bytes()).unwrap();
        write(&ctx.view, EXECUTION_POLICY_KEY, value).unwrap();
    }
    ctx.response(0)
}

#[test]
fn protocol_status_reports_the_next_height_of_the_committed_schedule() {
    let (_dir, app) = replica();
    let schedule = upgraded(2).encode();
    let reply = ask(&app, "/protocol_status", Some(&schedule));
    assert_eq!((reply.code, reply.info.as_str()), (0, "dict"));
    assert_eq!(reply.key, b"protocol_status");
    // Dict queries sort keys in both applications.
    let expected = r#"{"committed_height":0,"next_height":1,"next_upgrade":{"from_height":2,"proposal_id":3,"protocol":3,"supported":false},"protocol":1,"stop":null,"supported":true,"supported_protocols":[LIST],"upgrade_required":true}"#;
    let list = crate::protocol::tests::supported().replace(' ', "");
    assert_eq!(
        String::from_utf8(reply.value).unwrap(),
        expected.replace("LIST", &list)
    );
    let reply = ask(&app, "/execution_schedule", Some(&schedule));
    assert_eq!((reply.code, reply.info.as_str()), (0, "dict"));
    assert_eq!(reply.key, b"execution_schedule");
    let sorted: serde_json::Value = serde_json::from_str(&schedule).unwrap();
    assert_eq!(reply.value, sorted.to_string().as_bytes());
}

#[test]
fn protocol_queries_without_a_schedule_answer_like_a_missing_value() {
    let (_dir, app) = replica();
    let reply = ask(&app, "/execution_schedule", None);
    assert_eq!((reply.code, reply.value.len()), (0, 0));
    let reply = ask(&app, "/protocol_status", None);
    assert_eq!(reply.code, 1);
    assert!(
        reply
            .log
            .starts_with("invalid execution schedule: invalid type: null"),
        "{}",
        reply.log
    );
}

#[test]
fn a_read_under_a_protocol_this_build_lacks_fails_with_the_stop_message() {
    let (_dir, app) = replica();
    let req = RequestQuery {
        path: "/validators_policy".into(),
        ..Default::default()
    };
    let ctx = Context::new(&app, &req);
    let value = upgraded(2).to_value();
    write(&ctx.view, EXECUTION_POLICY_KEY, value).unwrap();
    assert_eq!(ctx.next_protocol().unwrap().id, 1);
    let unknown =
        crate::protocol::tests::genesis_text().replacen(r#""protocol":1"#, r#""protocol":7"#, 1);
    let value = decode_stored_value(unknown.as_bytes()).unwrap();
    write(&ctx.view, EXECUTION_POLICY_KEY, value).unwrap();
    let message = format!(
        "the chain runs protocol 7 from height 1; this build supports protocols {}; \
         install a release that supports protocol 7",
        crate::protocol::tests::supported()
    );
    assert_eq!(ctx.next_protocol().unwrap_err(), message);
}

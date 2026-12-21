use super::*;

// The application's dict query sorts keys (interface §3.3, §3.7).
const UPGRADE: &str = r#"{"committed_height":19998,"next_height":19999,"next_upgrade":{"from_height":20000,"proposal_id":7,"protocol":2,"supported":false},"protocol":1,"stop":null,"supported":true,"supported_protocols":[1],"upgrade_required":true}"#;
const NONE: &str = r#"{"committed_height":5,"next_height":6,"next_upgrade":null,"protocol":1,"stop":null,"supported":true,"supported_protocols":[1, 2],"upgrade_required":false}"#;

#[test]
fn status_reports_the_next_upgrade_with_string_heights() {
    let info = ProtocolInfo::from_query(0, "dict", UPGRADE.as_bytes()).unwrap();
    assert_eq!(
        info.rpc_value(),
        json!({"protocol":1,"supported_protocols":[1],
               "next_upgrade_height":"20000","next_upgrade_protocol":2,
               "next_upgrade_supported":false,"upgrade_required":true})
    );
    let info = ProtocolInfo::from_query(0, "dict", NONE.as_bytes()).unwrap();
    assert_eq!(
        info.rpc_value(),
        json!({"protocol":1,"supported_protocols":[1,2],
               "next_upgrade_height":null,"next_upgrade_protocol":null,
               "next_upgrade_supported":null,"upgrade_required":false})
    );
}

#[test]
fn gauges_report_the_protocol_and_the_next_upgrade() {
    let gauge = |text: &str, name: &str| {
        text.lines()
            .find_map(|line| line.strip_prefix(&format!("{name} ")))
            .map(str::to_owned)
    };
    let upgrade = ProtocolInfo::from_query(0, "dict", UPGRADE.as_bytes())
        .unwrap()
        .metrics();
    assert_eq!(gauge(&upgrade, "xian_protocol").as_deref(), Some("1"));
    assert_eq!(
        gauge(&upgrade, "xian_protocol_upgrade_height").as_deref(),
        Some("20000")
    );
    assert_eq!(
        gauge(&upgrade, "xian_protocol_upgrade_supported").as_deref(),
        Some("0")
    );
    assert!(upgrade.contains("# TYPE xian_protocol_upgrade_supported gauge\n"));
    let none = ProtocolInfo::from_query(0, "dict", NONE.as_bytes())
        .unwrap()
        .metrics();
    assert_eq!(
        gauge(&none, "xian_protocol_upgrade_height").as_deref(),
        Some("0")
    );
    assert_eq!(
        gauge(&none, "xian_protocol_upgrade_supported").as_deref(),
        Some("1")
    );
}

#[test]
fn a_failed_or_malformed_status_query_is_an_error() {
    assert!(ProtocolInfo::from_query(1, "", b"").is_err());
    assert!(ProtocolInfo::from_query(0, "str", UPGRADE.as_bytes()).is_err());
    assert!(ProtocolInfo::from_query(0, "dict", b"{}").is_err());
}

#[test]
fn only_a_protocol_stop_reply_is_an_application_stop() {
    let stop = ApplicationStop::from_reply("protocol stop: the chain runs protocol 2").unwrap();
    assert_eq!(
        stop.to_string(),
        "application stopped: protocol stop: the chain runs protocol 2"
    );
    let error = anyhow::Error::new(stop).context("finalizing block 7");
    assert!(stop_of(&error).is_some());
    assert!(ApplicationStop::from_reply("wrong parent checkpoint").is_none());
    assert!(stop_of(&anyhow::anyhow!("protocol stop: text only")).is_none());
}

#[test]
fn the_cache_answers_only_for_its_height() {
    let cache = Cache::default();
    assert_eq!(cache.get(5), None);
    let info = ProtocolInfo::from_query(0, "dict", NONE.as_bytes()).unwrap();
    cache.put(5, info.clone());
    assert_eq!(cache.get(5), Some(info));
    assert_eq!(cache.get(6), None);
}

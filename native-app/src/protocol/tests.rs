use super::*;
use crate::system::tests::fixture;
use xian_vm_core::protocols::{Components, Entry, P1};

/// A local genesis schedule: protocol 1, lead 20, cutoff 5.
pub(crate) fn genesis_text() -> String {
    Schedule::genesis(&P1, 20, 5).unwrap().encode()
}

/// The genesis schedule with an upgrade to protocol 3 from `from_height`, as
/// governance proposal 3 wrote it. No build implements protocol 3.
/// A protocol no build implements (the test build adds protocol 2).
pub(crate) const UNSUPPORTED: u32 = 3;

/// This build's protocols as stop messages list them.
pub(crate) fn supported() -> String {
    let ids = xian_vm_core::protocols::protocol_ids(|_| true);
    ids.iter()
        .map(u32::to_string)
        .collect::<Vec<_>>()
        .join(", ")
}

pub(crate) fn upgraded(from_height: u64) -> Schedule {
    let mut components = P1.components.owned();
    components.gas_schedule = "xvm-gas-8-test-3".into();
    let entry = Entry {
        from_height,
        protocol: UNSUPPORTED,
        components,
        proposal_id: Some(3),
    };
    let text = genesis_text().replacen(
        "}]}",
        &format!("}},{}]}}", serde_json::to_string(&entry).unwrap()),
        1,
    );
    Schedule::parse(&text).unwrap()
}

const PROPOSALS: &str = "governance.proposals";

fn chain(min_lead: u64, cutoff: u64) -> StateView {
    let view = fixture();
    let genesis = Schedule::genesis(&P1, min_lead, cutoff).unwrap();
    write(&view, EXECUTION_POLICY_KEY, genesis.to_value()).unwrap();
    view
}

fn text(value: &str) -> V {
    V::String(value.into())
}

fn int(value: u64) -> V {
    V::Int(value.into())
}

fn components(gas_schedule: &str) -> V {
    let mut components: Components = P1.components.owned();
    components.gas_schedule = gas_schedule.into();
    let json = serde_json::to_string(&components).unwrap();
    xian_vm_core::validator::decode_stored_value(json.as_bytes()).unwrap()
}

fn propose(view: &StateView, id: u64, fields: &[(&str, V)]) {
    for (name, value) in fields {
        write(view, &format!("{PROPOSALS}:{id}:{name}"), value.clone()).unwrap();
    }
}

fn upgrade(view: &StateView, id: u64, protocol: u64, activation: u64) {
    propose(
        view,
        id,
        &[
            ("kind", text("protocol_upgrade")),
            ("status", text("approved")),
            ("protocol", int(protocol)),
            ("activation_height", int(activation)),
            ("components", components("xvm-gas-8-test-3")),
        ],
    );
}

fn cancel(view: &StateView, id: u64, protocol: u64) {
    propose(
        view,
        id,
        &[
            ("kind", text("protocol_cancel")),
            ("status", text("approved")),
            ("protocol", int(protocol)),
        ],
    );
}

fn mark(view: &StateView, height: u64, id: u64) {
    let key = format!("governance.protocol_changes:{height}:{id}");
    write(view, &key, V::Bool(true)).unwrap();
}

fn status(view: &StateView, id: u64) -> V {
    get(view, &format!("{PROPOSALS}:{id}:status")).unwrap()
}

fn stored(view: &StateView) -> String {
    let value = get(view, EXECUTION_POLICY_KEY).unwrap();
    String::from_utf8(xian_vm_core::validator::encode_stored_value(&value).unwrap()).unwrap()
}

fn written(view: &StateView) -> usize {
    view.overlay().lock().unwrap().items("").count()
}

#[test]
fn an_approved_upgrade_enters_the_schedule_with_its_proposal_id() {
    let view = chain(20, 5);
    upgrade(&view, 7, 3, 30);
    mark(&view, 10, 7);
    govern(&view, 10).unwrap();
    assert_eq!(status(&view, 7), text("scheduled"));
    let schedule = stored(&view);
    assert!(
        schedule.ends_with(r#""state_root":"xian-state-root-v4"},"proposal_id":7}]}"#),
        "{schedule}"
    );
    assert!(schedule.contains(r#"{"from_height":30,"protocol":3,"components":{"#));
    assert_eq!(Schedule::parse(&schedule).unwrap().entries().len(), 2);
}

#[test]
fn a_short_lead_or_a_second_upgrade_is_refused_and_changes_nothing() {
    let view = chain(20, 5);
    let genesis = stored(&view);
    upgrade(&view, 3, 3, 29);
    mark(&view, 10, 3);
    govern(&view, 10).unwrap();
    assert_eq!(status(&view, 3), text("refused"));
    assert_eq!(stored(&view), genesis);

    upgrade(&view, 4, 3, 30);
    upgrade(&view, 5, 4, 40);
    mark(&view, 10, 4);
    mark(&view, 10, 5);
    govern(&view, 10).unwrap();
    assert_eq!(status(&view, 4), text("scheduled"));
    assert_eq!(status(&view, 5), text("refused"));
    assert_eq!(Schedule::parse(&stored(&view)).unwrap().entries().len(), 2);
}

#[test]
fn a_cancel_before_the_cutoff_removes_the_upgrade_and_a_late_one_is_refused() {
    for (approved_at, outcome, upgrade_status, entries) in [
        (25, "applied", "cancelled", 1),
        (26, "refused", "scheduled", 2),
    ] {
        let view = chain(20, 5);
        upgrade(&view, 1, 3, 30);
        mark(&view, 10, 1);
        govern(&view, 10).unwrap();
        cancel(&view, 2, 3);
        mark(&view, approved_at, 2);
        govern(&view, approved_at).unwrap();
        assert_eq!(status(&view, 2), text(outcome));
        assert_eq!(status(&view, 1), text(upgrade_status));
        assert_eq!(
            Schedule::parse(&stored(&view)).unwrap().entries().len(),
            entries
        );
    }
}

#[test]
fn one_block_applies_its_upgrade_and_cancel_in_proposal_id_order() {
    let view = chain(20, 5);
    let genesis = stored(&view);
    cancel(&view, 9, 3);
    upgrade(&view, 10, 3, 40);
    mark(&view, 10, 10);
    mark(&view, 10, 9);
    govern(&view, 10).unwrap();
    // The scan returns 10 before 9 in key order; the ids still run 9, 10.
    assert_eq!(status(&view, 9), text("refused"));
    assert_eq!(status(&view, 10), text("scheduled"));

    let view = chain(20, 5);
    upgrade(&view, 9, 3, 40);
    cancel(&view, 10, 3);
    mark(&view, 10, 9);
    mark(&view, 10, 10);
    govern(&view, 10).unwrap();
    assert_eq!(status(&view, 9), text("cancelled"));
    assert_eq!(status(&view, 10), text("applied"));
    assert_eq!(stored(&view), genesis);
}

#[test]
fn only_true_markers_of_this_height_for_approved_protocol_records_count() {
    let view = chain(20, 5);
    upgrade(&view, 1, 3, 30);
    upgrade(&view, 2, 3, 30);
    propose(&view, 2, &[("status", text("open"))]);
    upgrade(&view, 3, 3, 30);
    propose(&view, 3, &[("kind", text("state_patch"))]);
    write(&view, "governance.protocol_changes:10:1", int(1)).unwrap();
    write(&view, "governance.protocol_changes:11:1", V::Bool(true)).unwrap();
    write(&view, "governance.protocol_changes:10:x", V::Bool(true)).unwrap();
    mark(&view, 10, 2);
    mark(&view, 10, 3);
    mark(&view, 100, 1);
    let before = written(&view);
    govern(&view, 10).unwrap();
    assert_eq!(written(&view), before);
    for id in [1, 2] {
        assert_ne!(status(&view, id), text("scheduled"));
    }
}

#[test]
fn no_marker_reads_or_writes_nothing() {
    let view = fixture();
    write(&view, EXECUTION_POLICY_KEY, text("not a schedule")).unwrap();
    govern(&view, 10).unwrap();
    assert_eq!(written(&view), 1);
    mark(&view, 10, 1);
    assert!(govern(&view, 10).is_err());
}

#[test]
fn record_values_cross_as_json_and_other_types_as_null() {
    use xian_vm_core::VmDecimal;
    let decimal = V::Decimal(VmDecimal::from_str_literal("2").unwrap());
    assert_eq!(json(&decimal), serde_json::Value::Null);
    assert_eq!(json(&V::None), serde_json::Value::Null);
    assert_eq!(json(&V::Bool(true)), serde_json::json!(true));
    assert_eq!(json(&int(7)), serde_json::json!(7));
    assert_eq!(json(&V::Int((-3).into())), serde_json::json!(-3));
    let huge: V = V::Int("100000000000000000000000000000".parse().unwrap());
    assert_eq!(json(&huge), serde_json::json!(1e29));
    assert_eq!(
        json(&V::List(vec![text("a"), V::Set(vec![])])),
        serde_json::json!(["a", null])
    );
    assert_eq!(
        json(&V::Dict(vec![(text("k"), text("v"))])),
        serde_json::json!({"k": "v"})
    );
    assert_eq!(
        json(&V::Dict(vec![(int(1), text("v"))])),
        serde_json::Value::Null
    );

    let view = chain(20, 5);
    upgrade(&view, 1, 3, 30);
    propose(&view, 1, &[("protocol", decimal)]);
    mark(&view, 10, 1);
    govern(&view, 10).unwrap();
    assert_eq!(status(&view, 1), text("refused"));
}

#[test]
fn an_unsupported_height_is_a_stop_with_the_schedule_message() {
    let view = chain(20, 5);
    upgrade(&view, 1, 3, 30);
    mark(&view, 10, 1);
    govern(&view, 10).unwrap();
    let schedule = committed(&view).unwrap();
    assert_eq!(protocol_for(&schedule, 29).unwrap().id, 1);
    let error = protocol_for(&schedule, 30).unwrap_err();
    let wrapped = error.context("finalize");
    let stop = stop_of(&wrapped).unwrap();
    assert_eq!(
        stop.0,
        format!(
            "the chain runs protocol 3 from height 30; this build supports protocols {}; \
             install a release that supports protocol 3",
            supported()
        )
    );
    assert!(
        stop.to_string()
            .starts_with("protocol stop: the chain runs protocol 3")
    );
    assert!(runnable(&schedule, 28).is_ok());
    assert!(stop_of(&runnable(&schedule, 29).unwrap_err()).is_some());
    assert!(stop_of(&anyhow::anyhow!("other")).is_none());
}

#[test]
fn an_unsupported_upcoming_protocol_warns_at_most_every_thousand_blocks() {
    let view = chain(20, 5);
    upgrade(&view, 1, 3, 5_000);
    mark(&view, 10, 1);
    govern(&view, 10).unwrap();
    let schedule = committed(&view).unwrap();
    let mut notice = Notice::default();
    assert_eq!(
        notice.due(&Schedule::genesis(&P1, 20, 5).unwrap().status(9)),
        None
    );
    let warning = notice.due(&schedule.status(10)).unwrap();
    assert_eq!(
        warning,
        format!(
            "protocol 3 activates at height 5000; this build supports protocols {}; \
             install a release that supports protocol 3",
            supported()
        )
    );
    assert_eq!(notice.due(&schedule.status(1_009)), None);
    assert!(notice.due(&schedule.status(1_010)).is_some());
    assert_eq!(notice.due(&schedule.status(1_011)), None);
}

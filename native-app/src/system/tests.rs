use super::*;
use std::sync::Arc;
use xian_vm_core::validator::{BlockState, CommittedStore};

struct Empty;
impl CommittedStore for Empty {
    fn read(&self, _: &[u8], read: &mut dyn FnMut(Option<&[u8]>)) -> Result<(), String> {
        read(None);
        Ok(())
    }
    fn scan_from(
        &self,
        _: &[u8],
        _: &mut dyn FnMut(&[u8], &[u8]) -> Result<bool, String>,
    ) -> Result<(), String> {
        Ok(())
    }
}

pub(crate) fn fixture() -> StateView {
    StateView::new(
        Arc::new(Empty),
        Arc::new(std::sync::Mutex::new(BlockState::default())),
    )
}

#[test]
fn checkpoints_validate_markers_and_only_consume_older_jobs() {
    let v = fixture();
    assert!(!checkpoints_due(|key| get(&v, key), 3).unwrap());
    write(&v, "time_checkpoints.protocol_version", int(1)).unwrap();
    assert!(checkpoints_due(|key| get(&v, key), 3).is_err());
    write(&v, "time_checkpoints.keeper_ready", V::Bool(false)).unwrap();
    write(&v, "time_checkpoints.queue_head", int(0)).unwrap();
    assert!(checkpoints_due(|key| get(&v, key), 3).unwrap());
    write(&v, "time_checkpoints.keeper_ready", V::Bool(true)).unwrap();
    assert!(!checkpoints_due(|key| get(&v, key), 3).unwrap());
    write(&v, "time_checkpoints.queue_head", int(1)).unwrap();
    assert!(checkpoints_due(|key| get(&v, key), 3).is_err());
    write(&v, "time_checkpoints.job_heights:1", int(3)).unwrap();
    assert!(!checkpoints_due(|key| get(&v, key), 3).unwrap());
    assert!(checkpoints_due(|key| get(&v, key), 4).unwrap());
}

#[test]
fn staking_anchors_and_epochs_only_run_when_due() {
    let v = fixture();
    assert!(!anchors_due(|key| get(&v, key), 6).unwrap());
    // Job numbers start at 1, so a job at 0 does not make this head valid.
    let job = V::Dict(vec![(text("height"), int(5))]);
    write(&v, "validator_penalties.time_anchor_jobs:0", job).unwrap();
    write(&v, "validator_penalties.time_anchor_head", int(0)).unwrap();
    assert!(anchors_due(|key| get(&v, key), 6).is_err());
    write(&v, "validator_penalties.time_anchor_head", int(2)).unwrap();
    assert!(anchors_due(|key| get(&v, key), 6).is_err());
    write(
        &v,
        "validator_penalties.time_anchor_jobs:2",
        V::Dict(vec![(text("height"), int(6))]),
    )
    .unwrap();
    assert!(!anchors_due(|key| get(&v, key), 6).unwrap());
    assert!(anchors_due(|key| get(&v, key), 7).unwrap());
    assert!(!rebalance_due(&v, 6).unwrap());
    write(&v, "validators.config:selection_mode", text("stake")).unwrap();
    assert!(rebalance_due(&v, 6).unwrap());
    write(&v, "validators.config:rebalance_interval", int(3)).unwrap();
    write(&v, "validators.last_rebalance_epoch", int(2)).unwrap();
    assert!(!rebalance_due(&v, 8).unwrap());
    assert!(rebalance_due(&v, 9).unwrap());
}

#[test]
fn selection_diffs_committed_state_and_rejects_bad_power() {
    const MEMBER: &str = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a";
    let v = fixture();
    write(
        &v,
        "validators.active_validators",
        V::List(vec![text(MEMBER)]),
    )
    .unwrap();
    let mut expected = genesis_validators(&v).unwrap();
    assert_eq!(expected[0].power, 10);
    let baseline = validators::Baseline::read(&v).unwrap();
    let key = format!("validators.powers:{MEMBER}");
    write(&v, &key, int(20)).unwrap();
    expected[0].power = 20;
    assert_eq!(baseline.stage(&v).unwrap(), expected);
    let baseline = validators::Baseline::read(&v).unwrap();
    write(&v, &key, V::Bool(true)).unwrap();
    assert!(baseline.stage(&v).unwrap().is_empty());
    assert_eq!(
        get(&v, "validators.__consensus__").unwrap(),
        V::Dict(vec![(text(MEMBER), int(20))])
    );
}

#[test]
fn evidence_policy_round_trip_and_intermediate_obligation() {
    use retention::{DAY, Retention};
    let v = fixture();
    let policy = Retention {
        blocks: 12,
        base: DAY,
        bytes: 1024,
        target: DAY,
        start: 5,
        height: 0,
        nanos: 5,
        previous: None,
    };
    write(&v, "__evidence_policy", policy.record()).unwrap();
    let initial = consensus_params(&v, 0, 5).unwrap().evidence.unwrap();
    assert_eq!(initial.max_age_duration.unwrap().seconds, 86400);
    write(&v, evidence::PERIOD, int(0)).unwrap();
    let updated = evidence::stage(&v, 20, 5 + DAY, evidence::required(&int(4)).unwrap())
        .unwrap()
        .evidence
        .unwrap();
    assert_eq!(updated.max_age_num_blocks, 20);
    assert_eq!(updated.max_bytes, 1024);
    assert_eq!(updated.max_age_duration.unwrap().seconds, 86400);
    assert_eq!(
        Retention::read(&v).unwrap(),
        Retention {
            target: 5 * DAY,
            start: 5 + DAY,
            ..policy
        }
    );
    let next = consensus_params(&v, 21, 5 + DAY + 42)
        .unwrap()
        .evidence
        .unwrap();
    assert_eq!(next.max_age_duration.unwrap().nanos, 42);
    assert!(evidence::required(&int(i64::MAX)).is_err());
    assert!(evidence::required(&int(-1)).is_err());
}

#[test]
fn ml_removals_use_committed_binding_after_additions() {
    use crate::wire::public_key::Sum;
    let v = fixture();
    write(&v, "validators.consensus_key_type", text("ml_dsa_65")).unwrap();
    let first = "12".repeat(32);
    let next = "34".repeat(32);
    for (m, raw) in [(&first, vec![1; 1952]), (&next, vec![2; 1952])] {
        write(
            &v,
            &format!("validators.consensus_public_keys:{m}"),
            text(&hex::encode(&raw)),
        )
        .unwrap();
        write(&v, &validators::address_key(&raw), text(m)).unwrap();
    }
    write(
        &v,
        "validators.active_validators",
        V::List(vec![text(&first)]),
    )
    .unwrap();
    let baseline = validators::Baseline::read(&v).unwrap();
    write(
        &v,
        "validators.active_validators",
        V::List(vec![text(&next)]),
    )
    .unwrap();
    write(&v, &validators::address_key(&vec![1; 1952]), text(&next)).unwrap();
    let updates = baseline.stage(&v).unwrap();
    assert_eq!(updates.len(), 2);
    for (idx, byte, power) in [(0, 2, 10), (1, 1, 0)] {
        assert_eq!(updates[idx].power, power);
        assert_eq!(
            updates[idx].pub_key.as_ref().unwrap().sum,
            Some(Sum::Mldsa65(vec![byte; 1952]))
        );
    }
}

#[test]
fn system_calls_execute_in_order_in_the_shared_overlay() {
    use xian_compiler_core::{CompileOptions, compile_contract_source};
    let v = fixture();
    let options = CompileOptions {
        vm_profile: xian_vm_core::XIAN_VM_V2_PROFILE.into(),
    };
    let source = r#"
stage = Variable()

@export
def process_time_anchors(max_work: int):
    assert ctx.caller == '__stake_time_driver__'
    stage.set(max_work)

@export
def process_pending_slashes():
    assert ctx.caller == '__penalty_driver__'
    stage.set(stage.get() + 1)
"#;
    let compiled = compile_contract_source("validator_penalties", source, &options).unwrap();
    write(
        &v,
        "validator_penalties.__xian_ir_v1__",
        text(&compiled.vm_ir_json),
    )
    .unwrap();
    write(&v, "validator_penalties.__source__", text(&compiled.source)).unwrap();
    write(&v, "validator_penalties.time_anchor_head", int(1)).unwrap();
    write(
        &v,
        "validator_penalties.time_anchor_jobs:1",
        V::Dict(vec![(text("height"), int(0))]),
    )
    .unwrap();
    let retention = retention::Retention {
        blocks: 12,
        base: 10,
        bytes: 1024,
        target: 10,
        start: 0,
        height: 0,
        nanos: 0,
        previous: None,
    };
    write(&v, "__evidence_policy", retention.record()).unwrap();
    let meta = BlockMeta {
        height: int(1),
        hash: text(&"11".repeat(32)),
        chain_id: text("test"),
        nanos: 1,
    };
    let policy = BlockPolicy {
        meter_execution: true,
        charge_fees: true,
        distribute_fee_rewards: true,
        protected_keys: vec![],
        rules: &xian_vm_core::protocols::P1.rules,
    };
    let req = RequestFinalizeBlock {
        height: 1,
        ..Default::default()
    };
    let host = before(&v, &meta, &req, 0, &policy).unwrap();
    assert_eq!(get(&v, "validator_penalties.stage").unwrap(), int(32));
    write(&v, "validator_penalties.pending_head", int(1)).unwrap();
    host.after(&Default::default()).unwrap();
    assert_eq!(get(&v, "validator_penalties.stage").unwrap(), int(33));
}

/// Governance can store any positive interval, a state patch any value.
#[test]
fn odd_rebalance_records_never_fail_a_block() {
    let v = fixture();
    let decimal = V::Decimal(xian_vm_core::VmDecimal::from_str_literal("3.9").unwrap());
    write(&v, "validators.config:selection_mode", text("hybrid")).unwrap();
    write(&v, "validators.last_rebalance_epoch", int(0)).unwrap();
    let due = |interval: V| {
        write(&v, "validators.config:rebalance_interval", interval).unwrap();
        rebalance_due(&v, 7).unwrap()
    };
    let wide = |sign: &str| V::Int(format!("{sign}{}0", i64::MAX).parse().unwrap());
    assert!(due(int(7)) && !due(int(8)) && !due(wide("")));
    for every_block in [
        int(0),
        int(-9),
        wide("-"),
        decimal.clone(),
        text("8"),
        V::None,
    ] {
        assert!(due(every_block));
    }
    for (last, expected) in [(wide(""), false), (wide("-"), true), (decimal, true)] {
        write(&v, "validators.last_rebalance_epoch", last).unwrap();
        assert_eq!(due(int(1)), expected);
    }
}

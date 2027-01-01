"""The execution schedule (`__execution_policy`) as the Python node stores,
checks and changes it (protocol interface §2, §3)."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import xian_vm_core
from contracting.storage.driver import Driver
from contracting.storage.lmdb_environment import standalone_environment
from loguru import logger

from xian import execution_policy as policy
from xian.state_export import import_state
from xian.state_root import merkle_root_from_items

LOCAL = policy.ScheduleLimits(min_lead_blocks=20, cancel_cutoff_blocks=5)
LEGACY_POLICY = {
    "execution_revision": "xvm-execution-23",
    "gas_schedule": "xvm-gas-8",
    "bytecode_version": "xvm-2",
    "set_codec": "xian-set-1",
    "compiler_admission_revision": "xian-admission-11",
    "tx_admission_revision": "xian-fastpath-admission-8",
    "account_authorization_revision": "xian-account-authorization-4",
}
P1_TEXT = (
    '{"version":1,"min_lead_blocks":20,"cancel_cutoff_blocks":5,"entries":[{"from_height":1,'
    '"protocol":1,"components":{"execution_revision":"xvm-execution-23","gas_schedule":'
    '"xvm-gas-8","bytecode_version":"xvm-2","set_codec":"xian-set-1",'
    '"compiler_admission_revision":"xian-admission-11","tx_admission_revision":'
    '"xian-fastpath-admission-8","account_authorization_revision":'
    '"xian-account-authorization-4","state_root":"xian-state-root-v4"}}]}'
)
STOP_AT_40 = (
    "the chain runs protocol 2 from height 40; this build supports protocols 1; "
    "install a release that supports protocol 2"
)


def schedule_state(value=None):
    value = json.loads(policy.initial_schedule_text(LOCAL)) if value is None else value
    return {"genesis": [{"key": policy.EXECUTION_POLICY_KEY, "value": value}]}


def p2_components():
    return xian_vm_core.protocol_components(1) | {"gas_schedule": "xvm-gas-8-test-2"}


def upgrade(protocol=2, activation_height=40, status="approved", components=None):
    return {
        "kind": "protocol_upgrade",
        "status": status,
        "protocol": protocol,
        "activation_height": activation_height,
        "components": p2_components() if components is None else components,
    }


def cancel(protocol=2):
    return {"kind": "protocol_cancel", "status": "approved", "protocol": protocol}


def scheduled_upgrade_text(activation_height=40):
    text, statuses, _ = xian_vm_core.schedule_apply_governance(
        P1_TEXT,
        height=10,
        records=[(7, json.dumps(upgrade(activation_height=activation_height)))],
    )
    assert statuses == [(7, "scheduled")]
    return text


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(lines.append, format="{level} {message}", level="WARNING")
    yield lines
    logger.remove(sink)


@pytest.fixture
def driver(tmp_path):
    with Driver(vm_profile="xian_vm_v2", storage_home=tmp_path) as driver:
        driver.set(policy.EXECUTION_POLICY_KEY, json.loads(P1_TEXT))
        driver.commit()
        yield driver


def propose(driver, proposal_id, record, *, height, marked=True):
    for field, value in record.items():
        driver.set_var("governance", "proposals", [proposal_id, field], value)
    driver.set_var("governance", "protocol_changes", [height, proposal_id], marked)


def test_a_new_chain_schedule_is_vm_cores_canonical_text():
    assert policy.initial_schedule_text(LOCAL) == P1_TEXT
    public = json.loads(policy.initial_schedule_text())
    assert (public["min_lead_blocks"], public["cancel_cutoff_blocks"]) == (10_000, 1_000)
    assert policy.GENESIS_PROTOCOL == xian_vm_core.NEWEST_RELEASE_PROTOCOL == 1
    assert policy.PROTOCOL_STOP_EXIT_CODE == 86


def test_the_stored_schedule_bytes_are_its_text(driver):
    assert driver.value_from_disk(policy.EXECUTION_POLICY_KEY) == json.loads(P1_TEXT)
    environment, _ = driver.committed_storage()
    assert environment.get(policy.EXECUTION_POLICY_KEY.encode()).decode() == P1_TEXT
    assert policy.committed_schedule_text(driver) == P1_TEXT


def test_genesis_requires_one_canonical_schedule():
    policy.validate_genesis_execution_policy({"abci_genesis": schedule_state()})
    reordered = dict(reversed(json.loads(P1_TEXT).items()))
    with pytest.raises(ValueError, match="execution schedule is not in canonical form"):
        policy.validate_genesis_execution_policy(schedule_state(reordered))
    with pytest.raises(ValueError, match="invalid execution schedule"):
        policy.validate_genesis_execution_policy(schedule_state(LEGACY_POLICY))
    for invalid in ({"genesis": []}, {"genesis": schedule_state()["genesis"] * 2}):
        with pytest.raises(ValueError, match="exactly one execution policy"):
            policy.validate_genesis_execution_policy(invalid)
    with pytest.raises(ValueError, match="must have exactly one entry"):
        policy.validate_genesis_execution_policy(
            schedule_state(json.loads(scheduled_upgrade_text()))
        )
    policy.validate_genesis_execution_policy(
        schedule_state(json.loads(scheduled_upgrade_text())), checkpoint=True
    )


def test_schedule_is_part_of_the_state_commitment():
    schedule = json.loads(P1_TEXT)
    assert merkle_root_from_items([("__execution_policy", schedule)]) != merkle_root_from_items([])
    assert merkle_root_from_items([("__execution_policy", schedule)]) != merkle_root_from_items(
        [("__execution_policy", json.loads(policy.initial_schedule_text()))]
    )


@pytest.mark.parametrize("stored", [None, LEGACY_POLICY])
def test_legacy_storage_is_rejected_without_mutation(tmp_path, stored):
    path = tmp_path / "lmdb"
    path.mkdir()
    changes = [(b"con_demo.value", b"7")]
    if stored is not None:
        changes.append((b"__execution_policy", json.dumps(stored).encode()))
    with standalone_environment(path) as env:
        env.write(changes)
    before = (path / "data.mdb").read_bytes()
    with pytest.raises(ValueError, match="execution schedule"):
        policy.validate_persisted_execution_policy(tmp_path)
    with pytest.raises(ValueError, match="execution schedule"):
        policy.initialize_execution_policy(tmp_path, {"genesis": []})
    assert (path / "data.mdb").read_bytes() == before


def test_empty_storage_preflight_does_not_create_files(tmp_path):
    home = tmp_path / "absent"
    assert policy.validate_persisted_execution_policy(home) is False
    assert not home.exists()


def test_fresh_bootstrap_writes_the_genesis_schedule_text(tmp_path):
    home = tmp_path / "missing" / "child"
    policy.initialize_execution_policy(home, schedule_state())
    assert policy.persisted_schedule(home) == (P1_TEXT, 0)
    before = (home / "lmdb/data.mdb").read_bytes()
    policy.initialize_execution_policy(home, schedule_state())
    assert (home / "lmdb/data.mdb").read_bytes() == before


def test_fresh_bootstrap_accepts_existing_empty_database(tmp_path):
    path = tmp_path / "lmdb"
    path.mkdir()
    with standalone_environment(path):
        pass
    assert policy.validate_persisted_execution_policy(tmp_path) is False
    policy.initialize_execution_policy(tmp_path, schedule_state())
    assert policy.validate_persisted_execution_policy(tmp_path)


@pytest.mark.parametrize(
    "marker", ["invalid", {}, {"height": True}, {"height": -1}, {"height": 2**63}]
)
def test_schedule_preflight_rejects_malformed_block_height(tmp_path, marker):
    with Driver(vm_profile="xian_vm_v2", storage_home=tmp_path) as driver:
        policy.write_schedule(driver, P1_TEXT)
        driver.set(policy.LATEST_BLOCK_KEY, marker)
        driver.commit()
    with pytest.raises(ValueError, match="committed Malachite block marker"):
        policy.persisted_schedule(tmp_path)


def committed_upgrade_home(tmp_path, height):
    from xian.utils.block import stage_latest_block

    with Driver(vm_profile="xian_vm_v2", storage_home=tmp_path) as driver:
        policy.write_schedule(driver, scheduled_upgrade_text())
        stage_latest_block(driver, block_hash=b"\x01" * 32, height=height, nanos=1)
        driver.commit()


def test_startup_refuses_state_whose_next_height_this_build_cannot_run(tmp_path, logs):
    committed_upgrade_home(tmp_path, 38)
    assert policy.validate_persisted_execution_policy(tmp_path)
    committed_upgrade_home(tmp_path, 39)
    with pytest.raises(policy.ProtocolStop) as stop:
        policy.validate_persisted_execution_policy(tmp_path)
    assert stop.value.code == 86
    assert logs == [f"ERROR protocol stop: {STOP_AT_40}\n"]


def test_a_block_runs_under_its_protocol_or_stops(tmp_path):
    committed_upgrade_home(tmp_path, 39)
    with Driver(vm_profile="xian_vm_v2", storage_home=tmp_path) as driver:
        assert policy.block_protocol(driver, 39) == 1
        with pytest.raises(ValueError) as stop:
            policy.block_protocol(driver, 40)
        assert str(stop.value) == STOP_AT_40
        with pytest.raises(ValueError, match="protocol 2 from height 40"):
            policy.next_protocol(driver)


def test_commit_stops_after_the_last_runnable_height_and_warns_ahead(tmp_path, logs):
    committed_upgrade_home(tmp_path, 39)
    with Driver(vm_profile="xian_vm_v2", storage_home=tmp_path) as driver:
        warned = policy.after_commit(driver, 11, None)
        assert warned == 11
        assert policy.after_commit(driver, 12, warned) == 11
        assert len(logs) == 1
        assert logs[0] == (
            "WARNING protocol 2 activates at height 40; this build supports protocols 1; "
            "install a release that supports protocol 2\n"
        )
        with pytest.raises(policy.ProtocolStop) as stop:
            policy.after_commit(driver, 39, warned)
    assert stop.value.code == 86
    assert logs[-1] == f"ERROR protocol stop: {STOP_AT_40}\n"


def test_warning_interval_is_a_thousand_blocks(tmp_path, logs):
    committed_upgrade_home(tmp_path, 1)
    with Driver(vm_profile="xian_vm_v2", storage_home=tmp_path) as driver:
        with patch.object(
            xian_vm_core,
            "schedule_status",
            lambda text, height: {
                "stop": None,
                "upgrade_required": True,
                "next_upgrade": {"protocol": 2, "from_height": 5000},
                "supported_protocols": [1],
            },
        ):
            assert policy.after_commit(driver, 100, None) == 100
            assert policy.after_commit(driver, 1099, 100) == 100
            assert policy.after_commit(driver, 1100, 100) == 1100
    assert len(logs) == 2
    with Driver(vm_profile="xian_vm_v2", storage_home=tmp_path) as driver:
        driver.set(policy.EXECUTION_POLICY_KEY, json.loads(P1_TEXT))
        driver.commit()
        assert policy.after_commit(driver, 2, 1) is None


def test_governance_schedules_an_approved_upgrade(driver, logs):
    propose(driver, 7, upgrade(), height=10)
    policy.apply_protocol_changes(driver, 10)
    assert policy.schedule_text(driver.get(policy.EXECUTION_POLICY_KEY)) == (
        scheduled_upgrade_text()
    )
    assert driver.get("governance.proposals:7:status") == "scheduled"
    assert logs == []


def test_refused_proposals_change_nothing_but_their_status(driver, logs):
    propose(driver, 7, upgrade(activation_height=29), height=10)
    propose(driver, 8, upgrade(components={"execution_revision": 1}), height=10)
    policy.apply_protocol_changes(driver, 10)
    assert driver.get(policy.EXECUTION_POLICY_KEY) == json.loads(P1_TEXT)
    assert driver.get("governance.proposals:7:status") == "refused"
    assert driver.get("governance.proposals:8:status") == "refused"
    assert logs[0] == (
        "WARNING protocol proposal 7 refused: protocol 2 would activate 19 blocks after its "
        "approval at height 10; the minimum lead is 20 blocks\n"
    )
    assert logs[1].startswith("WARNING protocol proposal 8 refused: invalid protocol_upgrade")


def test_a_second_upgrade_while_one_is_upcoming_is_refused(driver, logs):
    propose(driver, 7, upgrade(), height=10)
    propose(driver, 9, upgrade(protocol=3, activation_height=60), height=10)
    policy.apply_protocol_changes(driver, 10)
    assert driver.get("governance.proposals:7:status") == "scheduled"
    assert driver.get("governance.proposals:9:status") == "refused"
    assert logs == [
        "WARNING protocol proposal 9 refused: an upgrade to protocol 2 is already "
        "scheduled at height 40\n"
    ]


@pytest.mark.parametrize(("height", "statuses"), [(35, ("applied", "cancelled")), (36, None)])
def test_cancel_before_the_cutoff_removes_the_upgrade(driver, height, statuses):
    propose(driver, 7, upgrade(), height=10)
    policy.apply_protocol_changes(driver, 10)
    driver.commit()
    propose(driver, 8, cancel(), height=height)
    policy.apply_protocol_changes(driver, height)
    if statuses is None:
        assert driver.get("governance.proposals:8:status") == "refused"
        assert policy.schedule_text(driver.get(policy.EXECUTION_POLICY_KEY)) == (
            scheduled_upgrade_text()
        )
    else:
        assert driver.get("governance.proposals:8:status") == statuses[0]
        assert driver.get("governance.proposals:7:status") == statuses[1]
        assert driver.get(policy.EXECUTION_POLICY_KEY) == json.loads(P1_TEXT)


def test_same_block_upgrade_and_cancel_apply_in_proposal_order(driver):
    propose(driver, 12, cancel(), height=10)
    propose(driver, 11, upgrade(), height=10)
    policy.apply_protocol_changes(driver, 10)
    assert driver.get("governance.proposals:11:status") == "cancelled"
    assert driver.get("governance.proposals:12:status") == "applied"
    assert driver.get(policy.EXECUTION_POLICY_KEY) == json.loads(P1_TEXT)


def test_only_true_markers_of_this_block_count(driver):
    propose(driver, 7, upgrade(), height=10, marked=1)
    propose(driver, 8, upgrade(), height=11)
    driver.set("governance.protocol_changes:10:x8", True)
    driver.set(f"governance.protocol_changes:10:{2**64}", True)
    before = driver.pending_items()
    policy.apply_protocol_changes(driver, 10)
    assert driver.pending_items() == before


def test_unrepresentable_record_fields_read_as_null():
    from xian_runtime_types.decimal import ContractingDecimal

    values = SimpleNamespace(
        get_var=lambda contract, variable, arguments: {
            "kind": "protocol_upgrade",
            "status": "approved",
            "protocol": ContractingDecimal("2"),
            "activation_height": 40,
            "components": {"a": [1, ContractingDecimal("1.5"), None, True, {"b": b"x"}]},
        }[arguments[1]]
    )
    assert json.loads(policy._proposal_record(values, 7)) == {
        "kind": "protocol_upgrade",
        "status": "approved",
        "protocol": None,
        "activation_height": 40,
        "components": {"a": [1, None, None, True, {"b": None}]},
    }


def test_state_patch_cannot_change_execution_policy(tmp_path):
    from xian.utils.state_patches import StatePatchManager

    path = tmp_path / "patch.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "patch_id": "policy-change",
                "activation_height": 5,
                "changes": [{"key": "__execution_policy", "value": {}}],
            }
        )
    )
    with pytest.raises(ValueError, match="execution policy"):
        StatePatchManager(None)._load_bundle_file(path)


def test_incompatible_import_is_rejected_before_opening_driver():
    with patch("xian.state_export.Driver") as driver:
        with pytest.raises(ValueError, match="execution policy"):
            import_state(exported_state={"genesis": [], "hash": ""})
    driver.assert_not_called()


def test_import_refuses_a_checkpoint_this_build_cannot_run_on():
    exported = schedule_state(json.loads(scheduled_upgrade_text()))
    exported["number"] = "39"
    with patch("xian.state_export.Driver") as driver:
        with pytest.raises(ValueError, match="protocol 2 from height 40"):
            import_state(exported_state=exported)
    driver.assert_not_called()


def test_import_rejects_legacy_destination_before_flush(tmp_path):
    from xian.evidence_policy import EVIDENCE_POLICY_KEY, EvidencePolicy
    from xian.state_root import compute_exported_state_root

    exported = schedule_state()
    exported["genesis"].append(
        {"key": EVIDENCE_POLICY_KEY, "value": EvidencePolicy.seed(7).to_state()}
    )
    exported["hash"] = compute_exported_state_root(exported).hex()
    with Driver(vm_profile="xian_vm_v2", storage_home=tmp_path) as driver:
        driver.set("con_old.value", 7)
        driver.commit()
        before = (tmp_path / "lmdb/data.mdb").read_bytes()
        with pytest.raises(ValueError, match="execution schedule is missing"):
            import_state(exported_state=exported, storage_home=tmp_path)
        assert (tmp_path / "lmdb/data.mdb").read_bytes() == before
        assert driver.get("con_old.value") == 7


def test_startup_requires_the_launch_protocol_and_matching_compiler():
    from xian import execution_engine

    info = xian_vm_core.runtime_info("xian_vm_v2")
    for bad in ({"supported_protocols": [2]}, {"supported_protocols": []}):
        bindings = SimpleNamespace(runtime_info=lambda _profile, bad=bad: info | bad)
        with patch("xian.execution_engine._load_vm_runtime_bindings", return_value=bindings):
            with pytest.raises(ValueError, match="does not support protocol 1"):
                execution_engine.build_vm_runtime()

    def compiler(revision):
        return SimpleNamespace(
            compiler_version=lambda: {"admission_revisions": {"xian_vm_v2": revision}}
        )

    execution_engine.validate_admission_runtimes(info, compiler=compiler("xian-admission-11"))
    for previous in ("xian-admission-9", None):
        with pytest.raises(ValueError, match="compiler admission"):
            execution_engine.validate_admission_runtimes(info, compiler=compiler(previous))


def test_installed_native_runtime_runs_the_launch_protocol():
    from xian.execution_engine import build_vm_runtime

    runtime = build_vm_runtime()
    assert 1 in runtime.runtime_info["supported_protocols"]
    assert xian_vm_core.protocol_components(1)["execution_revision"] == "xvm-execution-23"

"""Committed node-startup fixtures track the current execution policy and root."""

import json
from pathlib import Path

from contracting.artifacts import compile_contract_source
from contracting.local import BUILTIN_SUBMISSION_SOURCE_PATH
from xian_runtime_types.encoding import convert_dict

from xian.evidence_policy import validate_genesis_evidence_policy
from xian.execution_policy import validate_genesis_execution_policy
from xian.state_root import StateRootCache

GENESIS = Path(__file__).resolve().parents[1] / "fixtures/node/config/genesis.json"


def test_current_genesis_installs_the_builtin_submission_contract():
    state = json.loads(GENESIS.read_bytes())["abci_genesis"]["genesis"]
    entries = {item["key"]: item["value"] for item in state}
    expected = compile_contract_source(
        module_name="submission", source=BUILTIN_SUBMISSION_SOURCE_PATH.read_text()
    )
    assert entries["submission.__source__"] == expected["source"]
    assert entries["submission.__xian_ir_v1__"] == expected["vm_ir_json"]


def test_current_genesis_fixture_policy_and_canonical_hash():
    genesis = json.loads(GENESIS.read_bytes())
    validate_genesis_execution_policy(genesis)
    validate_genesis_evidence_policy(genesis)
    state = genesis["abci_genesis"]
    root = StateRootCache(
        (entry["key"], convert_dict(entry["value"])) for entry in state["genesis"]
    ).root_hash.hex()
    assert state["hash"] == root
    assert genesis["app_hash"] == root


def test_genesis_installs_current_system_contracts():
    rows = json.loads(GENESIS.read_bytes())["abci_genesis"]["genesis"]
    entries = {item["key"]: item["value"] for item in rows}
    contracts = Path(__file__).resolve().parents[3] / "xian-configs/contracts"
    for name in ("currency", "token_factory", "governance"):
        expected = compile_contract_source(
            module_name=name, source=(contracts / f"{name}.s.py").read_text()
        )
        assert entries[f"{name}.__source__"] == expected["source"]
        assert entries[f"{name}.__xian_ir_v1__"] == expected["vm_ir_json"]
    assert "currency.metadata:operator" not in entries
    assert "currency.metadata:permit_authorizer" not in entries
    assert not any(key.startswith("permit_authorizer.") for key in entries)


def test_governance_upgrade_delays_match_the_fixture_schedule():
    rows = json.loads(GENESIS.read_bytes())["abci_genesis"]["genesis"]
    entries = {item["key"]: item["value"] for item in rows}
    floor = entries["__execution_policy"]["min_lead_blocks"]
    assert entries["governance.metadata:upgrade_lead_floor_blocks"] == floor
    assert entries["governance.metadata:emergency_upgrade_delay_blocks"] == 86_400
    assert entries["governance.metadata:min_upgrade_delay_blocks"] == 1_209_600

"""Committed node-startup fixtures track the current execution policy and root."""

import json
from pathlib import Path

from xian_runtime_types.encoding import convert_dict

from xian.evidence_policy import validate_genesis_evidence_policy
from xian.execution_policy import validate_genesis_execution_policy
from xian.state_root import StateRootCache


def test_current_genesis_fixture_policy_and_canonical_hash():
    path = Path(__file__).resolve().parents[1] / "fixtures/node/config/genesis.json"
    genesis = json.loads(path.read_text())
    validate_genesis_execution_policy(genesis)
    validate_genesis_evidence_policy(genesis)
    state = genesis["abci_genesis"]
    root = StateRootCache(
        (entry["key"], convert_dict(entry["value"])) for entry in state["genesis"]
    ).root_hash.hex()
    assert state["hash"] == root
    assert genesis["app_hash"] == root

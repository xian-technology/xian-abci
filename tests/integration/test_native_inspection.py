"""Run the packaged inspector against copied LMDBs and the Python snapshot oracle."""

import json
import os
import subprocess

import pytest
from contracting.storage.lmdb_environment import LMDBError, standalone_environment

from xian.constants import Constants
from xian.evidence_policy import (
    EVIDENCE_POLICY_KEY,
    TIMESTAMP_MAX_NS,
    TIMESTAMP_MIN_NS,
    UNBONDING_PERIOD_KEY,
    EvidencePolicy,
)
from xian.execution_policy import EXECUTION_POLICY_KEY, current_execution_policy
from xian.node_store import inspect_malachite_lmdb
from xian.state_root import HASHED_NODE_KEYS, HASHED_NODE_PREFIXES, StateRootCache, stored_bytes

BINARY = os.environ.get("XIAN_REPLAY_BIN")
pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
NANOS = 1_700_000_000_123_456_789
BLOCK_ID = "ab" * 32
POLICY = EvidencePolicy.seed(1, nanos=NANOS).to_state()


def committed_rows(state=None):
    rows = {
        EXECUTION_POLICY_KEY: current_execution_policy(),
        EVIDENCE_POLICY_KEY: POLICY,
        UNBONDING_PERIOD_KEY: 1,
        "demo.value": 7,
        "__local": "ignored",
        **(state or {}),
    }
    root = StateRootCache(rows.items()).root_hash.hex()
    rows[Constants.LATEST_BLOCK_KEY] = {
        "hash": root,
        "height": 123,
        "nanos": NANOS,
        "consensus_block_id": BLOCK_ID,
    }
    return rows


def write_copy(home, rows):
    path = home / "copied lmdb"
    path.mkdir()
    with standalone_environment(path) as env:
        env.write([(key.encode(), stored_bytes(value)) for key, value in rows.items()])
    (path / "lock.mdb").unlink()
    (path / "data.mdb").chmod(0o444)
    return path


def contents(home):
    return {
        p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None) for p in home.rglob("*")
    }


def inspect_native(path):
    before = contents(path.parent)
    result = subprocess.run(
        [BINARY, "--inspect-malachite-lmdb", path],
        env={"PATH": "/nonexistent"},
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert contents(path.parent) == before
    return result


def assert_matches(path):
    expected = inspect_malachite_lmdb(path)
    result = inspect_native(path)
    assert result.returncode == 0, result.stderr
    actual = json.loads(result.stdout)
    assert actual == expected
    assert type(actual["height"]) is int
    assert type(actual["time_nanos"]) is int


def assert_rejected(path, reason, *, error=ValueError, same_message=False):
    with pytest.raises(error, match=reason):
        inspect_malachite_lmdb(path)
    result = inspect_native(path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip()
    assert "panicked" not in result.stderr
    assert "usage:" not in result.stderr
    if same_message:
        assert reason in result.stderr


def test_native_inspection_reads_committed_marker_only(tmp_path):
    (tmp_path / "__latest_block.json").write_text("stale")
    assert_matches(write_copy(tmp_path, committed_rows()))


def test_native_inspection_normalizes_hex_like_python(tmp_path):
    rows = committed_rows(
        {
            UNBONDING_PERIOD_KEY: None,
            EXECUTION_POLICY_KEY: dict(reversed(current_execution_policy().items())),
        }
    )
    marker = rows[Constants.LATEST_BLOCK_KEY]
    for field in ("hash", "consensus_block_id"):
        marker[field] = "\t" + bytes.fromhex(marker[field]).hex(" ").upper() + "\r\n"
    marker["extra"] = "ignored"
    assert_matches(write_copy(tmp_path, rows))


@pytest.mark.parametrize(
    "nanos", [TIMESTAMP_MIN_NS, -(1 << 63), 0, (1 << 63) - 1, TIMESTAMP_MAX_NS]
)
def test_native_inspection_checkpoint_bounds(tmp_path, nanos):
    policy = EvidencePolicy.seed(1, nanos=nanos, height=123).to_state()
    policy["previous_security_checkpoint_height"] = 122
    rows = committed_rows({EVIDENCE_POLICY_KEY: policy})
    rows[Constants.LATEST_BLOCK_KEY]["nanos"] = nanos
    assert_matches(write_copy(tmp_path, rows))


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        (EXECUTION_POLICY_KEY, None, "execution policy"),
        (
            EXECUTION_POLICY_KEY,
            {**current_execution_policy(), "gas_schedule": "old"},
            "execution policy",
        ),
        (EVIDENCE_POLICY_KEY, None, "missing its evidence policy"),
        (EVIDENCE_POLICY_KEY, {**POLICY, "version": 1}, "noncanonical evidence policy"),
        (EVIDENCE_POLICY_KEY, {**POLICY, "max_bytes": False}, "max_bytes"),
        (EVIDENCE_POLICY_KEY, {**POLICY, "target_max_age_duration": 1}, "target must cover"),
        (EVIDENCE_POLICY_KEY, {**POLICY, "security_checkpoint_height": 124}, "block height"),
        (
            EVIDENCE_POLICY_KEY,
            {**POLICY, "previous_security_checkpoint_height": 1},
            "previous_security_checkpoint_height",
        ),
        (
            EVIDENCE_POLICY_KEY,
            {**POLICY, "security_checkpoint_nanos": NANOS + 1},
            "evaluation time",
        ),
        (EVIDENCE_POLICY_KEY, {**POLICY, "growth_start_nanos": NANOS + 1}, "block nanos"),
        (UNBONDING_PERIOD_KEY, 2, "does not cover"),
        (UNBONDING_PERIOD_KEY, True, "must be an integer"),
    ],
)
def test_native_inspection_validates_policy_even_with_matching_root(tmp_path, key, value, reason):
    assert_rejected(write_copy(tmp_path, committed_rows({key: value})), reason)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("height", True, "block height"),
        ("height", -1, "block height"),
        ("nanos", "0", "evaluation time"),
        ("nanos", TIMESTAMP_MAX_NS + 1, "evaluation time"),
        ("hash", "gh" * 32, "invalid app hash"),
        ("consensus_block_id", "z" * 64, "fromhex"),
        ("consensus_block_id", "ab" * 31, "invalid committed Malachite block ID"),
    ],
)
def test_native_inspection_rejects_bad_marker(tmp_path, field, value, reason):
    rows = committed_rows()
    rows[Constants.LATEST_BLOCK_KEY][field] = value
    assert_rejected(write_copy(tmp_path, rows), reason)


@pytest.mark.parametrize(
    "marker",
    [
        None,
        {"height": 0, "nanos": NANOS, "hash": "00" * 32},
        {"height": 123, "nanos": NANOS, "hash": "00" * 32},
    ],
    ids=["missing-marker", "genesis", "missing-block-id"],
)
def test_native_inspection_requires_commit(tmp_path, marker):
    rows = committed_rows()
    rows[Constants.LATEST_BLOCK_KEY] = marker
    reason = "requires a committed Malachite block"
    assert_rejected(write_copy(tmp_path, rows), reason, same_message=True)


@pytest.mark.parametrize(
    "key",
    [
        "demo.value",
        *[k for k in HASHED_NODE_KEYS if k != EXECUTION_POLICY_KEY],
        *(prefix + "demo" for prefix in HASHED_NODE_PREFIXES),
    ],
)
def test_native_inspection_recomputes_root_from_copied_state(tmp_path, key):
    rows = committed_rows()
    # Leave the committed hash alone, changing exactly one rooted value.
    rows[key] = {**POLICY, "max_bytes": 1} if key == EVIDENCE_POLICY_KEY else 99
    reason = "application root mismatch"
    assert_rejected(write_copy(tmp_path, rows), reason, same_message=True)


def test_native_inspection_never_initializes_missing_storage(tmp_path):
    reason = "missing its Xian LMDB"
    assert_rejected(tmp_path / "absent", reason, same_message=True)


def test_native_inspection_rejects_non_lmdb(tmp_path):
    path = tmp_path / "broken"
    path.mkdir()
    (path / "data.mdb").write_bytes(b"not an LMDB")
    assert_rejected(path, "MDB_INVALID", error=LMDBError)

"""Run the offline fixture builder as the native replay harness does."""

import hashlib
import subprocess
import sys
from pathlib import Path

from contracting.storage.lmdb_environment import standalone_environment
from integration.abci_node import local_genesis
from xian_runtime_types.encoding import decode
from xian_vm_core import StateRootTree

from xian.constants import Constants
from xian.evidence_policy import genesis_time_nanos
from xian.genesis_builder import write_genesis_block
from xian.state_root import HASHED_NODE_KEYS, HASHED_NODE_PREFIXES

SEED = Path(__file__).resolve().parents[1] / "native-app/seed.py"


def run_seed(tmp_path, genesis, home):
    source = tmp_path / "input.json"
    write_genesis_block(source, genesis)
    return subprocess.run(
        [sys.executable, SEED, source, home], cwd=tmp_path, capture_output=True, text=True
    )


def test_seed_commits_only_genesis_and_prints_reopenable_path(tmp_path, node_constants):
    genesis = local_genesis()
    home = tmp_path / "trial" / "fresh"
    result = run_seed(tmp_path, genesis, home)
    assert result.returncode == 0, result.stderr
    lmdb = Constants(home).STORAGE_HOME / "lmdb"
    assert result.stdout.splitlines() == [str(lmdb)]
    expected = hashlib.sha256((tmp_path / "input.json").read_bytes()).hexdigest()
    assert (home / "replay-seed").read_text() == expected
    assert not node_constants.STORAGE_HOME.exists()
    with standalone_environment(lmdb, readonly=True, lock=False) as env:
        marker = decode(env.get(Constants.LATEST_BLOCK_KEY.encode()), vm_profile="xian_vm_v2")
        root = StateRootTree.from_storage(env, list(HASHED_NODE_KEYS), list(HASHED_NODE_PREFIXES))
        assert root.root_hash.hex() == genesis["abci_genesis"]["hash"]
        assert marker == {
            "height": 0,
            "hash": root.root_hash.hex(),
            "nanos": genesis_time_nanos(genesis["genesis_time"]),
        }


def test_seed_refuses_existing_home(tmp_path, node_home):
    result = run_seed(tmp_path, local_genesis(), node_home)
    assert result.returncode != 0
    assert "FileExistsError" in result.stderr
    assert not result.stdout
    assert not list(node_home.iterdir())


def test_seed_rejects_mismatched_application_root(tmp_path):
    genesis = local_genesis()
    genesis["app_hash"] = genesis["abci_genesis"]["hash"] = "ee" * 32
    home = tmp_path / "fresh"
    result = run_seed(tmp_path, genesis, home)
    assert result.returncode != 0
    assert "genesis state root does not match" in result.stderr
    assert not result.stdout
    assert not (home / "replay-seed").exists()


def test_seed_reports_startup_refusals_as_failure(tmp_path):
    genesis = local_genesis()
    entries = genesis["abci_genesis"]["genesis"]
    entries.remove(next(item for item in entries if item["key"] == "__fee_policy"))
    home = tmp_path / "fresh"
    result = run_seed(tmp_path, genesis, home)
    assert result.returncode != 0
    assert "Cannot initialize the replay application" in result.stderr
    assert not result.stdout
    assert not (home / "replay-seed").exists()

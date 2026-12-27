"""Fresh MatRiCT genesis and persisted pool identity on the two application hosts."""

import asyncio
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from native_matrict_helpers import pool_genesis
from node_requests import init_request
from test_native_accounts import history
from test_native_genesis import native_rows, set_rewards
from test_native_replay import BINARY, NATIVE_ENV, init_home, replica

from xian.account_registry import POLICY_KEY
from xian.constants import Constants
from xian.execution_policy import validate_genesis_execution_policy
from xian.genesis_builder import write_genesis_block
from xian.matrict import ID, POOL, persisted_profile

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


def change(initial, key, value):
    rows = initial["abci_genesis"]["genesis"]
    rows[:] = [row for row in rows if row["key"] != key]
    rows.append({"key": key, "value": value})
    set_rewards(initial, {})


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        (ID, "00" * 32, "pool ID"),
        (POOL + ".__source__", "other", "unrecognized"),
        (POOL + ".__xian_ir_v1__", "{}", "executable"),
        ("currency.__source__", "other", "unrecognized"),
        ("currency.__xian_ir_v1__", "{}", "executable"),
        (POOL + ".serial_count", 1, "serial_count"),
        (POOL + ".notes:0", "ledger", "start empty"),
        ("currency.approvals:" + POOL + ":alice", 0, "approvals"),
        *(
            (
                POLICY_KEY,
                {"version": 2, "transition_chi": 4096, "enrollment_open": is_open},
                "without enrollment",
            )
            for is_open in (True, False)
        ),
    ],
)
def test_invalid_pool_rejected_even_with_matching_root(tmp_path, key, value, reason):
    initial, _ = pool_genesis()
    change(initial, key, value)
    with pytest.raises(ValueError, match="native XIAN"):
        validate_genesis_execution_policy(initial)

    async def run():
        source = tmp_path / "genesis.json"
        write_genesis_block(source, initial)
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            home = Path(directory) / "native"
            init_home(source, home)
            async with replica(home) as (call, _):
                reply = await call(init_chain=init_request(initial))
                assert reason in reply.error
            assert not native_rows(home)

    asyncio.run(run())


def test_committed_pool_identity_must_match_after_height_zero(tmp_path):
    async def run():
        initial, _ = pool_genesis()
        async with history(tmp_path, initial) as chain:
            await chain.block([])
            # A different valid pool genesis cannot reopen this stopped store.
            change(initial, ID, "ef" * 32)
            validate_genesis_execution_policy(initial)
            with pytest.raises(ValueError, match="pool identity"):
                persisted_profile(chain.node.app.client.raw_driver, initial)

            source = tmp_path / "other.json"
            write_genesis_block(source, initial)
            home = chain.home.with_name("other")
            init_home(source, home)
            data = "lmdb/data.mdb"
            shutil.copyfile(
                Constants(chain.home).STORAGE_HOME / data, Constants(home).STORAGE_HOME / data
            )
            rejected = subprocess.run(
                [BINARY, home], env=NATIVE_ENV, capture_output=True, timeout=10
            )
            assert rejected.returncode and b"pool identity" in rejected.stderr

    asyncio.run(run())

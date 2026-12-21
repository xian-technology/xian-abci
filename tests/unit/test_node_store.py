"""Verify the Malachite checkpoint independently of the local node process."""

import pytest
from contracting.storage.driver import Driver

from xian.constants import Constants
from xian.evidence_policy import EVIDENCE_POLICY_KEY, EvidencePolicy
from xian.execution_policy import EXECUTION_POLICY_KEY
from xian.node_store import inspect_malachite_lmdb
from xian.state_root import compute_driver_state_root
from schedule_support import genesis_schedule


def seed_application(storage_home):
    policy = EvidencePolicy.seed(1, nanos=1_700_000_000_123_456_789)
    with Driver(storage_home=storage_home, vm_profile="xian_vm_v2") as driver:
        driver.set(EXECUTION_POLICY_KEY, genesis_schedule())
        driver.set(EVIDENCE_POLICY_KEY, policy.to_state())
        driver.set("demo.value", 7)
        root = compute_driver_state_root(driver).hex()
        driver.set(
            Constants.LATEST_BLOCK_KEY,
            {"height": 123, "hash": root, "nanos": policy.growth_start_nanos},
        )
        driver.commit()
    return root, policy.growth_start_nanos


def test_malachite_lmdb_inspection_binds_native_block_and_recomputes_root(tmp_path):
    storage_home = tmp_path / "xian"
    root, nanos = seed_application(storage_home)
    block_id = "b" * 64
    with Driver(storage_home=storage_home, vm_profile="xian_vm_v2") as driver:
        marker = driver.value_from_disk(Constants.LATEST_BLOCK_KEY)
        marker["consensus_block_id"] = block_id
        driver.apply_writes({Constants.LATEST_BLOCK_KEY: marker})
        driver.commit()

    lmdb = storage_home / "lmdb"
    assert inspect_malachite_lmdb(lmdb) == {
        "height": 123,
        "app_hash": root,
        "block_id": block_id,
        "time_nanos": nanos,
        "protocol": 1,
    }
    with Driver(storage_home=storage_home, vm_profile="xian_vm_v2") as driver:
        marker["hash"] = "00" * 32
        driver.apply_writes({Constants.LATEST_BLOCK_KEY: marker})
        driver.commit()
    with pytest.raises(ValueError, match="application root mismatch"):
        inspect_malachite_lmdb(lmdb)

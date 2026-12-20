"""Approved patches must preserve the currency and paid mode of an active pool."""

import asyncio
import json

import pytest
from native_matrict_helpers import pool_genesis
from test_native_accounts import history
from test_native_patches import install, refuses
from test_native_replay import BINARY

from xian.fee_policy import FEE_POLICY_KEY
from xian.state_root import compute_exported_state_root
from xian.utils.state_patches import StatePatchManager

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


def scheduled(tmp_path, change):
    # Simulate the already-approved record so the activation itself is isolated.
    genesis, _ = pool_genesis()
    bundle = {"version": 1, "patch_id": "pool", "activation_height": 1, "changes": [change]}
    folder = tmp_path / "bundles"
    folder.mkdir()
    (folder / "pool.json").write_text(json.dumps(bundle))
    manager = StatePatchManager(None)
    manager.load_patches(folder)
    state = genesis["abci_genesis"]
    fields = {
        "governance.scheduled_patches:1:pool": True,
        "governance.patches:pool:proposal_id": 1,
        "governance.patches:pool:status": "approved",
        "governance.patches:pool:activation_height": 1,
        "governance.patches:pool:bundle_hash": manager.local_bundles["pool"].bundle_hash,
    }
    state["genesis"].extend({"key": k, "value": v} for k, v in fields.items())
    genesis["app_hash"] = state["hash"] = compute_exported_state_root(state).hex()
    return genesis, bundle


@pytest.mark.parametrize("kind", ["currency", "free_metered", "paid_metered"])
def test_pool_patch_activation(tmp_path, kind):
    async def run():
        change = {"key": "currency.__owner__", "value": "alice"}
        if kind != "currency":
            policy = {"tx_fee_mode": kind, "max_tx_chi": 500_000, "max_block_chi": 2_000_000}
            change = {"key": FEE_POLICY_KEY, "value": policy}
        genesis, bundle = scheduled(tmp_path, change)
        async with history(tmp_path, genesis) as chain:
            install(chain, [bundle])
            if kind == "paid_metered":
                await chain.block([])
                assert chain.node.app.client.raw_driver.get(FEE_POLICY_KEY) == change["value"]
            else:
                await refuses(chain, [], ValueError, "canonical currency and paid metering")

    asyncio.run(run())

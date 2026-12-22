import unittest

import pytest
from google.protobuf.timestamp_pb2 import Timestamp

from abci.malachite.v1.types_pb2 import (
    RequestFinalizeBlock,
)
from xian.config_paths import resolve_contracts_dir
from xian.methods.finalize_block import _rebalance_due
from xian.xian_abci import Xian

NODE_1 = "11" * 32
NODE_2 = "22" * 32
NODE_3 = "33" * 32
NODE_4 = "44" * 32


@pytest.mark.usefixtures("node_fixture")
class ValidatorEpochRebalanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = await Xian.create(constants=self.constants)
        self.addCleanup(self.app.client.close)
        self.addAsyncCleanup(self.app.close)

        self.driver = self.app.client.raw_driver
        contracts_dir = resolve_contracts_dir()

        contract_args = {
            "currency": {"initial_balances": {"xian-deployer": 100_000, "dao": 1000}},
            "chi_cost": {"initial_rate": 20},
            "rewards": None,
            "dao": None,
            "validator_penalties": None,
        }
        for contract_file in [
            "currency.s.py",
            "dao.s.py",
            "rewards.s.py",
            "chi_cost.s.py",
            "validator_penalties.s.py",
        ]:
            path = contracts_dir / contract_file
            code = path.read_text(encoding="utf-8")
            name = contract_file.split(".")[0]
            self.app.client.submit(
                code,
                name=name,
                constructor_args=contract_args[name],
            )

        members_code = (contracts_dir / "validators.s.py").read_text(encoding="utf-8")
        self.app.client.submit(
            members_code,
            name="validators",
            constructor_args={
                "genesis_nodes": [NODE_1, NODE_2, NODE_3],
                "genesis_registration_fee": 1000,
            },
        )
        self.membership = self.app.client.get_contract_proxy("validators")

    def create_finalize_block_request(self, height: int) -> RequestFinalizeBlock:
        timestamp = Timestamp()
        timestamp.seconds = height
        return RequestFinalizeBlock(
            height=height,
            time=timestamp,
            txs=[],
            hash=f"block-{height}".encode("utf-8"),
        )

    async def finalize_block(self, height: int):
        response = await self.app._finalize_block(self.create_finalize_block_request(height))
        await self.app.commit()
        return response

    async def test_finalize_block_runs_epoch_rebalance_without_user_transaction(
        self,
    ):
        incumbent = self.membership.active_validators.get()[0]
        challenger = NODE_4

        self.driver.set("validators.active_validators", [incumbent])
        self.driver.set("validators.candidates", [challenger])
        self.driver.set(f"validators.statuses:{incumbent}", "active")
        self.driver.set(f"validators.statuses:{challenger}", "approved")
        self.driver.set(f"validators.pending_registrations:{challenger}", False)
        self.driver.set(f"validators.pending_leave:{challenger}", False)
        self.driver.set(f"validators.self_bond:{incumbent}", 100)
        self.driver.set(f"validators.self_bond:{challenger}", 200)
        self.driver.set(f"validators.total_delegated:{incumbent}", 0)
        self.driver.set(f"validators.total_delegated:{challenger}", 0)
        self.driver.set(f"validators.delegator_lists:{incumbent}", [])
        self.driver.set(f"validators.delegator_lists:{challenger}", [])
        self.driver.set(f"validators.requested_power:{incumbent}", 10)
        self.driver.set(f"validators.requested_power:{challenger}", 21)
        self.driver.set(f"validators.powers:{incumbent}", 10)
        self.driver.set(f"validators.powers:{challenger}", 0)
        self.driver.set(f"validators.reward_keys:{incumbent}", incumbent)
        self.driver.set(f"validators.reward_keys:{challenger}", challenger)
        self.driver.set(f"validators.eligible_at_epoch:{challenger}", 1)
        self.driver.set("validators.config:selection_mode", "auto_top_n")
        self.driver.set("validators.config:max_new_power_bps", 10000)
        self.driver.set("validators.config:max_validators", 1)
        self.driver.set("validators.config:power_mode", "requested")
        self.driver.set("validators.config:rebalance_interval", 5)
        self.driver.set("validators.config:min_self_bond", 0)
        self.driver.set("validators.config:min_total_bond", 0)
        self.driver.set("validators.last_rebalance_epoch", 0)

        before = await self.finalize_block(4)
        self.assertEqual(self.membership.active_validators.get(), [incumbent])

        after = await self.finalize_block(5)

        self.assertEqual(self.membership.active_validators.get(), [challenger])
        self.assertEqual(self.membership.statuses[challenger], "active")
        self.assertEqual(self.membership.statuses[incumbent], "approved")
        self.assertEqual(self.membership.powers[challenger], 21)
        self.assertEqual(self.driver.get("validators.last_rebalance_epoch"), 1)
        self.assertNotEqual(
            before.app_hash,
            after.app_hash,
        )


@pytest.mark.parametrize(
    ("mode", "interval", "last", "due"),
    [
        (None, 1, None, False),
        ("manual", 1, None, False),
        ("hybrid", 7, None, True),
        # Height 7: epoch 1, 0 and 0, epoch 0 being done already.
        ("hybrid", 7, 0, True),
        ("hybrid", 8, 0, False),
        ("hybrid", 2**70, 0, False),
        ("hybrid", 7, 1, False),
        ("hybrid", 7, 2**70, False),
        # No usable interval: every block is an epoch.
        *[("hybrid", odd, 6, True) for odd in (0, -9, -(2**70), "8", True, None)],
        *[("hybrid", odd, 7, False) for odd in (0, "8", True)],
        # No usable record of the last epoch.
        *[("hybrid", 1, odd, True) for odd in (-(2**70), "9", True, [])],
    ],
)
def test_rebalance_due_like_the_native_application(mode, interval, last, due):
    records = {
        "validators.config:selection_mode": mode,
        "validators.config:rebalance_interval": interval,
        "validators.last_rebalance_epoch": last,
    }
    assert _rebalance_due(records, 7) is due

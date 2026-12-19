import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from xian_accounts import Ed25519Account
from xian_runtime_types.decimal import ContractingDecimal

from xian.constants import Constants
from xian.fee_policy import CHI_MINIMUMS_KEY, FEE_POLICY_KEY, ChiMinimums, TxFeePolicy
from xian.genesis_builder import build_single_validator_genesis
from xian.node_setup import (
    NodeConfigOptions,
    generate_validator_material,
    materialize_cometbft_home,
    render_node_configs,
    write_toml,
)
from xian.utils.block import store_genesis_block
from xian.utils.tx import transaction_bytes
from xian.xian_abci import Xian

FOUNDER_PRIVATE_KEY = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
FOUNDER_PUBLIC_KEY = Ed25519Account(FOUNDER_PRIVATE_KEY).public_key
RECIPIENT = "f" * 64


def _fresh_runtime_constants(home: Path):
    class RuntimeConstants(Constants):
        COMETBFT_HOME = home
        COMETBFT_CONFIG = home / "config" / "config.toml"
        XIAN_CONFIG = home / "config" / "xian.toml"
        COMETBFT_GENESIS = home / "config" / "genesis.json"
        STORAGE_HOME = home / "xian"

    return RuntimeConstants


def _approval_tx(*, chain_id: str, chi_supplied: int = 100_000) -> dict:
    nanos = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1_000_000_000)
    return {
        "payload": {
            "chain_id": chain_id,
            "contract": "currency",
            "function": "approve",
            "sender": FOUNDER_PUBLIC_KEY,
            "kwargs": {"amount": 7, "to": RECIPIENT},
            "nonce": 1,
            "chi_supplied": chi_supplied,
        },
        "metadata": {"signature": "integration-test"},
        "b_meta": {
            "height": 1,
            "nanos": nanos,
            "chain_id": chain_id,
            "hash": "fresh-network-test",
        },
    }


class FeePolicyFreshNetworkSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_network_fee_modes_boot_and_execute_as_configured(self):
        contracts_dir = Path(__file__).resolve().parents[3] / "xian-configs" / "contracts"
        cases = (
            {
                "mode": "free_metered",
                "chain_id": "xian-free-metered-test-1",
                "expected_charge_fees": False,
                "expected_balance_check": False,
            },
            {
                "mode": "paid_metered",
                "chain_id": "xian-paid-metered-test-1",
                "expected_charge_fees": True,
                "expected_balance_check": True,
            },
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            for index, case in enumerate(cases, start=1):
                home = Path(tmp_dir) / case["mode"] / ".cometbft"
                validator_material = generate_validator_material(f"{index:064x}")
                # The fee policy is chain state chosen at genesis, not node config.
                genesis = build_single_validator_genesis(
                    chain_id=case["chain_id"],
                    priv_validator_key=validator_material["priv_validator_key"],
                    founder_private_key=FOUNDER_PRIVATE_KEY,
                    network="local",
                    validator_name=f"validator-{index}",
                    contracts_dir=contracts_dir,
                    fee_policy={
                        "tx_fee_mode": case["mode"],
                        "max_tx_chi": 150_000,
                        "max_block_chi": 1_000_000,
                    },
                )
                genesis_entries = {
                    entry["key"]: entry["value"] for entry in genesis["abci_genesis"]["genesis"]
                }
                self.assertEqual(
                    genesis_entries[FEE_POLICY_KEY]["tx_fee_mode"],
                    case["mode"],
                )
                self.assertEqual(
                    genesis_entries[CHI_MINIMUMS_KEY], {"min_tx_chi": 250, "bytes_per_chi": 16}
                )
                configs = render_node_configs(
                    options=NodeConfigOptions(moniker=f"validator-{index}")
                )
                self.assertNotIn("tx_fee_mode", configs["xian"])
                materialize_cometbft_home(
                    home=home,
                    config=configs["cometbft"],
                    xian_config=configs["xian"],
                    genesis=genesis,
                    priv_validator_key=validator_material["priv_validator_key"],
                )

                app = await Xian.create(constants=_fresh_runtime_constants(home))
                try:
                    app.client.raw_driver.flush_full()
                    await store_genesis_block(
                        app.client,
                        app.genesis["abci_genesis"],
                    )
                    state_root = app.state_root_cache.rebuild(app.client.raw_driver.items().items())
                    self.assertEqual(
                        state_root.hex(),
                        app.genesis["abci_genesis"]["hash"],
                    )

                    self.assertEqual(app.tx_fee_policy.mode, case["mode"])
                    # Every chain fee mode carries its genesis caps.
                    self.assertEqual(app.tx_fee_policy.max_tx_chi, 150_000)
                    self.assertEqual(app.tx_fee_policy.max_block_chi, 1_000_000)
                    self.assertTrue(app.tx_fee_policy.meter_execution)
                    self.assertEqual(
                        app.tx_fee_policy.charge_fees,
                        case["expected_charge_fees"],
                    )
                    self.assertEqual(
                        app.tx_fee_policy.require_chi_balance,
                        case["expected_balance_check"],
                    )
                    self.assertEqual(
                        app.enable_tx_fee,
                        case["expected_charge_fees"],
                    )
                    self.assertEqual(
                        app.simulator.charge_fees,
                        case["expected_charge_fees"],
                    )
                    # Simulation never budgets more than the chain admits per transaction.
                    self.assertEqual(app.simulator.max_chi, 150_000)

                    balance_key = f"currency.balances:{FOUNDER_PUBLIC_KEY}"
                    starting_balance = app.client.raw_driver.get(balance_key)
                    tx = _approval_tx(chain_id=case["chain_id"])
                    [result] = app.tx_processor.process_block(
                        [tx], [transaction_bytes(tx)], fee_policy=app.tx_fee_policy
                    )
                    ending_balance = app.client.raw_driver.get(balance_key)

                    self.assertEqual(result["tx_result"]["status"], 0)
                    self.assertGreater(result["tx_result"]["chi_used"], 0)
                    self.assertEqual(
                        app.client.raw_driver.get(
                            f"currency.approvals:{FOUNDER_PUBLIC_KEY}:{RECIPIENT}"
                        ),
                        7,
                    )
                    rewards = result["tx_result"]["rewards"]
                    if case["expected_charge_fees"]:
                        # The fee is charged and paid out by the reward split;
                        # here the founder is the only validator and gets it
                        # all back.
                        rate = app.client.raw_driver.get("chi_cost.S:value")
                        fee = ContractingDecimal(result["tx_result"]["chi_used"]) / rate
                        paid = sum(
                            amount
                            for bucket in rewards.values()
                            for recipient, amount in bucket.items()
                            if recipient == FOUNDER_PUBLIC_KEY
                        )
                        self.assertEqual(ending_balance, starting_balance - fee + paid)
                        self.assertGreater(paid, 0)
                    else:
                        self.assertIsNone(rewards)
                        self.assertEqual(ending_balance, starting_balance)
                finally:
                    await app.close()

    async def test_fee_policy_follows_committed_state_and_rejects_node_config(self):
        contracts_dir = Path(__file__).resolve().parents[3] / "xian-configs" / "contracts"
        with tempfile.TemporaryDirectory() as tmp_dir:
            home = Path(tmp_dir) / ".cometbft"
            validator_material = generate_validator_material(f"{9:064x}")
            genesis = build_single_validator_genesis(
                chain_id="xian-fee-state-test-1",
                priv_validator_key=validator_material["priv_validator_key"],
                founder_private_key=FOUNDER_PRIVATE_KEY,
                network="local",
                contracts_dir=contracts_dir,
            )
            configs = render_node_configs(options=NodeConfigOptions(moniker="validator"))
            materialize_cometbft_home(
                home=home,
                config=configs["cometbft"],
                xian_config={**configs["xian"], "tx_fee_mode": "free_metered"},
                genesis=genesis,
                priv_validator_key=validator_material["priv_validator_key"],
            )
            with self.assertRaisesRegex(ValueError, "unknown xian.toml.*tx_fee_mode"):
                await Xian.create(constants=_fresh_runtime_constants(home))
            self.assertFalse((home / "xian" / "lmdb").exists())

            # The operator's simulation cap applies when it is below the chain's tx cap.
            write_toml(
                home / "config" / "xian.toml",
                {**configs["xian"], "simulation_max_chi": 50_000},
                overwrite=True,
            )
            app = await Xian.create(constants=_fresh_runtime_constants(home))
            try:
                self.assertEqual(app.tx_fee_policy.mode, "paid_metered")
                self.assertEqual(app.simulator.max_chi, 50_000)
                driver = app.client.raw_driver
                await store_genesis_block(app.client, app.genesis["abci_genesis"])
                # A governed state change takes effect once it is committed.
                free = TxFeePolicy.from_chain_state(
                    TxFeePolicy.free_metered(max_tx_chi=700, max_block_chi=7000).to_state(),
                    ChiMinimums().to_state(),
                )
                driver.set(FEE_POLICY_KEY, free.to_state())
                self.assertEqual(app.refresh_tx_fee_policy().mode, "paid_metered")
                driver.commit()
                self.assertEqual(app.refresh_tx_fee_policy(), free)
                self.assertFalse(app.enable_tx_fee)
                self.assertFalse(app.simulator.charge_fees)
                # A lower committed tx cap lowers the simulation budget with it.
                self.assertEqual(app.simulator.max_chi, 700)
            finally:
                await app.close()


if __name__ == "__main__":
    unittest.main()

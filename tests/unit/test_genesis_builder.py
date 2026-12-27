import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pytest
from contracting.local import ContractingClient
from contracting.runtime_features import runtime_feature_state_key
from contracting.storage.driver import Driver
from genesis_bundle_support import seed_chi_rate
from xian_accounts import Ed25519Account
from xian_runtime_types.encoding import encode
from xian_runtime_types.time import Datetime
from xian_vm_core import TxRun, execute_tx

from xian.evidence_policy import EVIDENCE_POLICY_KEY, EvidencePolicy, genesis_time_nanos
from xian.execution_engine import vm_call_context
from xian.genesis_builder import (
    _local_currency_args,
    build_bundle_network_genesis,
    build_genesis_block,
    build_local_network_genesis,
    build_network_genesis,
    build_single_validator_genesis,
    build_validator_genesis_entry_from_public_key,
    derive_genesis_validators_from_bundle,
    update_network_genesis,
    write_genesis_block,
)
from xian.state_root import StateRootCache
from xian.utils.block import apply_state_changes_from_block


CURRENCY_SOURCE = """allocations = Variable()
@construct
def seed(initial_balances: dict):
    allocations.set(initial_balances)
@export
def balance_of(address: str):
    return allocations.get()[address]
"""


class GenesisBuilderTests(unittest.TestCase):
    def test_local_contract_bundle_leaves_private_pools_disabled(self):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        contracts_dir = Path(__file__).resolve().parents[3] / "xian-configs" / "contracts"

        genesis_block = build_genesis_block(
            founder_private_key=founder_private_key,
            network="local",
            contracts_dir=contracts_dir,
        )

        state_by_key = {entry["key"]: entry["value"] for entry in genesis_block["genesis"]}
        self.assertNotIn("zk_registry.__source__", state_by_key)
        self.assertNotIn("con_native_shielded_pool.__source__", state_by_key)
        self.assertIs(state_by_key["__runtime_features.matrict"], False)
        self.assertEqual(state_by_key[runtime_feature_state_key("zk")], False)

    def test_genesis_hash_matches_serialized_import_state_root(self):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        contracts_dir = Path(__file__).resolve().parents[3] / "xian-configs" / "contracts"

        async def build_imported_root(genesis_block):
            loaded_genesis = json.loads(encode(genesis_block))
            with tempfile.TemporaryDirectory() as tmp_dir:
                client = ContractingClient(vm_profile="xian_vm_v2", storage_home=Path(tmp_dir))
                self.addCleanup(client.close)
                client.raw_driver.flush_full()
                apply_state_changes_from_block(
                    client,
                    loaded_genesis,
                )
                return StateRootCache.from_driver(client.raw_driver).root_hash.hex()

        genesis_block = build_genesis_block(
            founder_private_key=founder_private_key,
            network="local",
            contracts_dir=contracts_dir,
        )

        self.assertEqual(
            genesis_block["hash"],
            asyncio.run(build_imported_root(genesis_block)),
        )

    def test_build_genesis_block_uses_importable_contract_bundle(self):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

        with tempfile.TemporaryDirectory() as tmp_dir:
            contracts_dir = Path(tmp_dir) / "contracts"
            contracts_dir.mkdir()
            (contracts_dir / "seed_contract.s.py").write_text(
                "owner_value = Variable()\n\n"
                "@construct\n"
                "def seed(founder: str):\n"
                "    owner_value.set(founder)\n\n"
                "@export\n"
                "def get_owner():\n"
                "    return owner_value.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "contracts_test.json").write_text(
                json.dumps(
                    {
                        "extension": ".s.py",
                        "contracts": [
                            {
                                "name": "seed_contract",
                                "submit_as": "con_seed",
                                "owner": None,
                                "constructor_args": {"founder": "%%founder_public_key%%"},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            seed_chi_rate(contracts_dir)
            genesis_block = build_genesis_block(
                founder_private_key=founder_private_key,
                network="test",
                contracts_dir=contracts_dir,
            )

        wallet = Ed25519Account(founder_private_key)
        state_by_key = {entry["key"]: entry["value"] for entry in genesis_block["genesis"]}

        self.assertEqual(genesis_block["number"], "0")
        self.assertEqual(genesis_block["origin"]["sender"], wallet.public_key)
        self.assertTrue(genesis_block["origin"]["signature"])
        self.assertIn("submission.__source__", state_by_key)
        self.assertIn("submission.__xian_ir_v1__", state_by_key)
        self.assertIn("con_seed.__source__", state_by_key)
        self.assertIn("con_seed.__xian_ir_v1__", state_by_key)
        self.assertEqual(state_by_key["con_seed.owner_value"], wallet.public_key)

    def test_genesis_contract_deploy_matches_native_submission_path(self):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        fixed_now = Datetime(2026, 4, 12, 12, 0)
        source = (
            "owner_value = Variable()\n"
            "limits = Variable()\n"
            "ratios = Variable()\n\n"
            "@construct\n"
            "def seed(founder: str, limits_arg: list[int], ratios_arg: list[decimal]):\n"
            "    owner_value.set(founder)\n"
            "    limits.set(limits_arg)\n"
            "    ratios.set(ratios_arg)\n\n"
            "@export\n"
            "def get_owner():\n"
            "    return owner_value.get()\n"
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            contracts_dir = Path(tmp_dir) / "contracts"
            contracts_dir.mkdir()
            (contracts_dir / "seed_contract.s.py").write_text(
                source,
                encoding="utf-8",
            )
            (contracts_dir / "contracts_test.json").write_text(
                json.dumps(
                    {
                        "extension": ".s.py",
                        "contracts": [
                            {
                                "name": "seed_contract",
                                "submit_as": "con_seed_native_probe",
                                "owner": "owner-vk",
                                "constructor_args": {
                                    "founder": "%%founder_public_key%%",
                                    "limits_arg": [1, 2, 3],
                                    "ratios_arg": [],
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            runs = []
            with (
                mock.patch(
                    "xian.genesis_builder.parse_genesis_time",
                    return_value=fixed_now,
                ),
                mock.patch(
                    "xian.genesis_builder.execute_tx",
                    side_effect=lambda *args, **kwargs: (
                        runs.append(execute_tx(*args, **kwargs)) or runs[-1]
                    ),
                ) as native_execute,
            ):
                seed_chi_rate(contracts_dir)
                genesis_block = build_genesis_block(
                    founder_private_key=founder_private_key,
                    network="test",
                    contracts_dir=contracts_dir,
                )
            # The deploys (the probe, then chi_cost) run in Rust; a direct
            # deployment on a fresh chain below is the reference.
            self.assertEqual(native_execute.call_count, 2)
            self.assertTrue(all(isinstance(run, TxRun) for run in runs))
            probe_call = native_execute.call_args_list[0].kwargs
            self.assertEqual(probe_call["kwargs"]["name"], "con_seed_native_probe")
            self.assertEqual(probe_call["contract_name"], "submission")
            self.assertEqual(probe_call["function_name"], "submit_contract")

            native_driver = Driver(vm_profile="xian_vm_v2", storage_home=Path(tmp_dir) / "native")
            self.addCleanup(native_driver.close)
            native_driver.flush_full()
            ContractingClient(vm_profile="xian_vm_v2", driver=native_driver)
            call = {
                "sender": "sys",
                "contract_name": "submission",
                "function_name": "submit_contract",
                "kwargs": {
                    "name": "con_seed_native_probe",
                    "code": source,
                    "owner": "owner-vk",
                    "constructor_args": {
                        "founder": Ed25519Account(founder_private_key).public_key,
                        "limits_arg": [1, 2, 3],
                        "ratios_arg": [],
                    },
                },
            }
            environment = {
                "now": fixed_now,
                "block_num": 0,
                "block_hash": "",
                "chain_id": "genesis-test",
            }
            storage, overlay = native_driver.committed_storage()
            native_output = execute_tx(
                storage,
                overlay,
                **call,
                context=vm_call_context(**call, environment=environment),
                meter=False,
                protocol=1,
            )
            self.assertEqual(native_output.status_code, 0)
            native_driver.commit()
            native_driver.flush_cache()

        genesis_state = {
            entry["key"]: entry["value"]
            for entry in genesis_block["genesis"]
            if entry["key"].startswith("con_seed_native_probe.")
        }
        native_state = native_driver.items(prefix="con_seed_native_probe.")

        self.assertEqual(genesis_state, native_state)

    def test_write_and_update_network_genesis(self):
        abci_genesis = {
            "hash": "abc",
            "number": "0",
            "nanos": 0,
            "genesis": [
                {"key": EVIDENCE_POLICY_KEY, "value": EvidencePolicy.seed(0).to_state()},
                {"key": "con_seed.owner_value", "value": "vk"},
            ],
            "origin": {"sender": "vk", "signature": "sig"},
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            genesis_block_path = Path(tmp_dir) / "out" / "genesis_block.json"
            write_genesis_block(genesis_block_path, abci_genesis)
            self.assertEqual(
                json.loads(genesis_block_path.read_text(encoding="utf-8")),
                abci_genesis,
            )

            network_genesis_path = Path(tmp_dir) / "genesis.json"
            network_genesis_path.write_text(
                json.dumps(
                    {
                        "chain_id": "xian-local-1",
                        "initial_height": "0",
                        "genesis_time": "1970-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )

            update_network_genesis(
                network_genesis_path,
                abci_genesis=abci_genesis,
            )

            updated = json.loads(network_genesis_path.read_text(encoding="utf-8"))

        self.assertEqual(updated["abci_genesis"], abci_genesis)
        self.assertEqual(updated["initial_height"], "1")
        self.assertEqual(updated["app_hash"], "abc")

    def test_write_genesis_block_preserves_existing_wire_tags(self):
        genesis = {"genesis": [{"key": "currency.balances:alice", "value": {"__fixed__": "1.23"}}]}
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "genesis_block.json"
            write_genesis_block(path, genesis)
            self.assertEqual(json.loads(path.read_text()), genesis)

    def test_update_loaded_genesis_preserves_tagged_wire_fields(self):
        original = {
            "chain_id": "xian-local-1",
            "initial_height": "0",
            "app_state": {"balance": {"__fixed__": "2"}},
            "genesis_time": "1970-01-01T00:00:00Z",
        }
        replacement = {
            "hash": "abc",
            "number": "0",
            "nanos": 0,
            "genesis": [
                {"key": EVIDENCE_POLICY_KEY, "value": EvidencePolicy.seed(0).to_state()},
                {"key": "currency.balances:alice", "value": {"__fixed__": "1.23"}},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "genesis.json"
            path.write_text(json.dumps(original), encoding="utf-8")
            update_network_genesis(path, abci_genesis=replacement)
            saved = json.loads(path.read_text())
        self.assertEqual(saved["app_state"], original["app_state"])
        self.assertEqual(saved["abci_genesis"], replacement)
        self.assertEqual(saved["initial_height"], "1")
        self.assertEqual(saved["app_hash"], "abc")

    def test_build_genesis_block_applies_constructor_overrides(self):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

        with tempfile.TemporaryDirectory() as tmp_dir:
            contracts_dir = Path(tmp_dir) / "contracts"
            contracts_dir.mkdir()
            (contracts_dir / "foundation.s.py").write_text(
                "foundation_vk = Variable()\n\n"
                "@construct\n"
                "def seed(vk: str):\n"
                "    foundation_vk.set(vk)\n\n"
                "@export\n"
                "def get_vk():\n"
                "    return foundation_vk.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "validators.s.py").write_text(
                "active_validators = Variable()\nfee = Variable()\n\n"
                "@construct\n"
                "def seed(genesis_nodes: list, genesis_registration_fee: int):\n"
                "    active_validators.set(genesis_nodes)\n"
                "    fee.set(genesis_registration_fee)\n\n"
                "@export\n"
                "def get_nodes():\n"
                "    return active_validators.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "contracts_local.json").write_text(
                json.dumps(
                    {
                        "extension": ".s.py",
                        "contracts": [
                            {
                                "name": "foundation",
                                "owner": None,
                                "constructor_args": {"vk": "old-vk"},
                            },
                            {
                                "name": "validators",
                                "owner": None,
                                "constructor_args": {
                                    "genesis_nodes": ["old-node"],
                                    "genesis_registration_fee": 1,
                                },
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            seed_chi_rate(contracts_dir)
            genesis_block = build_genesis_block(
                founder_private_key=founder_private_key,
                network="local",
                contracts_dir=contracts_dir,
                constructor_overrides={
                    "foundation": {"vk": "new-vk"},
                    "validators": {
                        "genesis_nodes": ["node-a"],
                        "genesis_registration_fee": 123,
                    },
                },
            )

        state_by_key = {entry["key"]: entry["value"] for entry in genesis_block["genesis"]}
        self.assertEqual(state_by_key["foundation.foundation_vk"], "new-vk")
        self.assertEqual(state_by_key["validators.active_validators"], ["node-a"])
        self.assertEqual(state_by_key["validators.fee"], 123)

    def test_build_network_genesis_includes_validator_entry(self):
        abci_genesis = {
            "hash": "abc",
            "number": "0",
            "nanos": genesis_time_nanos("2026-03-13T12:00:00.000000Z"),
            "genesis": [
                {
                    "key": EVIDENCE_POLICY_KEY,
                    "value": EvidencePolicy.seed(
                        0, nanos=genesis_time_nanos("2026-03-13T12:00:00.000000Z")
                    ).to_state(),
                }
            ],
            "origin": {"sender": "vk", "signature": "sig"},
        }
        validator = build_validator_genesis_entry_from_public_key(
            public_key_hex="11" * 32,
            power=15,
            name="validator-1",
        )
        genesis = build_network_genesis(
            chain_id="xian-local-1",
            abci_genesis=abci_genesis,
            validators=[validator],
            genesis_time="2026-03-13T12:00:00.000000Z",
        )

        self.assertEqual(genesis["chain_id"], "xian-local-1")
        self.assertEqual(genesis["initial_height"], "1")
        self.assertEqual(genesis["app_hash"], "abc")
        self.assertEqual(genesis["validators"][0]["power"], "15")
        self.assertEqual(genesis["validators"][0]["name"], "validator-1")
        self.assertEqual(genesis["abci_genesis"], abci_genesis)

    def test_build_validator_genesis_entry_from_public_key(self):
        validator = build_validator_genesis_entry_from_public_key(
            public_key_hex=("ee06a34cf08bf72ce592d26d36b90c79daba2829ba9634992d034318160d49f9"),
            power=15,
        )

        self.assertEqual(validator["address"], "8ABB2DE01AE15C5F4EBD0D4455C6BCD9047B7CBB")
        self.assertEqual(validator["power"], "15")
        self.assertEqual(
            validator["pub_key"]["value"],
            "7gajTPCL9yzlktJtNrkMedq6KCm6ljSZLQNDGBYNSfk=",
        )

    def test_derive_genesis_validators_from_bundle(self):
        contracts_dir = Path(__file__).resolve().parents[3] / "xian-configs" / "contracts"

        validators = derive_genesis_validators_from_bundle(
            network="local",
            contracts_dir=contracts_dir,
        )

        self.assertEqual(len(validators), 1)
        self.assertEqual(validators[0]["address"], "8ABB2DE01AE15C5F4EBD0D4455C6BCD9047B7CBB")

    def test_derive_genesis_validators_from_bundle_uses_declared_powers(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            contracts_dir = Path(tmp_dir) / "contracts"
            contracts_dir.mkdir()
            (contracts_dir / "contracts_test.json").write_text(
                json.dumps(
                    {
                        "extension": ".s.py",
                        "contracts": [
                            {
                                "name": "validators",
                                "owner": None,
                                "constructor_args": {
                                    "genesis_nodes": [
                                        "ee06a34cf08bf72ce592d26d36b90c79"
                                        "daba2829ba9634992d034318160d49f9",
                                        "7fa496ca2438e487cc45a8a27fd95b2e"
                                        "fe373223f7b72868fbab205d686be48e",
                                    ],
                                    "default_node_power": 17,
                                    "genesis_powers": {
                                        "7fa496ca2438e487cc45a8a27fd95b2e"
                                        "fe373223f7b72868fbab205d686be48e": 23
                                    },
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            validators = derive_genesis_validators_from_bundle(
                network="test",
                contracts_dir=contracts_dir,
            )

        self.assertEqual(validators[0]["power"], "17")
        self.assertEqual(validators[1]["power"], "23")

    def test_build_bundle_network_genesis_uses_bundle_seed_validators(self):
        contracts_dir = Path(__file__).resolve().parents[3] / "xian-configs" / "contracts"

        genesis = build_bundle_network_genesis(
            chain_id="xian-local-1",
            network="local",
            contracts_dir=contracts_dir,
            genesis_time="2026-03-30T00:00:00.000000Z",
        )

        self.assertEqual(genesis["chain_id"], "xian-local-1")
        self.assertEqual(genesis["genesis_time"], "2026-03-30T00:00:00.000000Z")
        self.assertEqual(
            genesis["abci_genesis"]["origin"],
            {"sender": "", "signature": ""},
        )
        state = {r["key"]: r["value"] for r in genesis["abci_genesis"]["genesis"]}
        preset = "ee06a34cf08bf72ce592d26d36b90c79daba2829ba9634992d034318160d49f9"
        self.assertEqual(str(state["currency.balances:" + preset]), "11111111.1")
        self.assertEqual(len(genesis["validators"]), 1)
        self.assertEqual(
            genesis["validators"][0]["address"],
            "8ABB2DE01AE15C5F4EBD0D4455C6BCD9047B7CBB",
        )

    def test_local_bundle_pins_validators_policy_in_genesis(self):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        contracts_dir = Path(__file__).resolve().parents[3] / "xian-configs" / "contracts"

        genesis_block = build_genesis_block(
            founder_private_key=founder_private_key,
            network="local",
            contracts_dir=contracts_dir,
        )

        state_by_key = {entry["key"]: entry["value"] for entry in genesis_block["genesis"]}

        self.assertEqual(state_by_key["validators.config:selection_mode"], "manual")
        self.assertEqual(state_by_key["validators.config:max_validators"], 5)
        self.assertEqual(state_by_key["validators.config:max_commission_bps"], 10000)
        self.assertEqual(state_by_key["validators.config:slash_destination"], "dao")
        self.assertEqual(
            state_by_key[
                "validators.powers:ee06a34cf08bf72ce592d26d36b90c79daba2829ba9634992d034318160d49f9"
            ],
            10,
        )

    def test_build_single_validator_genesis_uses_founder_and_validator_inputs(
        self,
    ):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        wallet = Ed25519Account(founder_private_key)

        with tempfile.TemporaryDirectory() as tmp_dir:
            contracts_dir = Path(tmp_dir) / "contracts"
            contracts_dir.mkdir()
            (contracts_dir / "currency.s.py").write_text(CURRENCY_SOURCE, encoding="utf-8")
            (contracts_dir / "foundation.s.py").write_text(
                "foundation_vk = Variable()\n\n"
                "@construct\n"
                "def seed(vk: str):\n"
                "    foundation_vk.set(vk)\n\n"
                "@export\n"
                "def get_vk():\n"
                "    return foundation_vk.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "validators.s.py").write_text(
                "active_validators = Variable()\nfee = Variable()\n\n"
                "@construct\n"
                "def seed(genesis_nodes: list, genesis_registration_fee: int):\n"
                "    active_validators.set(genesis_nodes)\n"
                "    fee.set(genesis_registration_fee)\n\n"
                "@export\n"
                "def get_nodes():\n"
                "    return active_validators.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "contracts_local.json").write_text(
                json.dumps(
                    {
                        "extension": ".s.py",
                        "contracts": [
                            {
                                "name": "currency",
                                "owner": None,
                                "local_founder_account": "preset",
                                "constructor_args": {
                                    "initial_balances": {"preset": "15", "dao": "4"}
                                },
                            },
                            {
                                "name": "foundation",
                                "owner": None,
                                "constructor_args": {"vk": "old-vk"},
                            },
                            {
                                "name": "validators",
                                "owner": None,
                                "constructor_args": {
                                    "genesis_nodes": ["old-node"],
                                    "genesis_registration_fee": 1,
                                },
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            seed_chi_rate(contracts_dir)
            genesis = build_single_validator_genesis(
                chain_id="xian-local-1",
                validator_public_key_hex=wallet.public_key,
                founder_private_key=founder_private_key,
                network="local",
                validator_name="validator-1",
                validator_power=25,
                registration_fee=321,
                contracts_dir=contracts_dir,
            )

        state_by_key = {
            entry["key"]: entry["value"] for entry in genesis["abci_genesis"]["genesis"]
        }
        self.assertEqual(state_by_key["currency.allocations"], {wallet.public_key: "15", "dao": "4"})
        self.assertEqual(state_by_key["foundation.foundation_vk"], wallet.public_key)
        self.assertEqual(state_by_key["validators.active_validators"], [wallet.public_key])
        self.assertEqual(state_by_key["validators.fee"], 321)
        self.assertEqual(genesis["validators"][0]["power"], "25")
        self.assertEqual(genesis["validators"][0]["name"], "validator-1")

    def test_build_local_network_genesis_supports_multiple_validators(self):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        validator_two_private_key = (
            "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
        )
        founder_wallet = Ed25519Account(founder_private_key)
        validator_two_wallet = Ed25519Account(validator_two_private_key)

        with tempfile.TemporaryDirectory() as tmp_dir:
            contracts_dir = Path(tmp_dir) / "contracts"
            contracts_dir.mkdir()
            (contracts_dir / "currency.s.py").write_text(CURRENCY_SOURCE, encoding="utf-8")
            (contracts_dir / "foundation.s.py").write_text(
                "foundation_vk = Variable()\n\n"
                "@construct\n"
                "def seed(vk: str):\n"
                "    foundation_vk.set(vk)\n\n"
                "@export\n"
                "def get_vk():\n"
                "    return foundation_vk.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "validators.s.py").write_text(
                "active_validators = Variable()\nfee = Variable()\n\n"
                "@construct\n"
                "def seed(genesis_nodes: list, genesis_registration_fee: int):\n"
                "    active_validators.set(genesis_nodes)\n"
                "    fee.set(genesis_registration_fee)\n\n"
                "@export\n"
                "def get_nodes():\n"
                "    return active_validators.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "contracts_local.json").write_text(
                json.dumps(
                    {
                        "extension": ".s.py",
                        "contracts": [
                            {
                                "name": "currency",
                                "owner": None,
                                "local_founder_account": "preset",
                                "constructor_args": {
                                    "initial_balances": {"preset": "15", "dao": "4"}
                                },
                            },
                            {
                                "name": "foundation",
                                "owner": None,
                                "constructor_args": {"vk": "old-vk"},
                            },
                            {
                                "name": "validators",
                                "owner": None,
                                "constructor_args": {
                                    "genesis_nodes": ["old-node"],
                                    "genesis_registration_fee": 1,
                                },
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            seed_chi_rate(contracts_dir)
            genesis = build_local_network_genesis(
                chain_id="xian-local-1",
                founder_private_key=founder_private_key,
                validators=[
                    {
                        "account_public_key": founder_wallet.public_key,
                        "name": "validator-1",
                        "power": 10,
                        "validator_public_key_hex": founder_wallet.public_key,
                    },
                    {
                        "account_public_key": validator_two_wallet.public_key,
                        "name": "validator-2",
                        "power": 25,
                        "validator_public_key_hex": validator_two_wallet.public_key,
                    },
                ],
                network="local",
                registration_fee=321,
                contracts_dir=contracts_dir,
            )

        state_by_key = {
            entry["key"]: entry["value"] for entry in genesis["abci_genesis"]["genesis"]
        }
        self.assertEqual(state_by_key["currency.allocations"], {founder_wallet.public_key: "15", "dao": "4"})
        self.assertEqual(state_by_key["foundation.foundation_vk"], founder_wallet.public_key)
        self.assertEqual(
            state_by_key["validators.active_validators"],
            [founder_wallet.public_key, validator_two_wallet.public_key],
        )
        self.assertEqual(state_by_key["validators.fee"], 321)
        self.assertEqual(len(genesis["validators"]), 2)
        self.assertEqual(
            genesis["validators"][1],
            build_validator_genesis_entry_from_public_key(
                public_key_hex=validator_two_wallet.public_key,
                name="validator-2",
                power=25,
            ),
        )

    def test_build_local_network_genesis_applies_validator_constructor_overrides(self):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        founder_wallet = Ed25519Account(founder_private_key)

        with tempfile.TemporaryDirectory() as tmp_dir:
            contracts_dir = Path(tmp_dir) / "contracts"
            contracts_dir.mkdir()
            (contracts_dir / "currency.s.py").write_text(CURRENCY_SOURCE, encoding="utf-8")
            (contracts_dir / "foundation.s.py").write_text(
                "foundation_vk = Variable()\n\n"
                "@construct\n"
                "def seed(vk: str):\n"
                "    foundation_vk.set(vk)\n\n"
                "@export\n"
                "def get_vk():\n"
                "    return foundation_vk.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "validators.s.py").write_text(
                "active_validators = Variable()\n"
                "fee = Variable()\n"
                "config = Hash()\n\n"
                "@construct\n"
                "def seed(\n"
                "    genesis_nodes: list,\n"
                "    genesis_registration_fee: int,\n"
                "    selection_mode: str = 'manual',\n"
                "    max_validators: int = 5,\n"
                "):\n"
                "    active_validators.set(genesis_nodes)\n"
                "    fee.set(genesis_registration_fee)\n"
                "    config['selection_mode'] = selection_mode\n"
                "    config['max_validators'] = max_validators\n\n"
                "@export\n"
                "def get_nodes():\n"
                "    return active_validators.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "contracts_local.json").write_text(
                json.dumps(
                    {
                        "extension": ".s.py",
                        "contracts": [
                            {
                                "name": "currency",
                                "owner": None,
                                "local_founder_account": "preset",
                                "constructor_args": {
                                    "initial_balances": {"preset": "15", "dao": "4"}
                                },
                            },
                            {
                                "name": "foundation",
                                "owner": None,
                                "constructor_args": {"vk": "old-vk"},
                            },
                            {
                                "name": "validators",
                                "owner": None,
                                "constructor_args": {
                                    "genesis_nodes": ["old-node"],
                                    "genesis_registration_fee": 1,
                                    "selection_mode": "manual",
                                    "max_validators": 5,
                                },
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            seed_chi_rate(contracts_dir)
            genesis = build_local_network_genesis(
                chain_id="xian-local-1",
                founder_private_key=founder_private_key,
                validators=[
                    {
                        "account_public_key": founder_wallet.public_key,
                        "name": "validator-1",
                        "power": 10,
                        "validator_public_key_hex": founder_wallet.public_key,
                    },
                ],
                network="local",
                registration_fee=321,
                contracts_dir=contracts_dir,
                validator_constructor_overrides={
                    "selection_mode": "hybrid",
                    "max_validators": 7,
                },
            )

        state_by_key = {
            entry["key"]: entry["value"] for entry in genesis["abci_genesis"]["genesis"]
        }
        self.assertEqual(
            state_by_key["validators.active_validators"],
            [founder_wallet.public_key],
        )
        self.assertEqual(state_by_key["validators.fee"], 321)
        self.assertEqual(state_by_key["validators.config:selection_mode"], "hybrid")
        self.assertEqual(state_by_key["validators.config:max_validators"], 7)

    def test_build_local_network_genesis_overrides_bundle_validator_metadata(self):
        founder_private_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        validator_two_private_key = (
            "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
        )
        founder_wallet = Ed25519Account(founder_private_key)
        validator_two_wallet = Ed25519Account(validator_two_private_key)

        with tempfile.TemporaryDirectory() as tmp_dir:
            contracts_dir = Path(tmp_dir) / "contracts"
            contracts_dir.mkdir()
            (contracts_dir / "currency.s.py").write_text(CURRENCY_SOURCE, encoding="utf-8")
            (contracts_dir / "foundation.s.py").write_text(
                "foundation_vk = Variable()\n\n"
                "@construct\n"
                "def seed(vk: str):\n"
                "    foundation_vk.set(vk)\n\n"
                "@export\n"
                "def get_vk():\n"
                "    return foundation_vk.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "validators.s.py").write_text(
                "active_validators = Variable()\n"
                "fee = Variable()\n"
                "powers = Hash()\n"
                "reward_keys = Hash()\n\n"
                "@construct\n"
                "def seed(\n"
                "    genesis_nodes: list,\n"
                "    genesis_registration_fee: int,\n"
                "    genesis_powers: dict = None,\n"
                "    genesis_reward_keys: dict = None,\n"
                "):\n"
                "    active_validators.set(genesis_nodes)\n"
                "    fee.set(genesis_registration_fee)\n"
                "    for node in genesis_nodes:\n"
                "        powers[node] = genesis_powers[node]\n"
                "        reward_keys[node] = genesis_reward_keys[node]\n\n"
                "@export\n"
                "def get_nodes():\n"
                "    return active_validators.get()\n",
                encoding="utf-8",
            )
            (contracts_dir / "contracts_testnet.json").write_text(
                json.dumps(
                    {
                        "extension": ".s.py",
                        "contracts": [
                            {
                                "name": "currency",
                                "owner": None,
                                "local_founder_account": "preset",
                                "constructor_args": {
                                    "initial_balances": {"preset": "15", "dao": "4"}
                                },
                            },
                            {
                                "name": "foundation",
                                "owner": None,
                                "constructor_args": {"vk": "old-vk"},
                            },
                            {
                                "name": "validators",
                                "owner": None,
                                "constructor_args": {
                                    "genesis_nodes": ["old-node"],
                                    "genesis_powers": {"old-node": 99},
                                    "genesis_reward_keys": {"old-node": "old-reward-key"},
                                    "genesis_registration_fee": 1,
                                },
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            seed_chi_rate(contracts_dir)
            genesis = build_local_network_genesis(
                chain_id="xian-testnet-local-1",
                founder_private_key=founder_private_key,
                validators=[
                    {
                        "account_public_key": founder_wallet.public_key,
                        "name": "validator-1",
                        "power": 12,
                        "reward_key": "reward-key-1",
                        "validator_public_key_hex": founder_wallet.public_key,
                    },
                    {
                        "account_public_key": validator_two_wallet.public_key,
                        "name": "validator-2",
                        "power": 18,
                        "validator_public_key_hex": validator_two_wallet.public_key,
                    },
                ],
                network="testnet",
                registration_fee=321,
                contracts_dir=contracts_dir,
            )

        state_by_key = {
            entry["key"]: entry["value"] for entry in genesis["abci_genesis"]["genesis"]
        }
        self.assertEqual(
            state_by_key["validators.active_validators"],
            [founder_wallet.public_key, validator_two_wallet.public_key],
        )
        self.assertEqual(
            state_by_key[f"validators.powers:{founder_wallet.public_key}"],
            12,
        )
        self.assertEqual(
            state_by_key[f"validators.powers:{validator_two_wallet.public_key}"],
            18,
        )
        self.assertEqual(
            state_by_key[f"validators.reward_keys:{founder_wallet.public_key}"],
            "reward-key-1",
        )
        self.assertEqual(
            state_by_key[f"validators.reward_keys:{validator_two_wallet.public_key}"],
            validator_two_wallet.public_key,
        )
        self.assertEqual(genesis["validators"][0]["power"], "12")
        self.assertEqual(genesis["validators"][1]["power"], "18")


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("rate", [0, -5])
def test_genesis_refuses_a_chi_rate_the_node_cannot_price_fees_with(rate):
    contracts_dir = Path(__file__).resolve().parents[3] / "xian-configs" / "contracts"
    with pytest.raises(ValueError, match="chi rate"):
        build_genesis_block(
            founder_private_key="01" * 32,
            network="local",
            contracts_dir=contracts_dir,
            constructor_overrides={"chi_cost": {"initial_rate": rate}},
        )


def test_network_genesis_rejects_an_exported_checkpoint(tmp_path):
    checkpoint = {
        "number": "1",
        "nanos": 0,
        "genesis": [{"key": EVIDENCE_POLICY_KEY, "value": EvidencePolicy.seed(0).to_state()}],
    }
    with pytest.raises(ValueError, match="fresh genesis"):
        build_network_genesis(chain_id="xian-local-1", abci_genesis=checkpoint)
    path = tmp_path / "genesis.json"
    original = '{"genesis_time":"1970-01-01T00:00:00Z"}'
    path.write_text(original)
    with pytest.raises(ValueError, match="fresh genesis"):
        update_network_genesis(path, abci_genesis=checkpoint)
    assert path.read_text() == original


def _local_validator_powers(mode):
    members = [Ed25519Account(byte * 32).public_key for byte in ("11", "22", "33")]
    return build_local_network_genesis(
        chain_id="xian-local-1",
        founder_private_key="11" * 32,
        validators=[
            {"account_public_key": member, "validator_public_key_hex": member, "power": power}
            for member, power in zip(members, [1, "2", 3], strict=True)
        ],
        validator_constructor_overrides={"power_mode": mode},
    )


def test_local_requested_powers_reach_both_contract_and_consensus():
    genesis = _local_validator_powers("requested")
    state = {e["key"]: e["value"] for e in genesis["abci_genesis"]["genesis"]}
    members = state["validators.active_validators"]
    assert [v["power"] for v in genesis["validators"]] == ["1", "2", "3"]
    assert [state[f"validators.powers:{m}"] for m in members] == [1, 2, 3]


def test_local_equal_mode_rejects_mismatched_powers_before_init_chain():
    with pytest.raises(ValueError, match="Genesis power mode mismatch"):
        _local_validator_powers("equal")


def test_local_validator_reward_destination_changes_only_when_requested():
    member = Ed25519Account("11" * 32).public_key
    recipient = Ed25519Account("22" * 32).public_key
    key = f"validators.reward_keys:{member}"

    def build(**metadata):
        return build_local_network_genesis(
            chain_id="xian-local-1",
            founder_private_key="11" * 32,
            validators=[
                {
                    "account_public_key": member,
                    "validator_public_key_hex": member,
                    **metadata,
                }
            ],
            genesis_time="2026-01-02T03:04:05.123456Z",
        )

    default = build()
    assert default == build(reward_key=member)
    redirected = build(reward_key=recipient)
    assert redirected["validators"] == default["validators"]
    state = {e["key"]: e["value"] for e in default["abci_genesis"]["genesis"]}
    assert state[key] == member
    state[key] = recipient
    assert {e["key"]: e["value"] for e in redirected["abci_genesis"]["genesis"]} == state
    assert redirected["app_hash"] != default["app_hash"]
    assert redirected["app_hash"] == redirected["abci_genesis"]["hash"]

@pytest.mark.parametrize("founder", ["preset", "other"])
def test_local_founder_override_leaves_bundle_unchanged(founder):
    balances = {"preset": "5", "dao": "7"}
    entry = {"name": "currency", "constructor_args": {"initial_balances": balances}}
    bundle = {"contracts": [entry]}
    assert _local_currency_args(bundle, founder) == {}
    entry["local_founder_account"] = "preset"
    assert _local_currency_args(bundle, founder) == {"initial_balances": {founder: "5", "dao": "7"}}
    assert balances == {"preset": "5", "dao": "7"}


@pytest.mark.parametrize(("preset", "message"), [("unknown", "Missing"), ("preset", "Duplicate")])
def test_local_founder_override_rejects_ambiguous_allocations(preset, message):
    entry = {
        "name": "currency",
        "local_founder_account": preset,
        "constructor_args": {"initial_balances": {"preset": "5", "founder": "7"}},
    }
    with pytest.raises(ValueError, match=message):
        _local_currency_args({"contracts": [entry]}, "founder")


def test_genesis_constructors_run_in_block_zero(tmp_path):
    """The seats of a DAO count from the block that hands them out."""
    entries = [
        {"name": "clock", "owner": None, "constructor_args": None},
        {"name": "validators", "owner": None, "constructor_args": {"genesis_nodes": ["node"]}},
    ]
    (tmp_path / "contracts_local.json").write_text(
        json.dumps({"extension": ".s.py", "contracts": entries})
    )
    (tmp_path / "clock.s.py").write_text(
        "height = Variable()\n\n@construct\ndef seed():\n"
        "    height.set(block_num)\n\n@export\ndef get():\n    return height.get()\n"
    )
    (tmp_path / "validators.s.py").write_text(
        "active_validators = Variable()\n\n@construct\ndef seed(genesis_nodes: list):\n"
        "    active_validators.set(genesis_nodes)\n\n"
        "@export\ndef get():\n    return active_validators.get()\n"
    )
    seed_chi_rate(tmp_path)

    genesis = build_genesis_block(
        founder_private_key="01" * 32, network="local", contracts_dir=tmp_path
    )

    state = {entry["key"]: entry["value"] for entry in genesis["genesis"]}
    assert state["clock.height"] == 0

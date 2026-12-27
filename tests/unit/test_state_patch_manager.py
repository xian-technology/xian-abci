import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from contracting.artifacts import build_contract_artifacts

from xian.utils.state_patches import (
    StatePatchManager,
    _validate_authority_changes,
)

PATCHED = "@export\ndef read():\n    return 11\n"


class FakeRawDriver:
    def __init__(self):
        self.state = {}
        self.commits = 0

    def items(self, prefix=""):
        return {
            key: value
            for key, value in self.state.items()
            if key.startswith(prefix)
        }

    def make_key(self, contract, variable, args=None):
        base = f"{contract}.{variable}"
        if args:
            return ":".join([base, *[str(arg) for arg in args]])
        return base

    def get(self, key):
        return self.state.get(key)

    def get_var(self, contract, variable, arguments=None):
        return self.state.get(self.make_key(contract, variable, arguments))

    def set_var(self, contract, variable, arguments=None, value=None):
        self.state[self.make_key(contract, variable, arguments)] = value

    def set(self, key, value):
        self.state[key] = value

    def commit(self):
        self.commits += 1


class StatePatchManagerTests(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp())
        self.driver = FakeRawDriver()
        self.manager = StatePatchManager(
            self.driver,
            chain_id="test-chain",
        )

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def write_bundle(self, name: str, payload: dict) -> Path:
        path = self.test_dir / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def schedule_bundle(self, *, patch_id: str, bundle_hash: str, height: int):
        contract = "governance"
        self.driver.set_var(
            contract,
            "scheduled_patches",
            [height, patch_id],
            True,
        )
        self.driver.set_var(
            contract, "patches", [patch_id, "status"], "approved"
        )
        self.driver.set_var(contract, "patches", [patch_id, "proposal_id"], 7)
        self.driver.set_var(
            contract, "patches", [patch_id, "bundle_hash"], bundle_hash
        )
        self.driver.set_var(
            contract, "patches", [patch_id, "activation_height"], height
        )
        self.driver.set_var(
            contract, "patches", [patch_id, "summary"], "Apply test patch"
        )
        self.driver.set_var(
            contract, "patches", [patch_id, "uri"], "ipfs://test"
        )
        self.driver.set_var(contract, "patches", [patch_id, "emergency"], False)

    def _load_changes(self, changes):
        self.write_bundle(
            "bundle.json",
            {
                "version": 1,
                "patch_id": "bundle",
                "activation_height": 7,
                "chain_id": "test-chain",
                "changes": [{"key": key, "value": value} for key, value in changes.items()],
            },
        )
        self.manager.load_patches(self.test_dir)

    def test_load_bundle_inventory_from_directory(self):
        self.write_bundle(
            "patch-a.json",
            {
                "version": 1,
                "patch_id": "patch-a",
                "activation_height": 12,
                "changes": [
                    {
                        "key": "test_contract.value",
                        "value": "patched",
                        "comment": "update test value",
                    }
                ],
            },
        )
        self.manager.load_patches(self.test_dir)

        self.assertTrue(self.manager.loaded)
        inventory = self.manager.get_local_bundle_inventory()
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["patch_id"], "patch-a")
        self.assertEqual(inventory[0]["activation_height"], 12)

    def test_apply_governed_patch_marks_execution_metadata(self):
        self.write_bundle(
            "patch-a.json",
            {
                "version": 1,
                "patch_id": "patch-a",
                "activation_height": 12,
                "chain_id": "test-chain",
                "changes": [
                    {
                        "key": "test_contract.value",
                        "value": {"nested": 4},
                        "comment": "update test value",
                    }
                ],
            },
        )
        self.manager.load_patches(self.test_dir)
        bundle_hash = self.manager.local_bundles["patch-a"].bundle_hash
        self.schedule_bundle(
            patch_id="patch-a", bundle_hash=bundle_hash, height=12
        )

        patch_hash, executions = self.manager.apply_patches_for_block(
            12,
            123456,
            block_hash="ABC123",
        )

        self.assertIsNotNone(patch_hash)
        self.assertEqual(len(executions), 1)
        self.assertEqual(
            self.driver.state["test_contract.value"],
            {"nested": 4},
        )
        self.assertEqual(
            self.driver.get_var("governance", "patches", ["patch-a", "status"]),
            "applied",
        )
        self.assertEqual(
            self.driver.get_var(
                "governance", "patches", ["patch-a", "applied_block_hash"]
            ),
            "ABC123",
        )
        self.assertEqual(self.driver.commits, 0)

    def test_equivalent_patch_files_commit_identical_state_roots(self):
        from contracting.storage.driver import Driver

        from xian.state_root import compute_driver_state_root

        def apply(name, nested):
            with Driver(vm_profile="xian_vm_v2", storage_home=self.test_dir / name) as driver:
                self.driver = driver
                manager = StatePatchManager(driver)
                bundle = self.write_bundle(
                    "patch-order.json",
                    {
                        "version": 1,
                        "patch_id": "patch-order",
                        "activation_height": 12,
                        "changes": [{"key": "con_test.data", "value": [nested, 3]}],
                    },
                )
                manager.load_patches(bundle)
                digest = manager.local_bundles["patch-order"].bundle_hash
                self.schedule_bundle(patch_id="patch-order", bundle_hash=digest, height=12)
                execution, _ = manager.apply_patches_for_block(12, 123456)
                driver.commit()
                self.assertEqual(driver.get("con_test.data"), [nested, 3])
                return digest, execution, compute_driver_state_root(driver)

        first = apply("validator-a", {"z": 1, "a": 2})
        second = apply("validator-b", {"a": 2, "z": 1})
        self.assertEqual(first[:2], second[:2])
        self.assertEqual(first[2], second[2])

    def test_malformed_source_key_cannot_generate_another_contract_ir_write(self):
        path = self.write_bundle(
            "patch-source.json",
            {
                "version": 1,
                "patch_id": "patch-source",
                "activation_height": 12,
                "changes": [{"key": "con_test.__source__.extra", "value": "a = 1"}],
            },
        )
        with self.assertRaisesRegex(ValueError, "__source__"):
            self.manager.load_patches(path)

    def source_bundle(self, **metadata):
        return self.write_bundle(
            "patch-source.json",
            {
                "version": 1,
                "patch_id": "abc",
                "activation_height": 1,
                "chain_id": "local",
                "governance_contract": "council",
                "uri": "local://patch",
                "changes": [
                    {
                        "key": "con_test.__source__",
                        "value": "@export\ndef check():\n    return 17\n",
                        **metadata,
                    }
                ],
            },
        )

    def test_inventory_requires_a_change_object_with_a_key(self):
        for change in (None, {}, {"key": ""}, {"key": 1}):
            with self.subTest(change=change):
                path = self.write_bundle(
                    "change.json",
                    {"version": 1, "patch_id": "abc", "activation_height": 1, "changes": [change]},
                )
                with self.assertRaisesRegex(ValueError, "patch change"):
                    self.manager.load_patches(path)

    def test_source_comment_rejects_non_text_values(self):
        # The two objects used to have identical approval hashes but produced
        # different execution hashes from the generated IR comment.
        for comment in ({"a": 1, "z": 2}, {"z": 2, "a": 1}, [{"a": 1}], None, 0, False):
            with self.subTest(comment=comment):
                with self.assertRaisesRegex(ValueError, "comment"):
                    self.manager.load_patches(self.source_bundle(comment=comment))
                self.assertFalse(self.manager.loaded)

    def test_source_comment_preserves_approval_hashes(self):
        empty = "2d0000d48265f7f0b4ba5ffa058951c2abb140bce0c4a6c3f4caf296ce84632b"
        for metadata, expected in (
            ({}, empty),
            ({"comment": ""}, empty),
            (
                {"comment": "new 😀"},
                "542d623ec0f032ba0c7ebec62d720e5db9e566cd790e8f5c181c21c807ad2767",
            ),
        ):
            with self.subTest(metadata=metadata):
                self.manager.load_patches(self.source_bundle(**metadata))
                bundle = self.manager.local_bundles["abc"]
                self.assertEqual(bundle.bundle_hash, expected)
                self.assertEqual(
                    bundle.applied_changes[1]["comment"],
                    f"Persisted VM IR for {metadata.get('comment', '')}",
                )

    def test_inventory_rejects_source_that_would_fail_at_activation(self):
        path = self.write_bundle(
            "patch-source.json",
            {
                "version": 1,
                "patch_id": "patch-source",
                "activation_height": 12,
                "changes": [{"key": "con_test.__source__", "value": "@export\ndef broken(:"}],
            },
        )
        with self.assertRaisesRegex(ValueError, "con_test.__source__"):
            self.manager.load_patches(path)
        self.assertFalse(self.manager.loaded)

    def test_bundle_requires_integers_for_version_and_height(self):
        payload = {
            "version": 1,
            "patch_id": "patch-type",
            "activation_height": 1,
            "changes": [{"key": "con_test.value", "value": 1}],
        }
        self.manager.load_patches(self.write_bundle("patch-type.json", payload))
        self.assertEqual(self.manager.local_bundles["patch-type"].activation_height, 1)
        for field in ("version", "activation_height"):
            for value in (True, 0):
                with self.subTest(field=field, value=value):
                    path = self.write_bundle("patch-type.json", payload | {field: value})
                    with self.assertRaisesRegex(ValueError, field):
                        self.manager.load_patches(path)

    def test_inventory_rejects_source_that_no_call_could_load(self):
        def load(code):
            source = f"{code}\n@export\ndef ping():\n    return 1\n"
            self.manager.load_patches(
                self.write_bundle(
                    "patch-load.json",
                    {
                        "version": 1,
                        "patch_id": "patch-load",
                        "activation_height": 12,
                        "changes": [{"key": "governance.__source__", "value": source}],
                    },
                )
            )

        load("rate = 1 // 1")
        # Only the chain knows these values, so the inventory cannot refuse them.
        load("state = Variable()\nrate = 1 // state.get()")
        load("assert ctx.submission_name is None")
        for code, reason in {
            "rate = 1 // 0": "division by zero",
            "def deep(n):\n    return deep(n + 1)\nrate = deep(0)": "execution depth limit",
            "big = [0] * 10000\nwhile True:\n    big = sorted(big)": "Out of chi",
        }.items():
            with self.subTest(code), self.assertRaisesRegex(
                ValueError, f"governance.__source__: contract cannot load: .*({reason})"
            ):
                load(code)

    def test_build_applied_patches_for_source_patch_includes_vm_ir(self):
        self.write_bundle(
            "patch-source.json",
            {
                "version": 1,
                "patch_id": "patch-source",
                "activation_height": 44,
                "changes": [
                    {"key": "con_patchable.flag", "value": True, "comment": {"reason": "metadata"}},
                    {"key": "con_patchable.value", "value": 11},
                    {
                        "key": "con_patchable.__source__",
                        "value": (
                            "value = Variable()\n\n"
                            "@export\n"
                            "def get_value():\n"
                            "    return value.get()\n"
                        ),
                        "comment": "deploy patchable contract",
                    }
                ],
            },
        )
        self.manager.load_patches(self.test_dir)
        bundle_hash = self.manager.local_bundles["patch-source"].bundle_hash
        self.schedule_bundle(
            patch_id="patch-source",
            bundle_hash=bundle_hash,
            height=44,
        )
        self.driver.set_var(
            "governance", "patches", ["patch-source", "status"], "applied"
        )

        patch_hash, executions = self.manager.build_applied_patches_for_block(
            44
        )

        self.assertIsNotNone(patch_hash)
        self.assertEqual(len(executions), 1)
        applied = {change["key"]: change["value"] for change in executions[0]["changes"]}
        self.assertIs(applied["con_patchable.flag"], True)
        self.assertEqual(applied["con_patchable.value"], 11)
        self.assertIn("con_patchable.__source__", applied)
        self.assertNotIn("con_patchable.__code__", applied)
        self.assertIn("con_patchable.__xian_ir_v1__", applied)

    def _source_bundle(self, patch_id="patch-source", **sources):
        return {
            "version": 1,
            "patch_id": patch_id,
            "activation_height": 44,
            "changes": [
                {"key": f"{name}.__source__", "value": source} for name, source in sources.items()
            ],
        }

    def _approve(self, bundle):
        self.write_bundle(f"{bundle['patch_id']}.json", bundle)
        self.manager.load_patches(self.test_dir)
        bundle_hash = self.manager.local_bundles[bundle["patch_id"]].bundle_hash
        self.schedule_bundle(patch_id=bundle["patch_id"], bundle_hash=bundle_hash, height=44)

    def _restarted(self, stricter):
        """A manager after a restart, with a release that refuses the source or not."""
        manager = StatePatchManager(self.driver, chain_id="test-chain")
        refusal = ValueError("refused by a newer compiler") if stricter else None
        compiler = mock.patch(
            "xian.utils.state_patches.build_contract_artifacts",
            side_effect=refusal,
            wraps=build_contract_artifacts,
        )
        return manager, compiler

    def test_an_applied_file_is_not_judged_again(self):
        self._approve(self._source_bundle(con_patchable=PATCHED))
        first = self.manager.apply_patches_for_block(44, 1, block_hash="AB")
        receipt = {"state": [{"key": k, "value": v} for k, v in self.driver.state.items()]}

        for stricter in (False, True):
            manager, compiler = self._restarted(stricter)
            with self.subTest(stricter=stricter), compiler as compile_source:
                manager.load_patches(self.test_dir)
                compile_source.assert_not_called()
                # An index rebuilt with the newer release holds what was applied then.
                self.assertEqual(manager.build_applied_patches_for_block(44, receipt), first)
                compile_source.assert_not_called()
                if not stricter:
                    self.assertEqual(manager.build_applied_patches_for_block(44), first)
                    continue
                for useless in (None, {"state": []}, {"state": [
                    {"key": "con_patchable.__source__", "value": "x"},
                    {"key": "con_patchable.__xian_ir_v1__", "value": "{}"},
                ]}):
                    with self.assertRaisesRegex(ValueError, "cannot reproduce applied state patch"):
                        manager.build_applied_patches_for_block(44, useless)

    def test_a_file_the_chain_has_not_applied_is_judged(self):
        bundle = self._source_bundle(con_patchable=PATCHED)
        self._approve(bundle)
        status = "governance.patches:patch-source:status"
        for recorded in ("approved", "rejected", "expired", None):
            self.driver.set(status, recorded)
            manager, compiler = self._restarted(stricter=True)
            with self.subTest(recorded), compiler:
                with self.assertRaisesRegex(ValueError, "refused by a newer compiler"):
                    manager.load_patches(self.test_dir)
        # A file that differs from the applied one is not the applied one.
        self.driver.set(status, "applied")
        self.write_bundle("patch-source.json", {**bundle, "summary": "changed"})
        manager, compiler = self._restarted(stricter=True)
        with compiler, self.assertRaisesRegex(ValueError, "refused by a newer compiler"):
            manager.load_patches(self.test_dir)

    def test_an_applied_file_is_needed_only_to_rebuild_its_block(self):
        self._approve(self._source_bundle(con_patchable=PATCHED))
        self.manager.apply_patches_for_block(44, 1)
        (self.test_dir / "patch-source.json").unlink()
        manager, _ = self._restarted(stricter=False)
        manager.load_patches(self.test_dir)
        self.assertEqual(manager.apply_patches_for_block(45, 1), (None, []))
        with self.assertRaisesRegex(FileNotFoundError, "patch-source"):
            manager.build_applied_patches_for_block(44)

    def test_a_bundle_cannot_contain_an_import_cycle(self):
        cycle = {"con_a": "import con_b\n" + PATCHED, "con_b": "import con_a\n" + PATCHED}
        path = self.write_bundle("cycle.json", self._source_bundle(**cycle))
        with self.assertRaisesRegex(ValueError, "cycle: con_a -> con_b -> con_a"):
            self.manager.load_patches(path)
        # Only the chain knows what a contract outside the bundle imports.
        path = self.write_bundle("cycle.json", self._source_bundle(con_a=cycle["con_a"]))
        self.manager.load_patches(path)

    def test_a_patch_that_would_close_an_import_cycle_is_rejected_at_activation(self):
        self._approve(self._source_bundle(con_b=PATCHED))
        self.manager.apply_patches_for_block(44, 1)
        self._approve(self._source_bundle("patch-a", con_a="import con_b\n" + PATCHED))
        self._approve(self._source_bundle("patch-b", con_b="import con_a\n" + PATCHED))
        self._approve(self._source_bundle("patch-c", con_c="import con_b\n" + PATCHED))
        before = self.driver.get("con_b.__source__")

        _, executions = self.manager.apply_patches_for_block(44, 1)

        self.assertEqual([entry["patch_id"] for entry in executions], ["patch-a", "patch-c"])
        self.assertEqual(self.driver.get("con_b.__source__"), before)
        for patch_id, status in (("a", "applied"), ("b", "rejected"), ("c", "applied")):
            self.assertEqual(self.driver.get(f"governance.patches:patch-{patch_id}:status"), status)
        self.assertIsNone(self.driver.get("governance.patches:patch-b:execution_hash"))
        # The rebuilt index does not contain the rejected patch either.
        _, rebuilt = self.manager.build_applied_patches_for_block(44)
        self.assertEqual(
            [entry["patch_id"] for entry in rebuilt], ["patch-a", "patch-c", "patch-source"]
        )

    def test_a_block_whose_only_patch_is_rejected_reports_no_patch(self):
        self._approve(self._source_bundle(con_a="import con_b\n" + PATCHED))
        # Deployed after the vote, when con_a did not import it yet.
        ir = build_contract_artifacts(
            module_name="con_b", source="import con_a\n" + PATCHED, vm_profile="xian_vm_v2"
        )["vm_ir_json"]
        self.driver.set("con_b.__xian_ir_v1__", ir)
        self.assertEqual(self.manager.apply_patches_for_block(44, 1), (None, []))
        self.assertIsNone(self.driver.get("con_a.__source__"))

    def test_missing_local_bundle_for_governed_patch_is_an_error(self):
        self.manager.load_patches(self.test_dir)
        self.schedule_bundle(
            patch_id="missing-patch",
            bundle_hash="abc123",
            height=7,
        )

        with self.assertRaises(FileNotFoundError):
            self.manager.apply_patches_for_block(7, 100)

    def test_invalid_bundle_inventory_raises_instead_of_silently_disabling(
        self,
    ):
        self.write_bundle(
            "invalid.json",
            {
                "version": 1,
                "patch_id": "invalid-patch",
                "activation_height": 12,
                "changes": [
                    {
                        "key": "con_invalid.__code__",
                        "value": "bad",
                    }
                ],
            },
        )

        with self.assertRaises(ValueError):
            self.manager.load_patches(self.test_dir)

        self.assertFalse(self.manager.loaded)
        with self.assertRaises(RuntimeError):
            self.manager.get_local_bundle_inventory()

    def test_bundle_cannot_patch_vm_ir_directly(self):
        self.write_bundle(
            "invalid-ir.json",
            {
                "version": 1,
                "patch_id": "invalid-ir-patch",
                "activation_height": 12,
                "changes": [
                    {
                        "key": "con_invalid.__xian_ir_v1__",
                        "value": "{}",
                    }
                ],
            },
        )

        with self.assertRaises(ValueError):
            self.manager.load_patches(self.test_dir)

    def test_bundle_cannot_patch_a_key_lmdb_cannot_store(self):
        # A 512-byte key would be applied and hashed, then refused by LMDB at
        # Commit. A source patch also writes the contract's 4-byte-longer IR key.
        for key in ("con_long.data:" + "x" * 498, "c" * 500 + ".__source__"):
            with self.subTest(key=key[-20:]):
                bundle = self.write_bundle(
                    "long-key.json",
                    {
                        "version": 1,
                        "patch_id": "long-key-patch",
                        "activation_height": 12,
                        "changes": [{"key": key, "value": "@export\ndef f():\n    return 1\n"}],
                    },
                )

                with self.assertRaisesRegex(ValueError, "Max is 511"):
                    self.manager.load_patches(self.test_dir)
                bundle.unlink()

    def fee_policy_bundle(self, value) -> Path:
        return self.write_bundle(
            "fee-policy.json",
            {
                "version": 1,
                "patch_id": "fee-policy-patch",
                "activation_height": 12,
                "changes": [{"key": "__fee_policy", "value": value}],
            },
        )

    def test_bundle_fee_policy_must_be_one_startup_accepts(self):
        # Startup refuses these, so a node that committed one could never start
        # again: the patch would halt the chain for good.
        valid = {"tx_fee_mode": "paid_metered", "max_tx_chi": 200_000, "max_block_chi": 500_000}
        cases = {
            "zero tx cap": {**valid, "max_tx_chi": 0},
            "boolean tx cap": {**valid, "max_tx_chi": True},
            "decimal tx cap": {**valid, "max_tx_chi": {"__fixed__": "200000"}},
            "block cap below tx cap": {**valid, "max_block_chi": 100_000},
            "block cap above limit": {**valid, "max_block_chi": 10_000_001},
            "tx cap above VM ceiling": {**valid, "max_tx_chi": 1_000_001, "max_block_chi": 2_000_000},
            "unsupported mode": {**valid, "tx_fee_mode": "system_unmetered"},
            "non-canonical mode": {**valid, "tx_fee_mode": "PAID_METERED"},
            "missing field": {"tx_fee_mode": "paid_metered", "max_tx_chi": 200_000},
            "unknown field": {**valid, "chi_rate": 20},
            "not a mapping": [valid],
            "null": None,
        }
        for name, value in cases.items():
            with self.subTest(name):
                bundle = self.fee_policy_bundle(value)
                with self.assertRaisesRegex(ValueError, "fee-policy.json"):
                    self.manager.load_patches(self.test_dir)
                self.assertFalse(self.manager.loaded)
                bundle.unlink()

    def test_minimums_must_be_complete_positive_integers_at_bundle_load(self):
        for value in (None, {}, {"bytes_per_chi": 16}, {"bytes_per_chi": 0, "min_tx_chi": 250}):
            with self.subTest(value=value):
                bundle = self.runtime_feature_bundle("__chi_minimums", value)
                with self.assertRaisesRegex(ValueError, "runtime-feature.json"):
                    self.manager.load_patches(self.test_dir)
                bundle.unlink()

    def test_bundle_may_change_the_fee_policy_to_a_valid_one(self):
        value = {"tx_fee_mode": "free_metered", "max_tx_chi": 100_000, "max_block_chi": 300_000}
        self.driver.set("__chi_minimums", {"min_tx_chi": 250, "bytes_per_chi": 16})
        self.fee_policy_bundle(value)
        self.manager.load_patches(self.test_dir)
        bundle = self.manager.local_bundles["fee-policy-patch"]
        self.schedule_bundle(patch_id=bundle.patch_id, bundle_hash=bundle.bundle_hash, height=12)

        self.manager.apply_patches_for_block(12, 123456)

        self.assertEqual(self.driver.state["__fee_policy"], value)

    def runtime_feature_bundle(self, key, value) -> Path:
        return self.write_bundle(
            "runtime-feature.json",
            {
                "version": 1,
                "patch_id": "runtime-feature-patch",
                "activation_height": 12,
                "changes": [{"key": key, "value": value}],
            },
        )

    def chi_rate_bundle(self, value) -> Path:
        return self.write_bundle(
            "chi-rate.json",
            {
                "version": 1,
                "patch_id": "chi-rate-patch",
                "activation_height": 12,
                "changes": [{"key": "chi_cost.S:value", "value": value}],
            },
        )

    def test_bundle_chi_rate_must_be_one_the_node_prices_fees_with(self):
        # Every node prices fees with it from the activation block on and
        # halts on a rate it cannot use (chain_chi_rate).
        cases = {
            "zero": 0,
            "negative": -20,
            "boolean": True,
            "text": "20",
            "decimal": {"__fixed__": "20"},
            "beyond the decimal range": {"__big_int__": str(10**61)},
            "null (deleted)": None,
        }
        for name, value in cases.items():
            with self.subTest(name):
                bundle = self.chi_rate_bundle(value)
                with self.assertRaisesRegex(ValueError, "chi-rate.json.*chi rate"):
                    self.manager.load_patches(self.test_dir)
                self.assertFalse(self.manager.loaded)
                bundle.unlink()

    def test_bundle_time_checkpoint_records_must_be_ones_every_block_can_read(self):
        version, ready, head = (
            f"time_checkpoints.{name}" for name in ("protocol_version", "keeper_ready", "queue_head")
        )
        height, successor = "time_checkpoints.job_heights:4", "time_checkpoints.job_next:4"
        too_large = {"__big_int__": str(2**63)}
        refused = [
            *({version: value} for value in (True, 0, 2, "1")),
            *({ready: value} for value in (0, 1, "true")),
            *({head: value} for value in (-1, True, "0", too_large)),
            *({height: value} for value in (0, True, "4", too_large)),
            *({successor: value} for value in (-1, True, "0", too_large)),
            # The three markers exist together or not at all.
            {ready: None},
            {version: None, head: None},
            {version: None, ready: None, head: 0},
        ]
        accepted = [
            {version: 1, ready: False, head: {"__big_int__": str(2**63 - 1)}},
            {version: None, ready: None, head: None},
            {height: 1, successor: 0},
            {height: None, successor: None},
            {"time_checkpoints.anchors:4": "x", "my_time_checkpoints.queue_head": -1},
        ]
        for changes in refused:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "checkpoint"):
                self._load_changes(changes)
        for changes in accepted:
            with self.subTest(changes=changes):
                self._load_changes(changes)

    def test_activation_refuses_a_queue_head_without_a_job(self):
        self.driver.state |= {
            "time_checkpoints.protocol_version": 1,
            "time_checkpoints.keeper_ready": True,
            "time_checkpoints.queue_head": 0,
            "time_checkpoints.job_heights:3": 9,
        }

        def activate(changes):
            _validate_authority_changes(self.driver.get_var, changes, self.driver.get)

        head, job = "time_checkpoints.queue_head", "time_checkpoints.job_heights:"
        activate({head: 3})
        activate({head: 4, job + "4": 9})
        activate({job + "3": None})
        for changes in ({head: 4}, {head: 3, job + "3": None}):
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, "requested"):
                activate(changes)

    def test_bundle_staking_clock_records_must_be_ones_every_block_can_read(self):
        head = "validator_penalties.time_anchor_head"
        job = "validator_penalties.time_anchor_jobs:4"
        too_large = {"__big_int__": str(2**63)}
        refused = [
            *({head: value} for value in (0, True, "1", too_large)),
            *({job: value} for value in (7, "x", {}, {"kind": "exit"})),
            *({job: {"height": value}} for value in (-1, True, "4", too_large)),
        ]
        accepted = [
            {head: {"__big_int__": str(2**63 - 1)}},
            {head: 4, job: {"kind": "exit", "reference": "alice", "height": 0}},
            {head: None, job: None},
            {"validator_penalties.time_anchor_counter": 0, "my_" + head: "x"},
        ]
        for changes in refused:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "time-anchor"):
                self._load_changes(changes)
        for changes in accepted:
            with self.subTest(changes=changes):
                self._load_changes(changes)

    def test_activation_refuses_a_staking_clock_head_without_a_job(self):
        head = "validator_penalties.time_anchor_head"
        job = "validator_penalties.time_anchor_jobs:"
        self.driver.state |= {head: 3, job + "3": {"height": 9}, job + "5": {"height": 9}}

        def activate(changes):
            _validate_authority_changes(self.driver.get_var, changes, self.driver.get)

        activate({head: 5})
        activate({head: 4, job + "4": {"height": 9}})
        activate({job + "5": None})
        activate({head: None, job + "3": None})
        for changes in ({head: 4}, {job + "3": None}):
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, "time-anchor"):
                activate(changes)

    def test_bundle_may_change_the_chi_rate_to_a_valid_one(self):
        self.chi_rate_bundle(2000)
        self.manager.load_patches(self.test_dir)
        bundle = self.manager.local_bundles["chi-rate-patch"]
        self.schedule_bundle(patch_id=bundle.patch_id, bundle_hash=bundle.bundle_hash, height=12)

        self.manager.apply_patches_for_block(12, 123456)

        self.assertEqual(self.driver.state["chi_cost.S:value"], 2000)

    def test_bundle_runtime_feature_must_be_one_genesis_writes(self):
        # Genesis writes a supported feature as a JSON boolean; anything else
        # would be read differently (or refused) by running and restarted nodes.
        cases = {
            "unknown feature": ("__runtime_features.unknown", True),
            "empty feature": ("__runtime_features.", True),
            "nested key": ("__runtime_features.zk.extra", True),
            "string value": ("__runtime_features.zk", "true"),
            "integer value": ("__runtime_features.zk", 1),
            "mapping value": ("__runtime_features.zk", {"enabled": True}),
            "null": ("__runtime_features.zk", None),
        }
        for name, (key, value) in cases.items():
            with self.subTest(name):
                bundle = self.runtime_feature_bundle(key, value)
                with self.assertRaisesRegex(ValueError, "runtime-feature.json"):
                    self.manager.load_patches(self.test_dir)
                self.assertFalse(self.manager.loaded)
                bundle.unlink()

    def test_only_disabled_historical_zk_is_a_valid_patch(self):
        bundle = self.runtime_feature_bundle("__runtime_features.zk", True)
        with self.assertRaisesRegex(ValueError, "historical release"):
            self.manager.load_patches(self.test_dir)
        bundle.unlink()
        self.runtime_feature_bundle("__runtime_features.zk", False)
        self.manager.load_patches(self.test_dir)
        patch = self.manager.local_bundles["runtime-feature-patch"]
        self.schedule_bundle(patch_id=patch.patch_id, bundle_hash=patch.bundle_hash, height=12)
        self.manager.apply_patches_for_block(12, 123456)
        self.assertIs(self.driver.state["__runtime_features.zk"], False)

    def test_bundle_hash_mismatch_is_a_hard_error(self):
        self.write_bundle(
            "patch-a.json",
            {
                "version": 1,
                "patch_id": "patch-a",
                "activation_height": 12,
                "chain_id": "test-chain",
                "changes": [
                    {
                        "key": "test_contract.value",
                        "value": "patched",
                    }
                ],
            },
        )
        self.manager.load_patches(self.test_dir)
        self.schedule_bundle(
            patch_id="patch-a",
            bundle_hash="wrong-hash",
            height=12,
        )

        with self.assertRaises(ValueError):
            self.manager.apply_patches_for_block(12, 123456)


if __name__ == "__main__":
    unittest.main()

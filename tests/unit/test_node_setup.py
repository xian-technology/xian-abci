import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from xian_runtime_types.encoding import loads_wire_json

from xian.node_setup import (
    GenesisIntegrityError,
    genesis_sha256,
    resolve_app_logging_settings,
    verify_genesis_sha256,
    write_json,
    write_toml,
)


class NodeSetupTests(unittest.TestCase):
    def test_resolve_app_logging_settings_normalizes_and_validates(self):
        resolved = resolve_app_logging_settings(
            level="warning",
            json_logging=True,
            rotation_hours=2,
            retention_days=9,
        )

        self.assertEqual(resolved["level"], "WARNING")
        self.assertTrue(resolved["json"])
        self.assertEqual(resolved["rotation_hours"], 2)
        self.assertEqual(resolved["retention_days"], 9)

        with self.assertRaisesRegex(ValueError, "app_log_level"):
            resolve_app_logging_settings(level="verbose")

        with self.assertRaisesRegex(ValueError, "rotation_hours"):
            resolve_app_logging_settings(rotation_hours=0)

        with self.assertRaisesRegex(ValueError, "retention_days"):
            resolve_app_logging_settings(retention_days=0)

    def test_write_helpers_refuse_to_replace_without_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "existing"
            path.write_text("keep", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                write_json(path, {"a": 1})
            with self.assertRaises(FileExistsError):
                write_toml(path, {"a": 1})
            self.assertEqual(path.read_text(encoding="utf-8"), "keep")

    def test_installed_genesis_pin_preserves_loaded_tagged_values(self):
        genesis = {
            "chain_id": "xian-local-1",
            "validators": [],
            "initial_height": "1",
            "abci_genesis": {
                "genesis": [
                    {"key": "currency.balances:alice", "value": {"__fixed__": "1.23"}},
                    {"key": "con_bytes.data", "value": {"__bytes__": "00ff"}},
                    {"key": "con_values.nested", "value": [{"__big_int__": str(2**80)}]},
                ]
            },
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            source = Path(tmp_dir) / "source.json"
            source.write_text(json.dumps(genesis), encoding="utf-8")
            target = Path(tmp_dir) / "config/genesis.json"
            loaded = loads_wire_json(source.read_bytes())
            write_json(target, loaded)
            self.assertEqual(json.loads(target.read_text()), genesis)
            observed = hashlib.sha256(target.read_bytes()).hexdigest()
            verify_genesis_sha256(observed, genesis_sha256(loaded))
            with self.assertRaises(GenesisIntegrityError):
                verify_genesis_sha256(observed, genesis_sha256({**loaded, "chain_id": "other"}))

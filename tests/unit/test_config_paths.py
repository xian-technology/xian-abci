import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xian.config_paths import (
    resolve_configs_dir,
    resolve_contracts_dir,
)


class ConfigPathsTests(unittest.TestCase):
    def test_resolve_configs_dir_prefers_explicit_path(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            configs_dir = Path(tmp_dir) / "xian-configs"
            configs_dir.mkdir()

            self.assertEqual(resolve_configs_dir(configs_dir), configs_dir.resolve())

    def test_resolve_contracts_dir_uses_environment_override(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            configs_dir = Path(tmp_dir) / "xian-configs"
            contracts_dir = configs_dir / "contracts"
            contracts_dir.mkdir(parents=True)

            with patch.dict("os.environ", {"XIAN_CONFIGS_DIR": str(configs_dir)}):
                self.assertEqual(resolve_configs_dir(), configs_dir.resolve())
                self.assertEqual(
                    resolve_contracts_dir(), contracts_dir.resolve()
                )


if __name__ == "__main__":
    unittest.main()

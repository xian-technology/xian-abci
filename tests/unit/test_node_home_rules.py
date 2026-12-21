"""Application exports are bound to the committed root."""

import unittest

from xian.execution_policy import EXECUTION_POLICY_KEY
from xian.state_export import build_exported_state
from schedule_support import genesis_schedule


class BuildExportedStateRules(unittest.TestCase):
    def _export(self, latest_block_hash: bytes):
        return build_exported_state(
            founder_private_key=None,
            contract_state={"con_a.value": 1},
            run_state={EXECUTION_POLICY_KEY: genesis_schedule()},
            latest_block_hash=latest_block_hash,
            latest_block_height=3,
            latest_block_nanos=5,
        )

    def test_export_matching_the_latest_app_hash_is_accepted(self):
        expected = self._export(b"")
        exported = self._export(bytes.fromhex(expected["hash"]))

        self.assertEqual(exported["hash"], expected["hash"])
        self.assertEqual((exported["number"], exported["nanos"]), (3, 5))
        self.assertEqual(exported["origin"], {"signature": "", "sender": ""})

    def test_export_that_disagrees_with_the_latest_app_hash_is_refused(self):
        with self.assertRaisesRegex(ValueError, "does not match latest block app hash"):
            self._export(b"\x01" * 32)


if __name__ == "__main__":
    unittest.main()

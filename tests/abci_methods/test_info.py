import asyncio
import logging
import unittest
from unittest.mock import patch

import pytest

from abci import __version__
from abci.malachite.v1.types_pb2 import (
    RequestInfo,
)
from xian.utils.block import (
    get_latest_block_height,
    set_latest_block,
    stage_latest_block,
)
from xian.xian_abci import Xian

# Disable any kind of logging
logging.disable(logging.CRITICAL)


@pytest.mark.usefixtures("node_fixture")
class TestInfo(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = await Xian.create(constants=self.constants)
        self.addCleanup(self.app.client.close)
        self.addAsyncCleanup(self.app.close)
        self.app.current_block_meta = {"height": 0, "nanos": 0}

        self.app.merkle_root_hash = b""

    async def test_metrics_height_tracks_only_durable_commits(self):
        registry = self.app.metrics_service.registry

        async def scrape_height():
            return await asyncio.to_thread(registry.get_sample_value, "xian_current_block_height")

        self.app.current_block_meta = {"height": 1, "nanos": 100}
        before = await scrape_height()
        await self.app.commit()
        after = await scrape_height()
        self.assertEqual((before, after), (0, 1))

    async def test_info(self):

        await self.app.commit()
        request = RequestInfo(version="malachite-test-version")
        response = await self.app.info(request)
        self.assertEqual(response.app_version, 1)
        self.assertEqual(response.data, "")  # We don't use that
        self.assertEqual(response.version, __version__)
        self.assertEqual(response.last_block_height, 0)
        self.assertEqual(response.last_block_app_hash, b"")

    async def test_info_reconciles_crash_after_state_commit(self):
        storage_home = self.app.client.raw_driver.storage_home
        set_latest_block(
            block_hash=bytes.fromhex("55" * 32),
            height=9,
            nanos=900,
            storage_home=storage_home,
        )
        stage_latest_block(
            self.app.client.raw_driver,
            block_hash=bytes.fromhex("66" * 32),
            height=10,
            nanos=1000,
        )
        self.app.client.raw_driver.commit()

        self.assertEqual(get_latest_block_height(storage_home), 9)
        response = await self.app.info(RequestInfo())

        self.assertEqual(response.last_block_height, 10)
        self.assertEqual(
            response.last_block_app_hash,
            bytes.fromhex("66" * 32),
        )
        self.assertEqual(get_latest_block_height(storage_home), 10)

    async def test_info_uses_authoritative_marker_when_mirror_repair_fails(self):
        storage_home = self.app.client.raw_driver.storage_home
        set_latest_block(
            block_hash=bytes.fromhex("77" * 32),
            height=11,
            nanos=1100,
            storage_home=storage_home,
        )
        stage_latest_block(
            self.app.client.raw_driver,
            block_hash=bytes.fromhex("88" * 32),
            height=12,
            nanos=1200,
        )
        self.app.client.raw_driver.commit()

        with (
            patch(
                "xian.utils.block._write_latest_block_json",
                side_effect=OSError("injected mirror repair failure"),
            ),
            patch("xian.utils.block.logger") as mirror_logger,
        ):
            response = await self.app.info(RequestInfo())

        self.assertEqual(response.last_block_height, 12)
        self.assertEqual(
            response.last_block_app_hash,
            bytes.fromhex("88" * 32),
        )
        self.assertEqual(get_latest_block_height(storage_home), 11)
        mirror_logger.bind.return_value.warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()

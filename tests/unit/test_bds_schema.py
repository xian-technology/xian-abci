import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from schedule_support import schedule_genesis

from xian.services.bds import sql
from xian.services.bds.bds import BDS
from xian.services.bds.config import BdsConfig


class BdsSchemaTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_says_that_the_index_has_another_format(self):
        genesis = {"chain_id": "local", **schedule_genesis()}
        for version, text in (
            ("6", "schema version '6' does not match runtime schema"),
            (None, "schema metadata is missing"),
        ):
            with self.subTest(version=version):
                bds = BDS(BdsConfig(rpc_url="http://localhost:26657"))
                bds.db.init_pool = AsyncMock()
                bds.db.fetchval = AsyncMock(
                    side_effect=lambda query, version=version: (
                        version if query == sql.select_schema_version() else True
                    )
                )
                bds.db.fetchrow = AsyncMock(return_value=None)
                failed = asyncio.Event()
                bds.db.close_pool = AsyncMock(side_effect=failed.set)
                bds.start(genesis, MagicMock(), asyncio.Event(), MagicMock())
                try:
                    await asyncio.wait_for(failed.wait(), 1)
                    status = await bds.get_status(current_block_height=12)
                finally:
                    await bds.close()

                alerts = {alert["code"]: alert["message"] for alert in status["alerts"]}
                self.assertIn(text, alerts["indexing_failed"])
                self.assertIn("reset BDS storage", alerts["indexing_failed"])

    async def test_prepare_schema_rejects_existing_tables_without_metadata(self):
        bds = BDS(BdsConfig())
        bds.db.execute = AsyncMock()
        bds.db.fetchval = AsyncMock(side_effect=[None, True])

        with self.assertRaisesRegex(RuntimeError, "metadata is missing"):
            await bds._prepare_schema()

        bds.db.execute.assert_not_awaited()

    async def test_prepare_schema_rejects_version_mismatch(self):
        bds = BDS(BdsConfig())
        bds.db.execute = AsyncMock()
        bds.db.fetchval = AsyncMock(return_value="6")

        with self.assertRaisesRegex(RuntimeError, "does not match runtime schema"):
            await bds._prepare_schema()

        bds.db.execute.assert_not_awaited()

    async def test_prepare_schema_rejects_unsupported_version_mismatch(self):
        bds = BDS(BdsConfig())
        bds.db.execute = AsyncMock()
        bds.db.fetchval = AsyncMock(return_value="4")

        with self.assertRaisesRegex(RuntimeError, "does not match runtime schema"):
            await bds._prepare_schema()

        bds.db.execute.assert_not_awaited()

import asyncio
import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

from xian.services.bds import sql
from xian.services.bds.bds import BDS
from xian.services.bds.config import BdsConfig
from xian.services.bds.payloads import BdsBlockPayload
from xian.services.bds.reindex import BdsReindexer


def _payload(height: int, block_hash: str) -> BdsBlockPayload:
    return BdsBlockPayload(
        block_meta={"height": height, "hash": block_hash, "nanos": height},
        block_time=datetime(2026, 1, height, tzinfo=UTC),
        app_hash=f"APP-{height}",
        protocol=1,
    )


def _legacy_spool(bds, payload):
    name = f"{payload.block_meta['height']:020d}-{payload.block_meta['hash']}.json"
    (bds.spool_dir / name).write_text(json.dumps(payload.to_spool_dict()))


def _indexed_span(height):
    return {
        "indexed_block_count": height + 1,
        "indexed_height": height,
        "indexed_first_height": 0,
        "indexed_first_native_height": 1,
    }


class _RecordingBDS(BDS):
    def __init__(self, spool_dir: str, *, indexed_height: int | None = 0):
        super().__init__(BdsConfig(spool_dir=spool_dir))
        self.persisted_heights = []
        self._indexed_height = indexed_height

    async def persist_block(self, payload: BdsBlockPayload) -> bool:
        self.persisted_heights.append(payload.block_meta["height"])
        return True


class BdsWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_follower_disables_idle_polling_without_publication_lag(self):
        bds = BDS(
            BdsConfig(
                rpc_url="http://localhost:26657", catchup_enabled=False, catchup_poll_seconds=0.01
            )
        )
        bds.initialize_storage = AsyncMock()
        bds.db.fetchrow = AsyncMock(return_value=_indexed_span(4))
        bds._verify_native_tip = AsyncMock()
        committed = asyncio.Event()
        sampled = asyncio.Queue()
        height = 4

        def committed_block_meta():
            sampled.put_nowait(height)
            return {"height": height}

        bds.start({"chain_id": "local"}, MagicMock(), committed, committed_block_meta)
        try:
            bds._block_source.latest_height = AsyncMock(return_value=5)
            bds._reindexer.index_block = AsyncMock()
            self.assertEqual(await asyncio.wait_for(sampled.get(), 1), 4)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(sampled.get(), 0.05)

            height = 5
            committed.set()
            self.assertEqual(await asyncio.wait_for(sampled.get(), 1), 5)
            bds._reindexer.index_block.assert_awaited_once_with(5)
            bds._verify_native_tip.assert_awaited_once_with(4)
        finally:
            await bds.close()

    async def test_native_follower_waits_for_published_block_after_the_application_commits(self):
        bds = BDS(
            BdsConfig(
                rpc_url="http://localhost:26657", catchup_enabled=False, catchup_poll_seconds=10.0
            )
        )
        bds.initialize_storage = AsyncMock()
        bds.db.fetchrow = AsyncMock(return_value=_indexed_span(4))
        bds._verify_native_tip = AsyncMock()
        queried, indexed = asyncio.Event(), asyncio.Event()
        published = 4

        async def latest_height():
            queried.set()
            return published

        async def index_block(height):
            self.assertEqual(height, 5)
            indexed.set()

        bds.start(
            {"chain_id": "local"}, MagicMock(), asyncio.Event(), lambda: {"height": 5}
        )
        try:
            bds._block_source.latest_height = latest_height
            bds._reindexer.index_block = index_block
            await asyncio.wait_for(queried.wait(), 1)
            self.assertFalse(indexed.is_set())
            self.assertEqual(bds._indexed_height, 4)
            published = 5
            await asyncio.wait_for(indexed.wait(), 0.5)
            self.assertEqual(bds._indexed_height, 5)
        finally:
            await bds.close()

    async def test_graphql_probe_requires_a_live_reader_in_the_verified_database(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir, indexed_height=9)
            bds.follow_chain_start({"chain_id": "local"})
            bds._retention_tip = ("B" * 64, "A" * 64)
            bds._history_checked = True
            bds._catchup_task = asyncio.current_task()
            bds.db.fetchrow = AsyncMock(
                return_value={
                    "indexed_height": 9,
                    "indexed_block_hash": "B" * 64,
                    "indexed_app_hash": "A" * 64,
                }
            )
            bds.db.fetchval = AsyncMock(return_value=True)
            probe = "d" * 32

            async def check(height=9):
                return await bds.graphql_readiness(probe=probe, current_block_height=height)

            data = await check()
            self.assertTrue(data["ready"])
            self.assertEqual(data["height"], 9)
            self.assertEqual(data["probe"], probe)
            self.assertEqual(data["block_hash"], "B" * 64)
            self.assertEqual(data["chain_id"], "local")
            self.assertEqual(data["schema_version"], sql.SCHEMA_VERSION)
            bds.db.fetchrow.assert_awaited_once_with(sql.select_indexed_tip())
            self.assertIn("xian-graphql-" + probe, bds.db.fetchval.await_args.args[1])
            for height in (8, 10, None):
                self.assertEqual(await check(height), {"ready": False})
            bds._chain_id = ""
            self.assertEqual(await check(), {"ready": False})
            bds._chain_id = "local"
            bds._retention_tip = None
            self.assertEqual(await check(), {"ready": False})
            bds._retention_tip = ("B" * 64, "A" * 64)
            _legacy_spool(bds, _payload(8, "B"))
            bds.config = BdsConfig(spool_warn_entries=1)
            self.assertEqual(await check(), {"ready": False})
            bds.clear_spool()
            bds.db.fetchval.return_value = False
            self.assertEqual(await check(), {"ready": False})
            bds.db.fetchval.return_value = True

            async def fail_during_probe(*_args):
                bds._indexing_error = "catch-up failure"
                return True

            bds.db.fetchval.side_effect = fail_during_probe
            self.assertEqual(await check(), {"ready": False})
            bds.db.fetchval.side_effect = None
            self.assertEqual(await check(), {"ready": False})
            bds._indexing_error = None
            bds._indexed_height = 10
            self.assertEqual(await check(), {"ready": False})
            bds._indexed_height = 9
            bds._history_checked = False
            self.assertEqual(await check(), {"ready": False})
            bds._history_checked = True
            bds._catchup_task = None
            self.assertEqual(await check(), {"ready": False})

    async def test_monitoring_reads_only_the_tip_and_reports_pruned_history(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir, indexed_height=9)
            bds._history_checked = True
            bds._block_source = MagicMock()
            bds._block_source.earliest_height = AsyncMock(return_value=11)
            tip = {
                "indexed_height": 9,
                "indexed_block_hash": "BLOCK-9",
                "indexed_block_time": 9,
                "indexed_block_time_iso": datetime(2026, 1, 1, tzinfo=UTC),
                "indexed_app_hash": "APP-9",
            }
            bds.db.fetchrow = AsyncMock(return_value=tip)

            status = await bds.get_monitoring_status(
                current_block_height=12, current_block_nanos=2_000_000_009
            )

            bds.db.fetchrow.assert_awaited_once_with(sql.select_indexed_tip())
            self.assertEqual(status["height_lag"], 3)
            self.assertEqual(status["indexed_time_lag_seconds"], 2)
            self.assertEqual(status["next_required_height"], 10)
            self.assertEqual(status["earliest_retained_height"], 11)
            self.assertEqual(status["retained_history_margin_blocks"], -1)
            self.assertIsNone(status["indexed"]["indexed_tx_count"])
            self.assertIn("index_history_pruned", [alert["code"] for alert in status["alerts"]])

            bds._block_source.earliest_height.return_value = 10
            status = await bds.get_monitoring_status(current_block_height=12)
            self.assertEqual(status["retained_history_margin_blocks"], 0)
            self.assertNotIn("index_history_pruned", [alert["code"] for alert in status["alerts"]])

    async def test_unindexed_native_history_omits_time_lag(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir)
            bds._history_checked = True
            bds.db.fetchrow = AsyncMock(return_value={"indexed_height": 0, "indexed_block_time": 0})

            idle = await bds.get_monitoring_status(
                current_block_height=0, current_block_nanos=2_000_000_000
            )
            behind = await bds.get_monitoring_status(
                current_block_height=1, current_block_nanos=3_000_000_000
            )

            self.assertEqual(idle["indexed_time_lag_seconds"], 0)
            self.assertEqual(behind["height_lag"], 1)
            self.assertNotIn("indexed_time_lag_seconds", behind)

    async def test_monitoring_withholds_tip_when_history_has_a_gap(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir)
            bds.db.fetchrow = AsyncMock(
                return_value={**_indexed_span(12), "indexed_block_count": 11}
            )
            await bds.get_status(current_block_height=12)
            bds.db.fetchrow = AsyncMock(return_value={"indexed_height": 12})

            status = await bds.get_monitoring_status(current_block_height=12)

            self.assertIsNone(status["height_lag"])
            self.assertIsNone(status["indexed"]["indexed_height"])
            self.assertIn("index_history_gap", [alert["code"] for alert in status["alerts"]])

    async def test_gapped_history_never_reports_a_ready_height(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir)
            bds.db.fetchrow = AsyncMock(
                return_value={
                    "indexed_block_count": 11,
                    "indexed_height": 12,
                    "indexed_first_height": 0,
                    "indexed_first_native_height": 1,
                    "indexed_block_hash": "BLOCK-12",
                }
            )
            status = await bds.get_status(current_block_height=12)

            self.assertIsNone(status["indexed"]["indexed_height"])
            self.assertIsNone(status["height_lag"])
            self.assertEqual(status["db_status"], "error")
            self.assertIn("index_history_gap", [alert["code"] for alert in status["alerts"]])

    async def test_rpc_follower_retries_the_failed_height_without_a_spool(self):
        with TemporaryDirectory() as root:
            spool = Path(root) / "unused"
            bds = _RecordingBDS(str(spool), indexed_height=9)
            bds._reindexer = BdsReindexer(
                bds=bds, block_source=MagicMock(), state_patch_manager=MagicMock()
            )
            bds._reindexer.build_payload = AsyncMock(
                side_effect=lambda height: _payload(height, "C")
            )
            bds.persist_block = AsyncMock(side_effect=[True, False, True, True])

            with self.assertRaisesRegex(RuntimeError, "11"):
                await bds._catch_up_once(12)
            self.assertEqual(bds._indexed_height, 10)
            await bds._catch_up_once(12)

            self.assertEqual(bds._indexed_height, 12)
            requested = [c.args[0] for c in bds._reindexer.build_payload.await_args_list]
            self.assertEqual(requested, [10, 11, 11, 12])
            self.assertFalse(spool.exists())

    async def test_commit_during_an_inflight_write_wakes_the_follower(self):
        bds = BDS(BdsConfig(rpc_url="http://localhost:26657", catchup_enabled=False))
        bds.CATCHUP_RETRY_DELAY_SECONDS = 0
        # Resume from block 8 in Postgres after it becomes available.
        bds.initialize_storage = AsyncMock(side_effect=[ConnectionRefusedError(), None])
        bds.db.fetchrow = AsyncMock(return_value=_indexed_span(8))
        entered, release, caught_up, commit = (asyncio.Event() for _ in range(4))
        head = {"height": 9}
        indexed = []

        async def write(height):
            if height == 9:
                entered.set()
                await release.wait()
            indexed.append(height)
            if height == 12:
                caught_up.set()

        bds.start({"chain_id": "local"}, MagicMock(), commit, lambda: head)
        try:
            bds._block_source.latest_height = AsyncMock(return_value=12)
            bds._verify_native_tip = AsyncMock()
            bds._reindexer.index_block = write
            await asyncio.wait_for(entered.wait(), 1)
            for height in [10, 11, 12]:
                head["height"] = height
                commit.set()
            release.set()
            await asyncio.wait_for(caught_up.wait(), 1)
            self.assertEqual(indexed, [9, 10, 11, 12])
            self.assertEqual(bds.initialize_storage.await_count, 2)
        finally:
            await bds.close()

    async def test_status_reports_spool_and_index_lag(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir)
            Path(spool_dir).mkdir(parents=True, exist_ok=True)
            _legacy_spool(bds, _payload(11, "A"))
            _legacy_spool(bds, _payload(12, "B"))
            bds.db.pool = MagicMock()
            bds.db.pool.get_size.return_value = 8
            bds.db.pool.get_idle_size.return_value = 3
            bds.db.pool.get_max_size.return_value = 10
            bds.db.pool.get_min_size.return_value = 2
            bds.db.fetchrow = AsyncMock(
                return_value={
                    **_indexed_span(9),
                    "indexed_block_hash": "BLOCK-9",
                    "indexed_block_time": 9,
                    "indexed_block_time_iso": datetime(2026, 1, 1, tzinfo=UTC),
                    "indexed_tx_count": 3,
                    "indexed_app_hash": "APP-9",
                }
            )

            status = await bds.get_status(current_block_height=12)

            self.assertFalse(status["worker_running"])
            self.assertEqual(status["spool_pending_count"], 2)
            self.assertGreater(status["spool_total_bytes"], 0)
            self.assertEqual(status["spool_oldest_pending"]["block_height"], 11)
            self.assertEqual(status["spool_newest_pending"]["block_height"], 12)
            self.assertEqual(status["indexed"]["indexed_height"], 9)
            self.assertEqual(status["height_lag"], 3)
            self.assertTrue(status["catching_up"])
            self.assertEqual(
                status["pool"],
                {
                    "size": 8,
                    "idle": 3,
                    "in_use": 5,
                    "max_size": 10,
                    "min_size": 2,
                    "utilization": 0.5,
                },
            )
            self.assertIsInstance(status["alerts"], list)
            self.assertFalse(status["index_ready"])
            self.assertTrue(
                {
                    "queue_depth",
                    "queue_capacity",
                    "queue_utilization",
                    "last_enqueue_error",
                }.isdisjoint(status)
            )

    async def test_status_names_a_leftover_spool_file_it_cannot_read(self):
        valid = _payload(12, "B").to_spool_dict()

        def malformed_meta(**override):
            return json.dumps({**valid, "block_meta": {**valid["block_meta"], **override}})

        for text, reason in [
            ("", "Expecting value"),
            ("\0" * 64, "Expecting value"),
            ("[]", "attribute"),
            ('{"version": 4, "protocol": 1}', "block_meta"),
            (json.dumps({**valid, "block_time": None}), "TypeError"),
            (json.dumps({**valid, "version": 3}), "unsupported BDS spool format version"),
            (json.dumps({**valid, "block_meta": None}), "block_meta"),
            (json.dumps({**valid, "block_meta": {"height": 12}}), "block_meta"),
            (malformed_meta(height=True), "block_meta"),
            (malformed_meta(height=0), "block_meta"),
            (malformed_meta(hash=""), "block_meta"),
            (malformed_meta(nanos=None), "block_meta"),
            (json.dumps({**valid, "app_hash": None}), "app_hash"),
            (json.dumps({**valid, "app_hash": 1}), "app_hash"),
            (json.dumps({**valid, "app_hash": ""}), "app_hash"),
            (json.dumps({**valid, "state_patches": None}), "state_patches"),
        ]:
            with self.subTest(text=text[:20]), TemporaryDirectory() as spool_dir:
                bds = _RecordingBDS(spool_dir)
                _legacy_spool(bds, _payload(11, "A"))
                damaged = Path(spool_dir) / f"{12:020d}-B.json"
                damaged.write_text(text)

                status = await bds.get_status(current_block_height=12)

                self.assertEqual(status["spool_oldest_pending"]["block_height"], 11)
                newest = status["spool_newest_pending"]
                self.assertEqual((newest["file"], newest["size_bytes"]), (damaged.name, len(text)))
                self.assertIn(reason, newest["error"])
                self.assertEqual((await bds.get_spool_entries())[1], newest)
                with self.assertRaisesRegex(ValueError, damaged.name):
                    await bds.compact_spool()
                self.assertTrue(damaged.exists())

    async def test_status_alerts_when_indexed_height_is_ahead_of_chain(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir)
            Path(spool_dir).mkdir(parents=True, exist_ok=True)
            bds.db.fetchrow = AsyncMock(
                return_value={
                    **_indexed_span(16647),
                    "indexed_block_hash": "BLOCK-16647",
                    "indexed_block_time": 16647,
                    "indexed_block_time_iso": datetime(2026, 1, 1, tzinfo=UTC),
                    "indexed_tx_count": 3,
                    "indexed_app_hash": "APP-16647",
                }
            )

            status = await bds.get_status(current_block_height=60)

            self.assertEqual(status["height_lag"], 0)
            self.assertEqual(status["index_height_delta"], -16587)
            self.assertFalse(status["catching_up"])
            self.assertIn(
                {
                    "level": "error",
                    "code": "indexed_height_ahead",
                    "message": ("BDS indexed height is ahead of the current chain height"),
                    "current_block_height": 60,
                    "indexed_height": 16647,
                    "value": 16587,
                },
                status["alerts"],
            )

    async def test_spool_entries_return_ordered_metadata(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir)
            Path(spool_dir).mkdir(parents=True, exist_ok=True)
            _legacy_spool(bds, _payload(12, "B"))
            _legacy_spool(bds, _payload(11, "A"))

            spool_entries = await bds.get_spool_entries(limit=10, offset=0)

            self.assertEqual([entry["block_height"] for entry in spool_entries], [11, 12])
            self.assertEqual(spool_entries[0]["block_hash"], "A")
            self.assertEqual(spool_entries[1]["block_hash"], "B")

    async def test_compact_spool_removes_only_matching_indexed_blocks(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir)
            _legacy_spool(bds, _payload(7, "MISSING"))
            _legacy_spool(bds, _payload(8, "MATCH"))
            _legacy_spool(bds, _payload(9, "BLOCK-CONFLICT"))
            _legacy_spool(bds, _payload(10, "APP-CONFLICT"))
            _legacy_spool(bds, _payload(12, "FRESH"))
            expected_bytes = next(bds.spool_dir.glob("*-MATCH.json")).stat().st_size
            (Path(spool_dir) / "orphan.json.tmp").write_text("temp", encoding="utf-8")
            bds.db.fetchval = AsyncMock(return_value=10)
            bds.db.fetch = AsyncMock(
                return_value=[
                    {"height": 8, "block_hash": "MATCH", "app_hash": "APP-8"},
                    {"height": 9, "block_hash": "OTHER-BLOCK", "app_hash": "APP-9"},
                    {"height": 10, "block_hash": "APP-CONFLICT", "app_hash": "OTHER-APP"},
                ]
            )

            result = await bds.compact_spool()

            self.assertEqual(result["indexed_height"], 10)
            self.assertEqual(result["removed_files"], 1)
            self.assertEqual(result["removed_bytes"], expected_bytes)
            self.assertEqual(result["removed_temp_files"], 1)
            self.assertEqual(result["kept_files"], 4)
            self.assertFalse((Path(spool_dir) / "orphan.json.tmp").exists())
            remaining = sorted(Path(spool_dir).glob("*.json"))
            self.assertEqual(
                [path.stem.split("-", 1)[1] for path in remaining],
                ["MISSING", "BLOCK-CONFLICT", "APP-CONFLICT", "FRESH"],
            )
            bds.db.fetch.assert_awaited_once()

    async def test_drain_spool_replays_and_flushes_pending_entries(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir, indexed_height=None)
            Path(spool_dir).mkdir(parents=True, exist_ok=True)
            _legacy_spool(bds, _payload(11, "A"))
            _legacy_spool(bds, _payload(12, "B"))
            bds.db.fetchval = AsyncMock(return_value=12)
            bds.db.fetch = AsyncMock(
                return_value=[
                    {"height": 11, "block_hash": "A", "app_hash": "APP-11"},
                    {"height": 12, "block_hash": "B", "app_hash": "APP-12"},
                ]
            )
            bds.db.fetchrow = AsyncMock(
                side_effect=[
                    _indexed_span(10),
                    {
                        **_indexed_span(12),
                        "indexed_block_hash": "BLOCK-12",
                        "indexed_block_time": 12,
                        "indexed_block_time_iso": datetime(2026, 1, 12, tzinfo=UTC),
                        "indexed_tx_count": 2,
                        "indexed_app_hash": "APP-12",
                    },
                ]
            )

            result = await bds.drain_spool(timeout_seconds=0.5)
            await bds.close()

            self.assertFalse(result["timed_out"])
            self.assertEqual(bds.persisted_heights, [11, 12])
            self.assertEqual(result["status"]["spool_pending_count"], 0)
            self.assertEqual(result["compacted"]["kept_files"], 0)

    async def test_drain_spool_times_out_when_only_future_blocks_remain(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir, indexed_height=10)
            _legacy_spool(bds, _payload(12, "FUTURE"))
            bds.db.fetchval = AsyncMock(return_value=10)
            bds.db.fetchrow = AsyncMock(side_effect=[_indexed_span(10), None])

            result = await bds.drain_spool(timeout_seconds=0.1)
            await bds.close()

            self.assertTrue(result["timed_out"])
            self.assertEqual(result["status"]["spool_pending_count"], 1)
            self.assertEqual(bds.persisted_heights, [])

    async def test_catch_up_starts_no_earlier_than_the_initial_height(self):
        with TemporaryDirectory() as spool_dir:
            bds = _RecordingBDS(spool_dir, indexed_height=10)
            bds.follow_chain_start({"initial_height": "12"})
            bds._reindexer = BdsReindexer(
                bds=bds, block_source=MagicMock(), state_patch_manager=MagicMock()
            )
            bds._reindexer.build_payload = AsyncMock(
                side_effect=lambda height: _payload(height, "C")
            )

            await bds._catch_up_once(13)

            requested = [call.args[0] for call in bds._reindexer.build_payload.await_args_list]
            self.assertEqual(requested, [12, 13])

    def test_a_chain_from_height_one_is_unchanged(self):
        bds = _RecordingBDS("unused", indexed_height=0)
        bds.follow_chain_start({"initial_height": "1"})
        self.assertEqual(bds._next_expected_height(), 1)
        bds.follow_chain_start({})
        self.assertEqual(bds._next_expected_height(), 1)


if __name__ == "__main__":
    unittest.main()

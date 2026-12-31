import base64
import hashlib
import json
import os
import tarfile
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import asyncpg
from schedule_support import genesis_schedule, genesis_schedule_text

from xian.node_setup import genesis_sha256
from xian.services.bds import sql
from xian.services.bds.bds import BDS, BdsHistoryError
from xian.services.bds.candles import get_candle_source_spec
from xian.services.bds.config import BdsConfig
from xian.services.bds.payloads import BdsBlockPayload, BdsTransactionPayload
from xian.services.bds.reindex import BdsReindexer
from xian.services.bds.snapshot import (
    SNAPSHOT_FORMAT_VERSION,
    TABLE_SPECS,
    default_snapshot_output_path,
    deserialize_snapshot_row,
    export_bds_snapshot,
    import_bds_snapshot,
    serialize_snapshot_row,
)


def _chain_genesis(first_height=1):
    return {
        "chain_id": "test-chain",
        "initial_height": str(first_height),
        "abci_genesis": {"genesis": [{"key": "__execution_policy", "value": genesis_schedule()}]},
    }


def _block_row(height, block_hash, app_hash, now):
    return {
        "height": height,
        "block_hash": block_hash,
        "block_time": height,
        "block_time_iso": now,
        "tx_count": 1,
        "app_hash": app_hash,
        "created_at": now,
        "protocol": 1,
    }


class _FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeAcquire:
    def __init__(self, connection):
        self._connection = connection

    async def __aenter__(self):
        return self._connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeConnection:
    def __init__(self, rows_by_table):
        self.rows_by_table = rows_by_table
        self.inserted = {}
        self.sequence_resets = 0
        self.indexed = {}

    def transaction(self, **kwargs):
        return _FakeTransaction()

    async def fetchrow(self, query):
        assert query == sql.select_index_status()
        return self.indexed

    async def cursor(self, query):
        table = query.split("FROM ", 1)[1].split(" ", 1)[0]
        for row in self.rows_by_table.get(table, []):
            yield row

    async def executemany(self, query, records):
        table = query.split("INTO ", 1)[1].split(" ", 1)[0]
        self.inserted.setdefault(table, []).extend(records)

    async def execute(self, query):
        if "setval(" in query:
            self.sequence_resets += 1


class _FakePool:
    def __init__(self, connection):
        self._connection = connection

    def acquire(self, *, timeout=None):
        # Production DB passes an acquire timeout; fake ignores it.
        del timeout
        return _FakeAcquire(self._connection)


class _FakeDb:
    def __init__(self, connection):
        self.pool = _FakePool(connection)

    def acquire(self, *, timeout=None):
        return self.pool.acquire(timeout=timeout)


class _FakeBds:
    def __init__(self, connection, status, *, first_height=1):
        self.db = _FakeDb(connection)
        self.first_height = first_height
        connection.indexed = status["indexed"]
        self._status = status
        self.reset_count = 0
        self.clear_spool_count = 0
        self.compact_result = {"removed_files": 0, "kept_files": 0}

    async def get_status(self):
        return self._status

    async def replace_schema(self, connection):
        self.reset_count += 1

    def clear_spool(self):
        self.clear_spool_count += 1

    def validated_spool_blocks(self):
        return {}

    async def compact_spool(self):
        return self.compact_result


class _FakeBlockSource:
    def __init__(self):
        self.blocks = {}

    async def block(self, height: int) -> dict:
        return self.blocks[height]

    async def execution_schedule(self) -> str:
        return genesis_schedule_text()

    async def latest_height(self) -> int:
        return max(self.blocks, default=0)

    async def block_results(self, height: int) -> dict:
        return {"height": str(height), "app_hash": base64.b64encode(bytes(range(32))).decode()}


@unittest.skipUnless(os.environ.get("XIAN_TEST_BDS_DSN"), "requires PostgreSQL")
class BdsSnapshotRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = os.environ["XIAN_TEST_BDS_DSN"]
        schema = f"bds_restore_{uuid4().hex}"
        admin = await asyncpg.connect(dsn)
        self.addAsyncCleanup(admin.close)
        await admin.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(admin.execute, f"DROP SCHEMA {schema} CASCADE")
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.bds = BDS(BdsConfig(spool_dir=str(self.directory / "spool")))
        self.bds.db.pool = await asyncpg.create_pool(
            dsn, min_size=1, max_size=1, server_settings={"search_path": schema}
        )
        self.addAsyncCleanup(self.bds.close)
        self.bds.open_storage = AsyncMock()  # Keep the isolated pool across restarts.

    async def test_long_call_and_event_names_keep_exact_equality_and_order(self):
        await self.bds.initialize_storage(_chain_genesis(), reset=True)
        prefix = "name_" + hashlib.shake_256(b"name").hexdigest(2048)
        transactions = []
        for index, suffix in enumerate(["a", "b", "a"]):
            name = prefix + suffix
            payload = {"sender": "alice", "nonce": index, "contract": name, "function": name}
            receipt = {
                "hash": f"TX-{index}",
                "status": 0,
                "chi_used": 20,
                "state": [],
                "events": [{"contract": "con_test", "event": name}],
            }
            transactions.append(
                BdsTransactionPayload(index, {"payload": payload}, payload, receipt)
            )
        block = BdsBlockPayload(
            block_meta={"height": 1, "hash": "BLOCK-1", "nanos": 1},
            app_hash="APP-1",
            protocol=1,
            block_time=datetime.now(UTC),
            transactions=transactions,
        )
        self.assertTrue(await self.bds.persist_block(block))
        name = prefix + "a"
        txs = await self.bds.get_txs_by_contract(name)
        self.assertEqual([(tx["tx_index"], tx["function"]) for tx in txs], [(2, name), (0, name)])
        events = await self.bds.get_events("con_test", name)
        self.assertEqual([event["tx_index"] for event in events], [2, 0])
        events = await self.bds.get_events("con_test", name, after_id=0)
        self.assertEqual([event["tx_index"] for event in events], [0, 2])

    async def _append_transfers(self, height):
        payload = {
            "sender": "alice",
            "nonce": height,
            "contract": "currency",
            "function": "transfer",
        }
        receipt = {
            "hash": f"TX-{height}",
            "status": 0,
            "chi_used": 20,
            "state": [],
            "events": [{"contract": "currency", "event": "Transfer"}] * 2,
        }
        return await self.bds.persist_block(
            BdsBlockPayload(
                block_meta={"height": height, "hash": f"BLOCK-{height}", "nanos": height},
                app_hash=f"APP-{height}",
                protocol=1,
                block_time=datetime.now(UTC),
                transactions=[BdsTransactionPayload(0, {"payload": payload}, payload, receipt)],
            )
        )

    async def test_retry_and_clean_replay_resume_the_same_event_cursor(self):
        await self.bds.initialize_storage(_chain_genesis(), reset=True)
        with patch(
            "xian.services.bds.bds._write_state_changes", side_effect=RuntimeError("interrupted")
        ):
            self.assertFalse(await self._append_transfers(1))
        self.assertTrue(await self._append_transfers(1))
        consumed = await self.bds.get_events("currency", "Transfer", after_id=0)
        self.assertEqual(len(consumed), 2)
        cursor = consumed[-1]["id"]

        await self.bds.initialize_storage(_chain_genesis(), reset=True)
        self.assertTrue(await self._append_transfers(1))
        self.assertTrue(await self._append_transfers(2))
        remaining = await self.bds.get_events("currency", "Transfer", after_id=cursor)
        self.assertEqual(
            [(r["tx_hash"], r["event_index"]) for r in remaining], [("TX-2", 0), ("TX-2", 1)]
        )

    async def test_empty_candle_window_keeps_cursor_to_older_fills(self):
        await self.bds.initialize_storage(_chain_genesis(), reset=True)
        source = get_candle_source_spec().with_contract("con_custom_pairs")
        # A newer Swap without a price puts the fill outside the 24-hour window.
        for height, amount_out in ((1, 6), (2, 0)):
            payload = {
                "sender": "alice",
                "nonce": height,
                "contract": source.contract,
                "function": "swap",
            }
            event = {
                "contract": source.contract,
                "event": "Swap",
                "data_indexed": {"pair": 7},
                "data": {"amount0In": 2, "amount1Out": amount_out},
            }
            receipt = {
                "hash": f"TX-{height}",
                "status": 0,
                "chi_used": 20,
                "state": [],
                "events": [event],
            }
            block = BdsBlockPayload(
                block_meta={"height": height, "hash": f"BLOCK-{height}", "nanos": height},
                app_hash=f"APP-{height}",
                protocol=1,
                block_time=datetime(2026, 1, height * 2, tzinfo=UTC),
                transactions=[BdsTransactionPayload(0, {"payload": payload}, payload, receipt)],
            )
            self.assertTrue(await self.bds.persist_block(block))

        page = await self.bds.get_dex_candles(7, source_spec=source, limit=1)
        self.assertEqual(page["items"], [])
        self.assertIsNotNone(page["next_before"])
        older = await self.bds.get_dex_candles(
            7, source_spec=source, limit=1, end_time=page["next_before"]
        )
        self.assertEqual([item["close"] for item in older["items"]], [3])
        self.assertIsNone(older["next_before"])

    async def test_interrupted_export_keeps_the_last_complete_archive(self):
        genesis = _chain_genesis()
        await self.bds.initialize_storage(genesis, reset=True)
        archive = self.directory / "latest.tar.gz"
        await export_bds_snapshot(bds=self.bds, output_path=archive, genesis=genesis)
        archive.chmod(0o600)
        previous = archive.read_bytes()
        self.assertTrue(await self._append_transfers(1))

        with patch.object(tarfile.TarFile, "add", side_effect=OSError("disk full")):
            for output, force in [(archive, True), (self.directory / "new.tar.gz", False)]:
                with self.subTest(force=force), self.assertRaisesRegex(OSError, "disk full"):
                    await export_bds_snapshot(
                        bds=self.bds, output_path=output, genesis=genesis, force=force
                    )

        with self.subTest("replacement"):
            self.assertEqual(archive.read_bytes(), previous)
        with self.subTest("new archive"):
            self.assertEqual(list(self.directory.iterdir()), [archive])
        with self.assertRaises(FileExistsError):
            await export_bds_snapshot(bds=self.bds, output_path=archive, genesis=genesis)
        await export_bds_snapshot(bds=self.bds, output_path=archive, genesis=genesis, force=True)
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        with tarfile.open(archive) as snapshot:
            metadata = json.load(snapshot.extractfile("metadata.json"))
        self.assertEqual(metadata["indexed"]["indexed_height"], 1)

    async def test_export_respects_a_concurrent_publisher_without_force(self):
        genesis = _chain_genesis()
        await self.bds.initialize_storage(genesis, reset=True)
        archive = self.directory / "latest.tar.gz"
        get_status = self.bds.get_status

        async def another_export():
            archive.write_bytes(b"published by another exporter")
            return await get_status()

        for hard_links in (True, False):
            with self.subTest(hard_links=hard_links):
                if not hard_links:
                    self.enterContext(patch.object(Path, "hardlink_to", side_effect=OSError()))
                with (
                    patch.object(self.bds, "get_status", another_export),
                    self.assertRaises(FileExistsError),
                ):
                    await export_bds_snapshot(bds=self.bds, output_path=archive, genesis=genesis)
                self.assertEqual(archive.read_bytes(), b"published by another exporter")
                archive.unlink()

    async def test_export_handles_backup_volume_without_hard_links(self):
        genesis = _chain_genesis()
        await self.bds.initialize_storage(genesis, reset=True)
        archive = self.directory / "latest.tar.gz"

        def lost_destination(target):
            target.unlink()
            raise OSError("rename failed")

        with patch.object(Path, "hardlink_to", side_effect=OSError("links unavailable")):
            for failure in (OSError("rename failed"), lost_destination):
                with (
                    patch.object(Path, "replace", side_effect=failure),
                    self.assertRaisesRegex(OSError, "rename failed"),
                ):
                    await export_bds_snapshot(bds=self.bds, output_path=archive, genesis=genesis)
                self.assertFalse(archive.exists())
            await export_bds_snapshot(bds=self.bds, output_path=archive, genesis=genesis)
        with tarfile.open(archive) as snapshot:
            metadata = json.load(snapshot.extractfile("metadata.json"))
        self.assertEqual(metadata["indexed"]["indexed_height"], 0)

    async def test_unreadable_retained_spool_does_not_replace_the_index_on_import(self):
        genesis = _chain_genesis()
        await self.bds.initialize_storage(genesis, reset=True)
        archive = self.directory / "genesis.tar.gz"
        await export_bds_snapshot(bds=self.bds, output_path=archive, genesis=genesis)
        self.assertTrue(await self._append_transfers(1))
        bad = self.bds.spool_dir / "pending.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("unreadable")

        with self.assertRaisesRegex(ValueError, "spool file"):
            await import_bds_snapshot(
                bds=self.bds,
                snapshot_path=archive,
                genesis=genesis,
                expected_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
            )

        self.assertEqual(await self.bds.db.fetchval("SELECT MAX(height) FROM blocks"), 1)
        self.assertEqual(len(await self.bds.get_events("currency", "Transfer")), 2)
        self.assertEqual(bad.read_text(), "unreadable")

    async def test_cursor_survives_genesis_and_nonempty_snapshot_restore(self):
        genesis = _chain_genesis()
        await self.bds.initialize_storage(genesis, reset=True)
        for height in (1, 2):
            archive = self.directory / f"before-{height}.tar.gz"
            await export_bds_snapshot(bds=self.bds, output_path=archive, genesis=genesis)
            await import_bds_snapshot(
                bds=self.bds,
                snapshot_path=archive,
                genesis=genesis,
                expected_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
            )
            self.assertTrue(await self._append_transfers(height))
            cursor = 2 * (height - 1)
            page = await self.bds.get_events("currency", "Transfer", after_id=cursor)
            self.assertEqual([r["id"] for r in page], [cursor + 1, cursor + 2])

    async def test_address_with_a_zero_byte_has_no_sender_history(self):
        await self.bds.initialize_storage(_chain_genesis(), reset=True)
        self.assertTrue(await self.bds.get_txs_by_sender("sys"))
        self.assertEqual(await self.bds.get_txs_by_sender("sys\0reserve"), [])

    async def test_control_characters_round_trip_in_postgres_history_and_filters(self):
        await self.bds.initialize_storage(_chain_genesis(), reset=True)
        keys = ["\0", "\x010", "\x011", r"\u0000", r"\u00010", "\\\0"]
        nested = {key: [key] for key in keys}
        payload = {
            "sender": "alice",
            "nonce": 1,
            "contract": "con_test",
            "function": "save",
            "kwargs": {"message": nested},
        }
        name = "Recorded\0\x010"
        receipt = {
            "hash": "TX",
            "status": 0,
            "chi_used": 20,
            "result": nested,
            "state": [{"key": "con_test.items:" + key, "value": nested} for key in keys],
            "events": [{"contract": "con_test", "event": name, "data_indexed": nested}],
        }
        block = BdsBlockPayload(
            block_meta={"height": 1, "hash": "BLOCK-1", "nanos": 1},
            app_hash="APP-1",
            protocol=1,
            block_time=datetime.now(UTC),
            transactions=[BdsTransactionPayload(0, {"payload": payload}, payload, receipt)],
        )
        self.assertTrue(await self.bds.persist_block(block))
        tx = await self.bds.get_tx("TX")
        self.assertEqual(json.loads(tx["payload"]), payload)
        self.assertEqual(json.loads(tx["envelope"]), {"payload": payload})
        self.assertEqual(json.loads(tx["result"]), nested)
        for key in keys:
            path = "con_test.items:" + key
            [current] = await self.bds.get_state(path)
            self.assertEqual(current["key"], path)
            [change] = await self.bds.get_state_history(path)
            self.assertEqual(json.loads(change["value"]), nested)
            previous = await self.bds.get_state_previous(path)
            self.assertEqual(json.loads(previous["current_value"]), nested)
        for cursor in (None, 0):
            [event] = await self.bds.get_events("con_test", name, after_id=cursor)
            self.assertEqual(event["event"], name)
            self.assertEqual(json.loads(event["data_indexed"]), nested)

    async def test_genesis_balance_includes_final_reward_writes(self):
        genesis = _chain_genesis()
        key = "currency.balances:alice"
        genesis["abci_genesis"]["genesis"].append({"key": key, "value": 500})
        genesis["abci_genesis"]["rewards"] = [{"key": key, "value": 550}]
        await self.bds.initialize_storage(genesis, reset=True)
        [balance] = await self.bds.get_state(key)
        self.assertEqual(json.loads(balance["value"]), 550)

    async def test_governed_source_patch_refreshes_token_catalog_without_changing_submitter(self):
        genesis = _chain_genesis()
        key = "currency.__source__"
        token = """balances = Hash(default_value=0)
@export
def change_metadata(key, value): pass
@export
def transfer(amount, to): pass
@export
def approve(amount, to): pass
@export
def transfer_from(amount, to, main_account): pass
@export
def balance_of(address): return balances[address]
"""
        genesis["abci_genesis"]["genesis"].append({"key": key, "value": token})
        await self.bds.initialize_storage(genesis, reset=True)
        [original] = await self.bds.get_contracts()
        self.assertEqual(original["submitted_at"], datetime(1970, 1, 1, 1, tzinfo=UTC))
        self.assertEqual((await self.bds.get_token_contracts())["total"], 1)

        updated = "@export\ndef version(): return 2\n"
        block = BdsBlockPayload(
            block_meta={"height": 1, "hash": "BLOCK-1", "nanos": 1},
            app_hash="APP-1",
            protocol=1,
            block_time=datetime.now(UTC),
            state_patch_hash="PATCH-1",
            state_patches=[{"changes": [{"key": key, "value": updated}]}],
        )
        self.assertTrue(await self.bds.persist_block(block))
        [state] = await self.bds.get_state(key)
        self.assertEqual(json.loads(state["value"]), updated)
        [current] = await self.bds.get_contracts()
        self.assertEqual(current, original | {"source": updated, "xsc001": False})
        self.assertEqual((await self.bds.get_token_contracts())["total"], 0)

    async def test_restart_rejects_replaced_allocations_even_with_the_same_chain_id(self):
        genesis = _chain_genesis()
        key = "currency.balances:alice"
        genesis["abci_genesis"]["genesis"].append({"key": key, "value": 500})
        await self.bds.initialize_storage(genesis, reset=True)
        await self.bds.initialize_storage(json.loads(json.dumps(genesis, indent=4)))
        await self.bds._refresh_indexed_height()
        self.assertTrue(self.bds.index_ready)
        other = _chain_genesis()
        other["abci_genesis"]["genesis"].append({"key": key, "value": 750})
        with self.assertRaisesRegex(BdsHistoryError, "genesis"):
            await self.bds.initialize_storage(other)
        self.assertFalse(self.bds.index_ready)
        balance = "SELECT value_numeric FROM state WHERE key = $1"
        self.assertEqual(await self.bds.db.fetchval(balance, [key]), 500)
        await self.bds.initialize_storage(other, reset=True)
        self.assertEqual(await self.bds.db.fetchval(balance, [key]), 750)

    async def test_export_cannot_relabel_the_index_with_another_genesis(self):
        genesis = _chain_genesis()
        await self.bds.initialize_storage(genesis, reset=True)
        archive = self.directory / "other.tar.gz"
        with self.assertRaisesRegex(ValueError, "genesis"):
            await export_bds_snapshot(
                bds=self.bds, output_path=archive, genesis=genesis | {"chain_id": "other"}
            )
        self.assertFalse(archive.exists())

    async def test_genesis_insert_conflict_verifies_the_backend_that_won(self):
        genesis = _chain_genesis()
        await self.bds.initialize_storage(genesis, reset=True)
        await self.bds.process_genesis_block(genesis)
        with self.assertRaisesRegex(BdsHistoryError, "genesis"):
            await self.bds.process_genesis_block(genesis | {"chain_id": "other"})

    async def test_missing_genesis_cannot_be_repaired_by_stamping_the_current_home(self):
        genesis = _chain_genesis()
        await self.bds.initialize_storage(genesis, reset=True)
        await self.bds.db.execute("DELETE FROM bds_meta WHERE key = 'genesis_sha256'")
        with self.assertRaisesRegex(BdsHistoryError, "genesis"):
            await self.bds.initialize_storage(genesis)

    async def test_first_block_must_extend_local_allocations_before_reset_and_append(self):
        genesis = _chain_genesis()
        genesis["abci_genesis"]["hash"] = "ab" * 32
        await self.bds.initialize_storage(genesis, reset=True)
        source = _FakeBlockSource()
        source.latest_height = AsyncMock(return_value=1)
        patches = Mock()
        patches.build_applied_patches_for_block.return_value = (None, [])
        reindexer = BdsReindexer(
            bds=self.bds, block_source=source, state_patch_manager=patches, chain_id="test-chain"
        )
        header = {
            "chain_id": "test-chain",
            "height": "1",
            "time": "2026-01-01T00:00:01Z",
            "app_hash": "cd" * 32,
        }
        source.blocks[1] = {"block_id": {"hash": "BLOCK-1"}, "block": {"header": header}}
        with self.assertRaisesRegex(BdsHistoryError, "genesis"):
            await reindexer.verify_rebuild_range(1, None, None)
        with self.assertRaisesRegex(RuntimeError, "block 1"):
            await reindexer.index_block(1)
        self.assertIsNone(await self.bds.get_block(1))
        self.assertFalse(self.bds.index_ready)
        header["app_hash"] = "AB" * 32
        await reindexer.verify_rebuild_range(1, None, None)
        await reindexer.index_block(1)
        self.assertEqual((await self.bds.get_block(1))["block_hash"], "BLOCK-1")

    async def test_reindex_refuses_to_join_distinct_histories_of_the_same_genesis(self):
        genesis = _chain_genesis(first_height=12)
        await self.bds.initialize_storage(genesis, reset=True)
        source = _FakeBlockSource()
        patches = Mock()
        patches.build_applied_patches_for_block.return_value = (None, [])
        reindexer = BdsReindexer(
            bds=self.bds, block_source=source, state_patch_manager=patches, chain_id="test-chain"
        )
        for height in (12, 13):
            source.blocks[height] = {
                "block_id": {"hash": f"BLOCK-{height}"},
                "block": {
                    "header": {
                        "chain_id": "test-chain",
                        "height": str(height),
                        "time": f"2026-01-01T00:00:{height}Z",
                        "last_block_id": {"hash": ""},
                        "app_hash": "",
                    }
                },
            }
        await reindexer.index_block(12)
        header = source.blocks[13]["block"]["header"]
        parent_root = bytes(range(32)).hex()
        for block_hash, app_hash in (("OTHER", parent_root), ("BLOCK-12", "00" * 32)):
            header.update(last_block_id={"hash": block_hash}, app_hash=app_hash)
            with self.assertRaisesRegex(RuntimeError, "block 13"):
                await reindexer.index_block(13)
            self.assertIsNone(await self.bds.get_block(13))
            self.assertFalse(self.bds.index_ready)
        header.update(last_block_id={"hash": "block-12"}, app_hash=parent_root)
        await reindexer.index_block(13)
        await reindexer.index_block(13)
        self.assertEqual((await self.bds.get_block(13))["block_hash"], "BLOCK-13")
        self.assertTrue(self.bds.index_ready)

    async def _start_verified_tip(self):
        await self.bds.initialize_storage(_chain_genesis(), reset=True)
        block = BdsBlockPayload(
            block_meta={"height": 1, "hash": "BLOCK-1", "nanos": 1},
            app_hash="APP-1",
            protocol=1,
            block_time=datetime.now(UTC),
        )
        self.assertTrue(await self.bds.persist_block(block))
        self.bds._reindexer = Mock()
        self.bds._reindexer.index_checkpoint = AsyncMock(return_value=("BLOCK-1", "APP-1"))
        await self.bds._refresh_indexed_height()
        task = self.enterContext(patch.object(self.bds, "_catchup_task"))
        task.done.return_value = False

    async def test_graphql_rechecks_live_tip_after_database_replacement(self):
        await self._start_verified_tip()
        probe = uuid4().hex
        reader = await asyncpg.connect(
            os.environ["XIAN_TEST_BDS_DSN"],
            server_settings={"application_name": "xian-graphql-" + probe},
        )
        self.addAsyncCleanup(reader.close)

        async def ready():
            response = await self.bds.graphql_readiness(probe=probe, current_block_height=1)
            return response["ready"]

        self.assertTrue(await ready())
        await self.bds.db.execute("UPDATE blocks SET app_hash = 'OTHER' WHERE height = 1")
        self.assertFalse(await ready())
        await self.bds.db.execute("UPDATE blocks SET app_hash = 'APP-1' WHERE height = 1")
        self.assertTrue(await ready())

    async def test_retention_rechecks_database_identity_and_committed_follower_tip(self):
        await self._start_verified_tip()
        self.assertEqual(await self.bds.retention_height(4), 1)
        await self.bds.db.execute(
            "UPDATE bds_meta SET value = 'other' WHERE key = 'genesis_sha256'"
        )
        self.assertEqual(await self.bds.retention_height(4), 0)
        await self.bds.db.execute(
            "UPDATE bds_meta SET value = $1 WHERE key = 'genesis_sha256'",
            [genesis_sha256(_chain_genesis())],
        )
        self.assertEqual(await self.bds.retention_height(4), 1)
        await self.bds.db.execute("UPDATE blocks SET block_hash = 'OTHER' WHERE height = 1")
        self.assertEqual(await self.bds.retention_height(4), 0)
        await self.bds.db.execute("DELETE FROM blocks WHERE height = 1")
        self.assertEqual(await self.bds.retention_height(4), 0)

    async def test_native_follower_checks_existing_tip_even_without_a_new_block(self):
        genesis = _chain_genesis()
        await self.bds.initialize_storage(genesis, reset=True)
        source = _FakeBlockSource()
        source.earliest_height = AsyncMock(return_value=1)
        patches = Mock()
        patches.build_applied_patches_for_block.return_value = (None, [])
        self.bds._reindexer = BdsReindexer(
            bds=self.bds, block_source=source, state_patch_manager=patches, chain_id="test-chain"
        )
        header = {"chain_id": "test-chain", "height": "1", "time": "2026-01-01T00:00:01Z"}
        source.blocks[1] = {"block_id": {"hash": "BLOCK-1"}, "block": {"header": header}}
        await self.bds._refresh_indexed_height()
        source.earliest_height.assert_not_awaited()
        self.assertTrue((await self.bds.get_status())["index_ready"])
        await self.bds._reindexer.index_block(1)
        await self.bds.initialize_storage(genesis)
        source.blocks[1]["block_id"]["hash"] = "ANOTHER-RUN"
        with self.assertRaisesRegex(BdsHistoryError, "block 1"):
            await self.bds._refresh_indexed_height()
        self.assertFalse(self.bds.index_ready)
        self.assertFalse((await self.bds.get_status())["index_ready"])

        source.blocks[1]["block_id"]["hash"] = "BLOCK-1"
        await self.bds._refresh_indexed_height()
        self.assertTrue(self.bds.index_ready)
        await self.bds.initialize_storage(genesis)
        source.earliest_height.return_value = 2
        del source.blocks[1]
        successor = dict(header, height="2", last_block_id={"hash": "BLOCK-1"}, app_hash="00" * 32)
        source.blocks[2] = {"block_id": {"hash": "BLOCK-2"}, "block": {"header": successor}}
        with self.assertRaisesRegex(BdsHistoryError, "block 1"):
            await self.bds._refresh_indexed_height()
        self.assertFalse(self.bds.index_ready)
        successor["app_hash"] = bytes(range(32)).hex()
        await self.bds._refresh_indexed_height()
        self.assertTrue(self.bds.index_ready)

    async def test_failed_import_preserves_committed_database_and_spool(self):
        directory = self.directory
        spool = directory / "spool"
        spool.mkdir()
        original_spool_file = spool / "pending.json"
        genesis = _chain_genesis()
        bds = self.bds
        await bds.reset_schema()
        await bds.process_genesis_block(genesis)
        verified_archive = directory / "verified.tar.gz"
        await export_bds_snapshot(bds=bds, output_path=verified_archive, genesis=genesis)
        original_spool_file.write_text("pending", encoding="utf-8")

        now = datetime(2026, 1, 1, tzinfo=UTC)
        duplicated = {
            "key": "con.value",
            "value": "1",
            "last_change_id": 1,
            "last_tx_hash": None,
            "last_block_height": 1,
            "updated_at": now,
        }
        app_hash = bytes(range(32)).hex().upper()
        rows = {
            "bds_meta": [
                {"key": "genesis_sha256", "value": genesis_sha256(genesis), "updated_at": now},
                {"key": "schema_version", "value": str(sql.SCHEMA_VERSION), "updated_at": now},
            ],
            "blocks": [
                _block_row(0, "GENESIS", "GENESIS", now),
                _block_row(1, "BLOCK-1", app_hash, now),
            ],
            "state": [duplicated, duplicated],
        }
        status = {
            "indexed": {
                "indexed_height": 1,
                "indexed_block_hash": "BLOCK-1",
                "indexed_app_hash": app_hash,
            },
            "spool_pending_count": 0,
        }
        archive = directory / "restore.tar.gz"
        await export_bds_snapshot(
            bds=_FakeBds(_FakeConnection(rows), status), output_path=archive, genesis=genesis
        )
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()

        with self.assertRaises(asyncpg.UniqueViolationError):
            await import_bds_snapshot(
                bds=bds,
                snapshot_path=archive,
                clear_spool=True,
                genesis=genesis,
                expected_sha256=digest,
            )

        self.assertEqual(await bds.db.fetchval("SELECT MAX(height) FROM blocks"), 0)
        self.assertEqual(await bds.db.fetchval("SELECT COUNT(*) FROM state"), 1)
        self.assertTrue(original_spool_file.exists())
        result = await import_bds_snapshot(
            bds=bds,
            snapshot_path=verified_archive,
            clear_spool=True,
            genesis=genesis,
            expected_sha256=hashlib.sha256(verified_archive.read_bytes()).hexdigest(),
        )
        self.assertEqual(result["indexed_height"], 0)
        self.assertFalse(original_spool_file.exists())
        await bds.initialize_storage(genesis)
        next_change_id = await bds.db.fetchval(
            "SELECT nextval(pg_get_serial_sequence('state_changes', 'change_id'))"
        )
        self.assertEqual(next_change_id, 2)


class BdsSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_export_rejects_a_checkpoint_missing_from_the_block_rows(self):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        rows = {
            "bds_meta": [
                {"key": "schema_version", "value": str(sql.SCHEMA_VERSION), "updated_at": now},
            ],
        }
        bds = _FakeBds(
            _FakeConnection(rows),
            {
                "indexed": {
                    "indexed_height": 12,
                    "indexed_block_hash": "BLOCK-12",
                    "indexed_app_hash": "APP-12",
                },
                "spool_pending_count": 0,
            },
        )
        with TemporaryDirectory() as directory:
            output = Path(directory) / "snapshot.tar.gz"
            with self.assertRaisesRegex(ValueError, "checkpoint.*block table"):
                await export_bds_snapshot(bds=bds, output_path=output)
            self.assertFalse(output.exists())

    async def test_export_rejects_an_internal_gap_even_with_the_expected_checkpoint(self):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        rows = {
            "bds_meta": [
                {"key": "schema_version", "value": str(sql.SCHEMA_VERSION), "updated_at": now},
            ],
            "blocks": [
                _block_row(0, "GENESIS", "GENESIS", now),
                _block_row(1, "BLOCK-1", "APP-1", now),
                _block_row(3, "BLOCK-3", "APP-3", now),
            ],
        }
        bds = _FakeBds(
            _FakeConnection(rows),
            {
                "indexed": {
                    "indexed_height": 3,
                    "indexed_block_hash": "BLOCK-3",
                    "indexed_app_hash": "APP-3",
                },
                "spool_pending_count": 0,
            },
        )
        with TemporaryDirectory() as directory:
            output = Path(directory) / "snapshot.tar.gz"
            with self.assertRaisesRegex(ValueError, "not contiguous at height 2"):
                await export_bds_snapshot(bds=bds, output_path=output)
            self.assertFalse(output.exists())

    def test_default_snapshot_output_path_includes_height(self):
        output = default_snapshot_output_path(
            output_dir=Path("/tmp"),
            indexed_height=42,
            now=datetime(2026, 3, 20, tzinfo=UTC),
        )
        self.assertEqual(
            output.name,
            "xian-bds-snapshot-h42-20260320T000000Z.tar.gz",
        )

    def test_serialize_and_deserialize_roundtrip(self):
        rewards_spec = next(spec for spec in TABLE_SPECS if spec.name == "rewards")
        row = {
            "id": 7,
            "block_height": 12,
            "tx_hash": "TX-12",
            "tx_index": 0,
            "reward_index": 0,
            "type": "chi",
            "recipient_key": "currency.balances:alice",
            "source_contract": "con_token",
            "value": Decimal("12.34"),
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        }

        serialized = serialize_snapshot_row(rewards_spec, row)
        restored = deserialize_snapshot_row(rewards_spec, serialized)

        self.assertEqual(serialized["value"], "12.34")
        self.assertEqual(serialized["created_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(restored[8], Decimal("12.34"))
        self.assertEqual(restored[9], datetime(2026, 1, 1, tzinfo=UTC))

    async def test_export_and_import_snapshot_roundtrip(self):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        genesis = _chain_genesis(12)
        rows_by_table = {
            "bds_meta": [
                {"key": "genesis_sha256", "value": genesis_sha256(genesis), "updated_at": now},
                {
                    "key": "schema_version",
                    "value": str(sql.SCHEMA_VERSION),
                    "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
                },
            ],
            "blocks": [
                _block_row(0, "GENESIS", "GENESIS", now),
                _block_row(12, "BLOCK-12", bytes(range(32)).hex().upper(), now),
            ],
            "transactions": [
                {
                    "hash": "TX-12",
                    "block_height": 12,
                    "block_hash": "BLOCK-12",
                    "block_time": 12,
                    "tx_index": 0,
                    "sender": "alice",
                    "nonce": 1,
                    "contract": "con_token",
                    "function": "transfer",
                    "success": True,
                    "status_code": 0,
                    "chi_used": 25,
                    "result": {"ok": True},
                    "payload": {"sender": "alice"},
                    "envelope": {"payload": {"sender": "alice"}},
                    "created_at": datetime(2026, 1, 1, tzinfo=UTC),
                }
            ],
            "addresses": [
                {
                    "address": "alice",
                    "tx_count": 1,
                    "first_block_height": 12,
                    "first_seen": datetime(2026, 1, 1, tzinfo=UTC),
                    "last_block_height": 12,
                    "last_tx_index": 0,
                    "last_seen": datetime(2026, 1, 1, tzinfo=UTC),
                    "last_tx_hash": "TX-12",
                    "last_contract": "con_token",
                    "last_function": "transfer",
                    "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
                }
            ],
            "state_changes": [
                {
                    "change_id": 5,
                    "block_height": 12,
                    "block_hash": "BLOCK-12",
                    "block_time": 12,
                    "tx_hash": "TX-12",
                    "tx_index": 0,
                    "write_index": 0,
                    "key": "currency.balances:alice",
                    "new_value": {"__fixed__": "1"},
                    "previous_change_id": 4,
                    "previous_tx_hash": "TX-11",
                    "origin_type": "tx",
                    "created_at": datetime(2026, 1, 1, tzinfo=UTC),
                }
            ],
            "rewards": [
                {
                    "id": 3,
                    "block_height": 12,
                    "tx_hash": "TX-12",
                    "tx_index": 0,
                    "reward_index": 0,
                    "type": "chi",
                    "recipient_key": "currency.balances:alice",
                    "source_contract": "con_token",
                    "value": Decimal("12.34"),
                    "created_at": datetime(2026, 1, 1, tzinfo=UTC),
                }
            ],
        }
        status = {
            "indexed": {
                "indexed_height": 12,
                "indexed_block_hash": "BLOCK-12",
                "indexed_block_time_iso": datetime(2026, 1, 1, tzinfo=UTC),
                "indexed_app_hash": bytes(range(32)).hex().upper(),
            },
            "spool_pending_count": 0,
        }
        connection = _FakeConnection(rows_by_table)
        bds = _FakeBds(connection, status, first_height=12)

        with TemporaryDirectory() as temp_dir:
            snapshot_path = Path(temp_dir) / "snapshot.tar.gz"

            export_result = await export_bds_snapshot(
                bds=bds,
                output_path=snapshot_path,
                force=False,
                genesis=genesis,
            )

            self.assertEqual(export_result["indexed_height"], 12)
            self.assertTrue(snapshot_path.exists())

            with tarfile.open(snapshot_path, "r:gz") as archive:
                metadata = json.loads(archive.extractfile("metadata.json").read().decode("utf-8"))
            self.assertEqual(
                metadata["indexed"]["indexed_block_time_iso"], "2026-01-01T00:00:00+00:00"
            )
            self.assertEqual(metadata["tables"]["blocks"]["row_count"], 2)
            self.assertEqual(metadata["tables"]["state_changes"]["row_count"], 1)
            self.assertEqual(metadata["tables"]["addresses"]["row_count"], 1)

            import_connection = _FakeConnection({})
            import_bds = _FakeBds(import_connection, status, first_height=12)
            trusted_block_source = _FakeBlockSource()
            trusted_block_source.blocks[12] = {
                "block_id": {"hash": "BLOCK-12"},
                "block": {
                    "header": {"height": "12", "chain_id": "test-chain", "app_hash": "PREVIOUS"}
                },
            }
            import_result = await import_bds_snapshot(
                bds=import_bds,
                snapshot_path=snapshot_path,
                clear_spool=True,
                trusted_block_source=trusted_block_source,
                genesis=genesis,
            )

            self.assertEqual(import_bds.reset_count, 1)
            self.assertEqual(import_bds.clear_spool_count, 1)
            self.assertEqual(import_connection.sequence_resets, 3)
            self.assertEqual(import_connection.inserted["addresses"][0][0], "alice")
            self.assertEqual(import_connection.inserted["state_changes"][0][0], 5)
            self.assertEqual(import_connection.inserted["rewards"][0][8], Decimal("12.34"))
            self.assertEqual(import_result["indexed_height"], 12)

            pinned = _FakeBds(_FakeConnection({}), status, first_height=12)
            digest = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                await import_bds_snapshot(
                    bds=pinned,
                    snapshot_path=snapshot_path,
                    genesis=genesis,
                    expected_sha256="0" * 64,
                )
            with self.assertRaisesRegex(ValueError, "local chain and genesis"):
                await import_bds_snapshot(
                    bds=pinned,
                    snapshot_path=snapshot_path,
                    genesis=genesis | {"chain_id": "other"},
                    expected_sha256=digest,
                )
            self.assertEqual(pinned.reset_count, 0)
            restored = await import_bds_snapshot(
                bds=pinned, snapshot_path=snapshot_path, genesis=genesis, expected_sha256=digest
            )
            self.assertEqual(restored["indexed_height"], 12)
            self.assertEqual(pinned.reset_count, 1)

    async def test_import_snapshot_rejects_unsafe_link_member(self):
        status = {
            "indexed": {"indexed_height": None},
            "spool_pending_count": 0,
        }
        bds = _FakeBds(_FakeConnection({}), status)

        with TemporaryDirectory() as temp_dir:
            snapshot_path = Path(temp_dir) / "snapshot.tar.gz"
            metadata_path = Path(temp_dir) / "metadata.json"
            metadata_path.write_text(
                json.dumps(
                    {
                        "snapshot_format_version": SNAPSHOT_FORMAT_VERSION,
                        "schema_version": sql.SCHEMA_VERSION,
                        "tables": {},
                    }
                ),
                encoding="utf-8",
            )

            with tarfile.open(snapshot_path, "w:gz") as archive:
                archive.add(metadata_path, arcname="metadata.json")
                link_info = tarfile.TarInfo("blocks.jsonl")
                link_info.type = tarfile.SYMTYPE
                link_info.linkname = "/etc/passwd"
                archive.addfile(link_info)

            with self.assertRaises(tarfile.TarError):
                await import_bds_snapshot(
                    bds=bds,
                    snapshot_path=snapshot_path,
                    clear_spool=False,
                )

    async def test_import_snapshot_rejects_indexed_hash_mismatch(self):
        status = {
            "indexed": {
                "indexed_height": 12,
                "indexed_block_hash": "BLOCK-12",
                "indexed_app_hash": "APP-12",
            },
            "spool_pending_count": 0,
        }
        bds = _FakeBds(_FakeConnection({}), status)
        trusted_block_source = _FakeBlockSource()
        trusted_block_source.blocks[12] = {
            "block_id": {"hash": "BLOCK-999"},
            "block": {"header": {"height": "12", "app_hash": "APP-12"}},
        }

        with TemporaryDirectory() as temp_dir:
            snapshot_path = Path(temp_dir) / "snapshot.tar.gz"
            metadata_path = Path(temp_dir) / "metadata.json"
            metadata_path.write_text(
                json.dumps(
                    {
                        "snapshot_format_version": SNAPSHOT_FORMAT_VERSION,
                        "schema_version": sql.SCHEMA_VERSION,
                        "indexed": status["indexed"],
                        "tables": {},
                    }
                ),
                encoding="utf-8",
            )

            with tarfile.open(snapshot_path, "w:gz") as archive:
                archive.add(metadata_path, arcname="metadata.json")

            with self.assertRaisesRegex(ValueError, "block hash mismatch"):
                await import_bds_snapshot(
                    bds=bds,
                    snapshot_path=snapshot_path,
                    clear_spool=False,
                    trusted_block_source=trusted_block_source,
                )


if __name__ == "__main__":
    unittest.main()

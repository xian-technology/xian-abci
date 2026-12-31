import asyncio
import json
import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import asyncpg
from schedule_support import genesis_schedule
from xian_runtime_types.time import Datetime

from xian.services.bds import sql
from xian.services.bds.bds import BDS
from xian.services.bds.config import BdsConfig
from xian.services.bds.payloads import BdsBlockPayload, BdsTransactionPayload


class _FakeTransactionContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeConnection:
    def __init__(self, *, block_identity=None):
        self.execute_calls: list[tuple[str, tuple[object, ...]]] = []
        self.fetchrow_calls: list[tuple[str, tuple[object, ...]]] = []
        self.block_identity = block_identity
        self.batches = []

    def transaction(self, *, isolation=None):
        return _FakeTransactionContext()

    async def execute(self, query: str, *args):
        self.execute_calls.append((query, args))
        return "OK"

    async def executemany(self, query, rows):
        rows = list(rows)
        self.batches.append((query, rows))
        for row in rows:
            await self.execute(query, *row)

    async def fetchval(self, query: str, *args):
        if query == sql.next_event_id():
            return 1
        if query == sql.insert_block():
            self.execute_calls.append((query, args))
            return args[0] if self.block_identity is None else None
        raise AssertionError(f"Unexpected fetchval query: {query}")

    async def fetchrow(self, query: str, *args):
        if query == sql.select_indexed_tip():
            return {"indexed_height": 11 if self.block_identity is None else 12}
        if query == sql.select_indexed_block_span():
            last = 11 if self.block_identity is None else 12
            return {
                "indexed_first_height": 0,
                "indexed_first_native_height": 1,
                "indexed_height": last,
                "indexed_block_count": last + 1,
            }
        assert query == sql.select_block_identity()
        self.fetchrow_calls.append((query, args))
        return self.block_identity


class _FakeAcquireContext:
    def __init__(self, connection: _FakeConnection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakePool:
    def __init__(self, connection: _FakeConnection):
        self.connection = connection

    def acquire(self, *, timeout=None):
        # The production DB passes a pool acquire timeout; the fake ignores
        # it but accepts the kwarg so the call sites stay identical.
        del timeout
        return _FakeAcquireContext(self.connection)


async def _persist_transaction_block(bds, connection, tx, block_time):
    bds.db.pool = _FakePool(connection)
    return await bds.persist_block(
        BdsBlockPayload(
            block_meta={"height": 12, "hash": "BLOCK-12", "nanos": 12},
            block_time=block_time,
            app_hash="APP-12",
            protocol=1,
            transactions=[tx],
        )
    )


@unittest.skipUnless(os.environ.get("XIAN_TEST_BDS_DSN"), "requires PostgreSQL")
class BdsConcurrentPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_block_replay_projects_writes_once(self):
        barrier = asyncio.Barrier(2)
        sync_writers = False
        fail_state_batch = False
        history_round_trips = []

        class ConcurrentInsertConnection(asyncpg.Connection):
            async def execute(self, query, *args, **kwargs):
                if sync_writers and query == sql.lock_block_projection():
                    await barrier.wait()
                result = await super().execute(query, *args, **kwargs)
                if "INSERT INTO state_changes" in query:
                    history_round_trips.append(query)
                    if fail_state_batch:
                        raise RuntimeError("interrupted state batch")
                return result

        dsn = os.environ["XIAN_TEST_BDS_DSN"]
        schema = f"bds_replay_{uuid4().hex}"
        admin = await asyncpg.connect(dsn)
        self.addAsyncCleanup(admin.close)
        await admin.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(admin.execute, f"DROP SCHEMA {schema} CASCADE")

        bds = BDS(BdsConfig())
        bds.first_height = 12
        bds.db.pool = await asyncpg.create_pool(
            dsn,
            min_size=2,
            max_size=2,
            server_settings={"search_path": schema},
            connection_class=ConcurrentInsertConnection,
        )
        self.addAsyncCleanup(bds.close)
        async with bds.db.acquire() as connection:
            for create_table in (
                sql.create_meta,
                sql.create_blocks,
                sql.create_transactions,
                sql.create_addresses,
                sql.create_events,
                sql.create_state_changes,
                sql.create_state,
                sql.create_state_patches,
            ):
                await connection.execute(create_table())
            now = datetime.now(UTC)
            await connection.fetchval(
                sql.insert_block(), 0, "GENESIS", 0, now, 0, "GENESIS", now, 1
            )

        key = "con_settings.enabled"
        other_key = "con_settings.limit"
        tx_data = {"sender": "alice", "nonce": 1, "contract": "con_settings", "function": "set"}
        tx = BdsTransactionPayload(
            tx_index=0,
            envelope={"payload": tx_data},
            payload=tx_data,
            tx_result={
                "hash": "TX-1",
                "status": 0,
                "chi_used": 12,
                "events": [{"contract": "con_settings", "event": "Updated"}],
                "state": [
                    {"key": key, "value": False},
                    {"key": other_key, "value": None},
                    {"key": key, "value": "pending"},
                ],
            },
        )
        payload = BdsBlockPayload(
            block_meta={"height": 12, "hash": "BLOCK-12", "nanos": 12},
            block_time=now,
            app_hash="APP-12",
            protocol=1,
            transactions=[tx],
            state_patches=[{"changes": [{"key": key, "value": True}]}],
            state_patch_hash="PATCH-12",
        )

        ahead = replace(payload, block_meta={"height": 13, "hash": "BLOCK-13", "nanos": 13})
        self.assertFalse(await bds.persist_block(ahead))
        self.assertEqual(await bds.db.fetchval("SELECT COUNT(*) FROM blocks"), 1)

        fail_state_batch = True
        self.assertFalse(await bds.persist_block(payload))
        for table in ("transactions", "state_changes", "addresses", "state_patches"):
            self.assertEqual(await bds.db.fetchval(f"SELECT COUNT(*) FROM {table}"), 0)
        self.assertEqual(await bds.db.fetchval("SELECT COUNT(*) FROM blocks"), 1)
        fail_state_batch = False
        history_round_trips.clear()

        sync_writers = True
        async with asyncio.timeout(10):
            persisted = await asyncio.gather(bds.persist_block(payload), bds.persist_block(payload))

        self.assertEqual(persisted, [True, True])
        self.assertEqual(len(history_round_trips), 1)
        events = await bds.get_events("con_settings", "Updated", after_id=0)
        self.assertEqual([row["id"] for row in events], [1])
        self.assertEqual(
            await bds.db.fetchval("SELECT tx_count FROM addresses WHERE address = 'alice'"), 1
        )
        changes = await bds.db.fetch("""
            SELECT change_id, key, new_value, previous_change_id, previous_tx_hash, origin_type
            FROM state_changes ORDER BY tx_index, write_index
        """)
        first, other, last, patch = (change["change_id"] for change in changes)
        self.assertEqual(sorted([first, other, last, patch]), [first, other, last, patch])
        self.assertEqual(
            [tuple(row)[1:] for row in changes],
            [
                (key, "false", None, None, "transaction"),
                (other_key, "null", None, None, "transaction"),
                (key, '"pending"', first, "TX-1", "transaction"),
                (key, "true", last, "TX-1", "state_patch"),
            ],
        )
        state = await bds.db.fetchrow(
            "SELECT last_change_id, last_tx_hash, value FROM state WHERE key = $1", [key]
        )
        self.assertEqual(tuple(state), (patch, "PATCH-12", "true"))
        sync_writers = False

        # Replaying block 12 is harmless. Attaching its transaction to a new
        # block would leave state changes pointing to the wrong receipt.
        reused = replace(ahead, state_patches=[], state_patch_hash=None)
        self.assertFalse(await bds.persist_block(reused))
        self.assertIsNone(await bds.get_block(13))
        self.assertEqual(await bds.db.fetchval("SELECT COUNT(*) FROM state_changes"), 4)
        self.assertEqual(
            await bds.db.fetchval("SELECT tx_count FROM addresses WHERE address = 'alice'"), 1
        )

        self.assertTrue(
            await bds.persist_block(
                replace(
                    ahead,
                    transactions=[],
                    state_patches=[{"changes": [{"key": key, "value": False}]}],
                    state_patch_hash="PATCH-13",
                )
            )
        )
        previous = await bds.db.fetchrow(
            "SELECT previous_change_id, previous_tx_hash FROM state_changes WHERE block_height = 13"
        )
        self.assertEqual(tuple(previous), (patch, "PATCH-12"))
        await bds.db.fetchval(sql.insert_block(), [15, "BLOCK-15", 15, now, 0, "APP-15", now, 1])
        status = await bds.get_status(current_block_height=15)
        self.assertIsNone(status["indexed"]["indexed_height"])
        self.assertFalse(await bds.persist_block(ahead))
        self.assertEqual(await bds.db.fetchval("SELECT COUNT(*) FROM blocks"), 4)


class BdsPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_block_batches_state_writes_in_receipt_order(self):
        key = "con_settings.enabled"
        bds = BDS(BdsConfig())
        connection = _FakeConnection()
        bds.db.pool = _FakePool(connection)
        transactions = []
        for index, value in [(0, None), (2, "text")]:
            payload = {
                "sender": "alice",
                "nonce": index,
                "contract": "con_settings",
                "function": "set",
            }
            transactions.append(
                BdsTransactionPayload(
                    tx_index=index,
                    envelope={"payload": payload},
                    payload=payload,
                    tx_result={
                        "hash": f"TX-{index}",
                        "status": 0,
                        "chi_used": 12,
                        "state": [{"key": key, "value": value}],
                    },
                )
            )
        block_time = datetime(2026, 1, 1, tzinfo=UTC)
        block = BdsBlockPayload(
            block_meta={"height": 12, "hash": "BLOCK-12", "nanos": 12},
            block_time=block_time,
            app_hash="APP-12",
            protocol=1,
            transactions=transactions,
            state_patches=[{"changes": [{"key": key, "value": True}]}],
            state_patch_hash="PATCH-12",
        )

        self.assertTrue(await bds.persist_block(block))

        changes = next(
            args[4:]
            for query, args in connection.execute_calls
            if query == sql.write_state_changes()
        )
        self.assertEqual(
            list(zip(*changes, strict=True)),
            [
                ("TX-0", 0, 0, key, "null", "transaction"),
                ("TX-2", 2, 0, key, '"text"', "transaction"),
                ("PATCH-12", 3, 0, key, "true", "state_patch"),
            ],
        )
        address_batches = [
            rows for query, rows in connection.batches if query == sql.upsert_address_activity()
        ]
        self.assertEqual([row[4] for row in address_batches[0]], ["TX-0", "TX-2", "PATCH-12"])

    async def test_persist_block_places_patch_after_sparse_transaction_indices(self):
        bds = BDS(BdsConfig())
        connection = _FakeConnection()
        bds.db.pool = _FakePool(connection)
        tx_data = {"sender": "alice", "nonce": 1, "contract": "currency", "function": "transfer"}
        tx = BdsTransactionPayload(
            tx_index=1,
            envelope={"payload": tx_data},
            payload=tx_data,
            tx_result={"hash": "TX-1", "status": 0, "chi_used": 12, "state": []},
        )
        payload = BdsBlockPayload(
            block_meta={"height": 12, "hash": "BLOCK-12", "nanos": 12},
            block_time=datetime(2026, 1, 1, tzinfo=UTC),
            app_hash="APP-12",
            protocol=1,
            transactions=[tx],
            state_patches=[{"changes": [{"key": "con_settings.enabled", "value": True}]}],
            state_patch_hash="PATCH-12",
        )

        self.assertTrue(await bds.persist_block(payload))

        tx_indices = [
            (args[0], args[4])
            for query, args in connection.execute_calls
            if query == sql.insert_transaction()
        ]
        self.assertEqual(tx_indices, [("TX-1", 1), ("PATCH-12", 2)])

    async def test_the_system_receipt_is_indexed_after_transactions_and_patches(self):
        bds = BDS(BdsConfig())
        connection = _FakeConnection()
        bds.db.pool = _FakePool(connection)
        status, patch = "validators.statuses:abc", "governance.patches:zeta:status"
        tx_data = {"sender": "alice", "nonce": 1, "contract": "validators", "function": "leave"}
        tx = BdsTransactionPayload(
            tx_index=0,
            envelope={"payload": tx_data},
            payload=tx_data,
            tx_result={
                "hash": "TX-0",
                "status": 0,
                "chi_used": 12,
                "state": [{"key": status, "value": "leaving"}],
            },
        )
        event = {"contract": "currency", "event": "Transfer", "data": {"to": "foundation"}}
        block = BdsBlockPayload(
            block_meta={"height": 12, "hash": "BLOCK-12", "nanos": 12},
            block_time=datetime(2026, 1, 1, tzinfo=UTC),
            app_hash="APP-12",
            protocol=1,
            transactions=[tx],
            state_patches=[
                {
                    "changes": [
                        {"key": "con_settings.limit", "value": 5},
                        {"key": patch, "value": "approved"},
                    ]
                }
            ],
            state_patch_hash="PATCH-12",
            system_receipt={
                "events": [event],
                "state": [
                    {"key": "con_settings.limit", "value": 5},
                    {"key": patch, "value": "applied"},
                    {"key": status, "value": "jailed"},
                ],
            },
        )

        self.assertTrue(await bds.persist_block(block))

        changes = next(
            args[4:]
            for query, args in connection.execute_calls
            if query == sql.write_state_changes()
        )
        self.assertEqual(
            list(zip(*changes, strict=True)),
            [
                ("TX-0", 0, 0, status, '"leaving"', "transaction"),
                ("PATCH-12", 1, 0, "con_settings.limit", "5", "state_patch"),
                ("PATCH-12", 1, 1, patch, '"approved"', "state_patch"),
                # The bundle's own change is not repeated.
                ("SYSTEM_12", 2, 0, patch, '"applied"', "system"),
                ("SYSTEM_12", 2, 1, status, '"jailed"', "system"),
            ],
        )
        [events] = [rows for query, rows in connection.batches if query == sql.insert_event()]
        self.assertEqual(
            [row[1:6] for row in events], [("SYSTEM_12", 2, 0, "currency", "Transfer")]
        )

    def test_xsc001_detection_accepts_formatted_standard_surface(self):
        bds = BDS(BdsConfig())

        source = """
balances = Hash(
    default_value=0,
)
approvals = Hash(default_value=0)


@export
def change_metadata(key: str, value: Any):
    pass


@export
def transfer(
    amount: float,
    to: str,
):
    pass


@export
def approve(amount: float, to: str):
    pass


@export
def transfer_from(amount: float, to: str, main_account: str):
    pass


@export
def balance_of(address: str):
    return balances[address]
"""

        self.assertTrue(bds.is_XSC001(source))

    def test_xsc001_detection_rejects_string_only_lookalikes(self):
        bds = BDS(BdsConfig())

        source = '''
source = """
balances = Hash(default_value=0)
@export
def transfer(amount: float, to: str):
    pass
"""
'''

        self.assertFalse(bds.is_XSC001(source))

    def test_xsc001_detection_requires_exported_public_surface(self):
        bds = BDS(BdsConfig())

        source = """
balances = Hash(default_value=0)

@export
def change_metadata(key: str, value: Any):
    pass

def transfer(amount: float, to: str):
    pass

@export
def approve(amount: float, to: str):
    pass

@export
def transfer_from(amount: float, to: str, main_account: str):
    pass

@export
def balance_of(address: str):
    return balances[address]
"""

        self.assertFalse(bds.is_XSC001(source))

    def test_xsc001_detection_rejects_wrong_argument_names(self):
        bds = BDS(BdsConfig())

        source = """
balances = Hash(default_value=0)

@export
def change_metadata(key: str, value: Any):
    pass

@export
def transfer(amount: float, to: str):
    pass

@export
def approve(amount: float, to: str):
    pass

@export
def transfer_from(amount: float, recipient: str, main_account: str):
    pass

@export
def balance_of(address: str):
    return balances[address]
"""

        self.assertFalse(bds.is_XSC001(source))

    def test_xsc001_detection_rejects_invalid_source(self):
        bds = BDS(BdsConfig())

        self.assertFalse(bds.is_XSC001("def broken(:"))

    async def test_process_genesis_block_serializes_jsonb_columns(self):
        bds = BDS(BdsConfig())
        connection = _FakeConnection()
        bds.db.pool = _FakePool(connection)

        await bds.process_genesis_block(
            {
                "abci_genesis": {
                    "genesis": [
                        {
                            "key": "currency.balances:alice",
                            "value": {"nested": True, "amount": "10"},
                        },
                        {"key": "__execution_policy", "value": genesis_schedule()},
                    ]
                }
            }
        )

        tx_insert = next(
            args for query, args in connection.execute_calls if query == sql.insert_transaction()
        )
        self.assertIsInstance(tx_insert[12], str)
        self.assertEqual(
            json.loads(tx_insert[12]),
            {"status": "ok", "genesis_entries": 2},
        )
        self.assertIsInstance(tx_insert[13], str)
        self.assertEqual(json.loads(tx_insert[13]), {"kind": "genesis"})
        self.assertIsInstance(tx_insert[14], str)
        self.assertEqual(json.loads(tx_insert[14])["kind"], "genesis")

        state_values = next(
            args[8]
            for query, args in connection.execute_calls
            if query == sql.write_state_changes()
        )
        self.assertEqual(
            json.loads(state_values[0]),
            {"nested": True, "amount": "10"},
        )

    async def test_persist_transaction_serializes_jsonb_columns(self):
        bds = BDS(BdsConfig())
        connection = _FakeConnection()

        tx = BdsTransactionPayload(
            tx_index=0,
            envelope={
                "metadata": {"signature": "deadbeef"},
                "payload": {"sender": "alice"},
            },
            payload={
                "sender": "alice",
                "nonce": 1,
                "contract": "currency",
                "function": "transfer",
                "kwargs": {
                    "to": "bob",
                    "amount": "5",
                },
            },
            tx_result={
                "hash": "TX-1",
                "status": 0,
                "chi_used": 12,
                "result": {"ok": True, "amount": "5"},
                "state": [
                    {
                        "key": "currency.balances:alice",
                        "value": {"balance": "95"},
                    }
                ],
                "events": [
                    {
                        "contract": "currency",
                        "event": "Transfer",
                        "signer": "alice",
                        "caller": "alice",
                        "data_indexed": {"to": "bob"},
                        "data": {"amount": "5"},
                    },
                ],
                "rewards": {},
            },
        )

        self.assertTrue(
            await _persist_transaction_block(bds, connection, tx, datetime(2026, 1, 1, tzinfo=UTC))
        )

        tx_insert = next(
            args for query, args in connection.execute_calls if query == sql.insert_transaction()
        )
        self.assertIsInstance(tx_insert[12], str)
        self.assertEqual(
            json.loads(tx_insert[12]),
            {"ok": True, "amount": "5"},
        )
        self.assertIsInstance(tx_insert[13], str)
        self.assertEqual(json.loads(tx_insert[13])["sender"], "alice")
        self.assertIsInstance(tx_insert[14], str)
        self.assertEqual(
            json.loads(tx_insert[14])["metadata"]["signature"],
            "deadbeef",
        )

        address_upserts = [
            args
            for query, args in connection.execute_calls
            if query == sql.upsert_address_activity()
        ]
        self.assertEqual(len(address_upserts), 1)
        self.assertEqual(address_upserts[0][0], "alice")
        self.assertEqual(address_upserts[0][4], "TX-1")
        self.assertEqual(address_upserts[0][5], "currency")
        self.assertEqual(address_upserts[0][6], "transfer")

        state_values = next(
            args[8]
            for query, args in connection.execute_calls
            if query == sql.write_state_changes()
        )
        self.assertEqual(json.loads(state_values[0]), {"balance": "95"})

        event_insert = next(
            args for query, args in connection.execute_calls if query == sql.insert_event()
        )
        self.assertIsInstance(event_insert[8], str)
        self.assertEqual(json.loads(event_insert[8]), {"to": "bob"})
        self.assertIsInstance(event_insert[9], str)
        self.assertEqual(json.loads(event_insert[9]), {"amount": "5"})

    async def test_persist_block_accepts_existing_matching_block_identity(self):
        payload = BdsBlockPayload(
            block_meta={"height": 12, "hash": "BLOCK-12", "nanos": 12},
            block_time=datetime(2026, 1, 1, tzinfo=UTC),
            app_hash="APP-12",
            protocol=1,
            transactions=[],
        )
        bds = BDS(BdsConfig())
        connection = _FakeConnection(
            block_identity={"block_hash": "BLOCK-12", "app_hash": "APP-12"}
        )
        bds.db.pool = _FakePool(connection)

        self.assertTrue(await bds.persist_block(payload))
        self.assertEqual(
            connection.fetchrow_calls,
            [(sql.select_block_identity(), (12,))],
        )
        self.assertEqual(
            [query for query, _ in connection.execute_calls], [sql.lock_block_projection()]
        )

    async def test_persist_block_rejects_existing_mismatched_block_identity(self):
        payload = BdsBlockPayload(
            block_meta={"height": 12, "hash": "BLOCK-12", "nanos": 12},
            block_time=datetime(2026, 1, 1, tzinfo=UTC),
            app_hash="APP-12",
            protocol=1,
            transactions=[],
        )
        for indexed_identity in (
            {"block_hash": "BLOCK-OLD", "app_hash": "APP-12"},
            {"block_hash": "BLOCK-12", "app_hash": "APP-OLD"},
        ):
            with self.subTest(indexed_identity=indexed_identity):
                bds = BDS(BdsConfig())
                connection = _FakeConnection(block_identity=indexed_identity)
                bds.db.pool = _FakePool(connection)

                self.assertFalse(await bds.persist_block(payload))
                self.assertFalse(bds.index_ready)
                self.assertEqual(connection.fetchrow_calls, [(sql.select_block_identity(), (12,))])
                self.assertEqual(
                    [query for query, _ in connection.execute_calls], [sql.lock_block_projection()]
                )

    async def test_persist_transaction_accepts_null_rewards(self):
        bds = BDS(BdsConfig())
        connection = _FakeConnection()

        tx = BdsTransactionPayload(
            tx_index=0,
            envelope={
                "metadata": {"signature": "deadbeef"},
                "payload": {"sender": "alice"},
            },
            payload={
                "sender": "alice",
                "nonce": 1,
                "contract": "currency",
                "function": "transfer",
                "kwargs": {"to": "bob", "amount": "5"},
            },
            tx_result={
                "hash": "TX-NULL-REWARDS",
                "status": 1,
                "chi_used": 12,
                "result": "failed",
                "state": [],
                "events": [],
                "rewards": None,
            },
        )

        self.assertTrue(
            await _persist_transaction_block(bds, connection, tx, datetime(2026, 1, 1, tzinfo=UTC))
        )

        reward_queries = [
            query for query, _ in connection.execute_calls if query == sql.insert_reward()
        ]
        self.assertEqual(reward_queries, [])

    async def test_persist_transaction_indexes_structured_and_legacy_rewards(self):
        tx = BdsTransactionPayload(
            tx_index=0,
            envelope={
                "metadata": {"signature": "deadbeef"},
                "payload": {"sender": "alice"},
            },
            payload={
                "sender": "alice",
                "nonce": 1,
                "contract": "con_parent",
                "function": "run",
                "kwargs": {},
            },
            tx_result={
                "hash": "TX-REWARD-RECORDS",
                "status": 0,
                "chi_used": 25,
                "result": {"ok": True},
                "state": [],
                "events": [],
                "rewards": {"developer_reward": {"alice": "5"}},
                "reward_records": [
                    {
                        "type": "developer_reward",
                        "recipient_key": "alice",
                        "source_contract": "con_parent",
                        "value": "3.5",
                    },
                    {
                        "type": "developer_reward",
                        "recipient_key": "bob",
                        "source_contract": "con_child",
                        "value": "1.5",
                    },
                ],
            },
        )

        cases = (
            (tx, [(0, "alice", "con_parent", "3.5"), (1, "bob", "con_child", "1.5")]),
            (
                replace(tx, tx_result={**tx.tx_result, "reward_records": []}),
                [(0, "alice", None, "5")],
            ),
        )
        for transaction, expected in cases:
            with self.subTest(expected=expected):
                bds = BDS(BdsConfig())
                connection = _FakeConnection()
                self.assertTrue(
                    await _persist_transaction_block(
                        bds, connection, transaction, datetime(2026, 1, 1, tzinfo=UTC)
                    )
                )
                reward_inserts = [
                    (row[3], row[5], row[6], str(row[7]))
                    for query, row in connection.execute_calls
                    if query == sql.insert_reward()
                ]
                self.assertEqual(reward_inserts, expected)

    async def test_persist_transaction_indexes_nested_contract_deployments(
        self,
    ):
        bds = BDS(BdsConfig())
        connection = _FakeConnection()

        tx = BdsTransactionPayload(
            tx_index=0,
            envelope={
                "metadata": {"signature": "deadbeef"},
                "payload": {"sender": "alice"},
            },
            payload={
                "sender": "alice",
                "nonce": 1,
                "contract": "con_factory",
                "function": "deploy_children",
                "kwargs": {},
            },
            tx_result={
                "hash": "TX-FACTORY",
                "status": 0,
                "chi_used": 42,
                "result": {"ok": True},
                "state": [
                    {"key": "con_child_a.__source__", "value": "source-a"},
                    {
                        "key": "con_child_a.__submitted__",
                        "value": Datetime(2026, 1, 1, 12, 30, 15),
                    },
                ],
                "events": [],
                "rewards": {},
            },
        )

        self.assertTrue(
            await _persist_transaction_block(
                bds, connection, tx, datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
            )
        )

        contract_upserts = [
            args for query, args in connection.execute_calls if query == sql.upsert_contract()
        ]
        self.assertEqual(len(contract_upserts), 1)
        self.assertEqual(contract_upserts[0][0], "con_child_a")
        self.assertEqual(contract_upserts[0][4], "source-a")
        self.assertEqual(
            contract_upserts[0][3],
            datetime(2026, 1, 1, 12, 30, 15, tzinfo=UTC),
        )

    async def test_process_genesis_block_indexes_contract_source(self):
        bds = BDS(BdsConfig())
        connection = _FakeConnection()
        bds.db.pool = _FakePool(connection)

        await bds.process_genesis_block(
            {
                "abci_genesis": {
                    "genesis": [
                        {
                            "key": "con_token.__source__",
                            "value": "source-token",
                        },
                        {
                            "key": "con_token.__submitted__",
                            "value": {"__time__": [2026, 1, 2, 3, 4, 5]},
                        },
                        {"key": "__execution_policy", "value": genesis_schedule()},
                    ]
                }
            }
        )

        contract_upserts = [
            args for query, args in connection.execute_calls if query == sql.upsert_contract()
        ]
        self.assertEqual(len(contract_upserts), 1)
        self.assertEqual(contract_upserts[0][0], "con_token")
        self.assertEqual(contract_upserts[0][4], "source-token")
        self.assertEqual(
            contract_upserts[0][3],
            datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        )


if __name__ == "__main__":
    unittest.main()

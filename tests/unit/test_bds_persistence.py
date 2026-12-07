import json
import unittest
from datetime import UTC, datetime

from xian_runtime_types.time import Datetime

from xian.execution_policy import current_execution_policy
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
    def __init__(self):
        self.execute_calls: list[tuple[str, tuple[object, ...]]] = []
        self.fetchval_calls: list[tuple[str, tuple[object, ...]]] = []
        self.state_index: dict[str, tuple[int, str]] = {}

    def transaction(self):
        return _FakeTransactionContext()

    async def execute(self, query: str, *args):
        self.execute_calls.append((query, args))
        return "OK"

    async def fetchval(self, query: str, *args):
        if query == sql.select_execution_policy():
            return json.dumps(current_execution_policy())
        self.fetchval_calls.append((query, args))
        return len(self.fetchval_calls)

    async def fetchrow(self, query: str, *args):
        assert query == sql.select_block_identity()
        return None

    async def fetch(self, query: str, keys: list[str]):
        assert "FROM state" in query
        return [
            {"key": key, "last_change_id": change_id, "last_tx_hash": tx_hash}
            for key, (change_id, tx_hash) in self.state_index.items()
            if key in keys
        ]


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


class _ExistingBlockDb:
    def __init__(self, row):
        self.row = row
        self.fetchrow_calls: list[tuple[str, list[object]]] = []

    async def fetchval(self, query: str, *args):
        return json.dumps(current_execution_policy())

    async def fetchrow(self, query: str, args: list[object]):
        self.fetchrow_calls.append((query, args))
        return self.row

    def acquire(self):
        raise AssertionError("persist_block should not acquire when the height already exists")


class BdsPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_persist_block_links_patch_writes_to_previous_state(self):
        key = "con_settings.enabled"
        bds = BDS(BdsConfig())
        connection = _FakeConnection()
        connection.state_index[key] = (42, "PREVIOUS-TX")
        bds.db.pool = _FakePool(connection)
        payload = BdsBlockPayload(
            block_meta={"height": 12, "hash": "BLOCK-12", "nanos": 12},
            block_time=datetime(2026, 1, 1, tzinfo=UTC),
            app_hash="APP-12",
            state_patches=[{"changes": [{"key": key, "value": True}]}],
            state_patch_hash="PATCH-12",
        )

        self.assertTrue(await bds.persist_block(payload))

        change = next(
            args for query, args in connection.fetchval_calls if query == sql.insert_state_change()
        )
        self.assertEqual(change[4], 0)
        self.assertEqual(change[6], key)
        self.assertEqual(change[8:11], (42, "PREVIOUS-TX", "state_patch"))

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
                        {"key": "__execution_policy", "value": current_execution_policy()},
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

        state_change = connection.fetchval_calls[0][1]
        self.assertIsInstance(state_change[7], str)
        self.assertEqual(
            json.loads(state_change[7]),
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

        await bds._persist_transaction(
            connection,
            block_meta={"height": 1, "hash": "BLOCK-1", "nanos": 1},
            block_time=datetime(2026, 1, 1, tzinfo=UTC),
            current_index={},
            tx=tx,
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

        state_change = connection.fetchval_calls[0][1]
        self.assertIsInstance(state_change[7], str)
        self.assertEqual(json.loads(state_change[7]), {"balance": "95"})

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
            transactions=[],
        )
        bds = BDS(BdsConfig())
        bds.db = _ExistingBlockDb({"block_hash": "BLOCK-12", "app_hash": "APP-12"})

        self.assertTrue(await bds.persist_block(payload))
        self.assertEqual(
            bds.db.fetchrow_calls,
            [(sql.select_block_identity(), [12])],
        )

    async def test_persist_block_rejects_existing_mismatched_block_identity(self):
        payload = BdsBlockPayload(
            block_meta={"height": 12, "hash": "BLOCK-12", "nanos": 12},
            block_time=datetime(2026, 1, 1, tzinfo=UTC),
            app_hash="APP-12",
            transactions=[],
        )
        bds = BDS(BdsConfig())
        bds.db = _ExistingBlockDb({"block_hash": "BLOCK-OLD", "app_hash": "APP-OLD"})

        self.assertFalse(await bds.persist_block(payload))
        self.assertEqual(
            bds.db.fetchrow_calls,
            [(sql.select_block_identity(), [12])],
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

        await bds._persist_transaction(
            connection,
            block_meta={"height": 1, "hash": "BLOCK-1", "nanos": 1},
            block_time=datetime(2026, 1, 1, tzinfo=UTC),
            current_index={},
            tx=tx,
        )

        reward_queries = [
            query for query, _ in connection.execute_calls if query == sql.insert_reward()
        ]
        self.assertEqual(reward_queries, [])

    async def test_persist_transaction_uses_reward_records_source_contract(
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

        await bds._persist_transaction(
            connection,
            block_meta={"height": 1, "hash": "BLOCK-1", "nanos": 1},
            block_time=datetime(2026, 1, 1, tzinfo=UTC),
            current_index={},
            tx=tx,
        )

        reward_inserts = [
            args for query, args in connection.execute_calls if query == sql.insert_reward()
        ]
        self.assertEqual(len(reward_inserts), 2)
        self.assertEqual(reward_inserts[0][5], "alice")
        self.assertEqual(reward_inserts[0][6], "con_parent")
        self.assertEqual(str(reward_inserts[0][7]), "3.5")
        self.assertEqual(reward_inserts[1][5], "bob")
        self.assertEqual(reward_inserts[1][6], "con_child")
        self.assertEqual(str(reward_inserts[1][7]), "1.5")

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

        await bds._persist_transaction(
            connection,
            block_meta={"height": 7, "hash": "BLOCK-7", "nanos": 7},
            block_time=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
            current_index={},
            tx=tx,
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
                        {"key": "__execution_policy", "value": current_execution_policy()},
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

"""BDS records the protocol each block ran under and refuses old payloads and
sources before state or files change."""

import asyncio
import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from schedule_support import genesis_schedule, genesis_schedule_text
from test_execution_revision import LEGACY_POLICY, scheduled_upgrade_text
from xian_runtime_types.collections import ContractingSet

from xian.node_setup import genesis_sha256
from xian.services.bds import sql
from xian.services.bds.bds import BDS
from xian.services.bds.config import BdsConfig
from xian.services.bds.payloads import (
    SPOOL_FORMAT_VERSION,
    BdsBlockPayload,
    BdsTransactionPayload,
)


def payload(height=1, transactions=(), protocol=1):
    return BdsBlockPayload(
        block_meta={"height": height, "hash": "BLOCK", "nanos": height},
        block_time=datetime(2026, 1, 1, tzinfo=UTC),
        app_hash="APP",
        protocol=protocol,
        transactions=list(transactions),
    )


def test_spool_v4_carries_the_block_protocol():
    encoded = payload(protocol=2).to_spool_dict()
    assert SPOOL_FORMAT_VERSION == 4
    assert encoded["version"] == 4
    assert encoded["protocol"] == 2
    assert "execution_policy" not in encoded
    assert BdsBlockPayload.from_spool_dict(json.loads(json.dumps(encoded))).protocol == 2


@pytest.mark.parametrize("protocol", [None, 0, -1, True, "1", 1.0])
def test_a_payload_requires_a_protocol_id(protocol):
    with pytest.raises(ValueError, match="protocol"):
        payload(protocol=protocol)
    data = payload().to_spool_dict()
    if protocol is None:
        data.pop("protocol")
    else:
        data["protocol"] = protocol
    with pytest.raises(ValueError, match="protocol"):
        BdsBlockPayload.from_spool_dict(data)


@pytest.mark.parametrize("version", [1, 2, 3, None])
def test_spool_rejects_other_format_versions(version):
    data = payload().to_spool_dict()
    data["version"] = version
    if version == 2:
        # The v2 shape: a flat execution policy instead of the block protocol.
        data.pop("protocol")
        data["execution_policy"] = LEGACY_POLICY
    with pytest.raises(ValueError, match="spool format version"):
        BdsBlockPayload.from_spool_dict(data)


def test_compaction_preserves_all_files_if_one_is_an_old_format():
    with TemporaryDirectory() as directory:
        bds = BDS(BdsConfig(spool_dir=directory))
        bds.db.fetchval = AsyncMock(return_value=10)
        first = Path(directory) / "00000000000000000001-A.json"
        first.write_text(json.dumps(payload(1).to_spool_dict()))
        old = payload(2).to_spool_dict()
        old["version"] = 2
        old.pop("protocol")
        second = Path(directory) / "00000000000000000002-OLD.json"
        second.write_text(json.dumps(old))
        with pytest.raises(ValueError):
            asyncio.run(bds.compact_spool())
        assert first.exists() and second.exists()


def test_typed_set_spool_roundtrip_can_be_republished_without_losing_types():
    tx = BdsTransactionPayload(
        0,
        {"payload": {}},
        {},
        {"state": [{"key": "con.values", "value": ContractingSet([1, "1"])}], "result": None},
    )
    encoded = payload(transactions=[tx]).to_spool_dict()
    recovered = BdsBlockPayload.from_spool_dict(json.loads(json.dumps(encoded)))
    assert isinstance(recovered.transactions[0].tx_result["state"][0]["value"], ContractingSet)
    assert recovered.to_spool_dict() == encoded


def test_persisted_blocks_record_their_protocol():
    from test_bds_persistence import _FakeConnection, _FakePool

    bds = BDS(BdsConfig())
    connection = _FakeConnection()
    bds.db.pool = _FakePool(connection)
    assert asyncio.run(bds.persist_block(payload(12, protocol=3)))
    [inserted] = [args for query, args in connection.execute_calls if query == sql.insert_block()]
    assert inserted[0] == 12 and inserted[-1] == 3


def test_the_genesis_block_runs_under_the_genesis_protocol():
    from test_bds_persistence import _FakeConnection, _FakePool

    bds = BDS(BdsConfig())
    connection = _FakeConnection()
    bds.db.pool = _FakePool(connection)
    genesis = {
        "chain_id": "xian-test",
        "abci_genesis": {
            "hash": "AA",
            "genesis": [{"key": "__execution_policy", "value": genesis_schedule()}],
        },
    }
    bds.follow_chain_start(genesis)
    asyncio.run(bds.process_genesis_block(genesis))
    [inserted] = [args for query, args in connection.execute_calls if query == sql.insert_block()]
    assert inserted[0] == 0 and inserted[-1] == 1


def test_the_blocks_table_has_a_protocol_column():
    from xian.services.bds.snapshot import TABLE_SPECS

    assert sql.SCHEMA_VERSION == 11
    assert "protocol INTEGER NOT NULL" in sql.create_blocks()
    blocks = next(spec for spec in TABLE_SPECS if spec.name == "blocks")
    assert "protocol" in blocks.columns


def _snapshot_archive(directory, *, schema_version=sql.SCHEMA_VERSION, omit=None):
    import tarfile

    from xian.services.bds.snapshot import SNAPSHOT_FORMAT_VERSION, TABLE_SPECS

    root = Path(directory)
    metadata = {
        "snapshot_format_version": SNAPSHOT_FORMAT_VERSION,
        "schema_version": schema_version,
        "indexed": {"indexed_height": None},
        "tables": {},
    }
    for spec in TABLE_SPECS:
        rows = []
        if spec.name == "bds_meta":
            rows = [
                {
                    "key": "schema_version",
                    "value": str(schema_version),
                    "updated_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        metadata["tables"][spec.name] = {"row_count": len(rows)}
        if spec.name != omit:
            (root / f"{spec.name}.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in rows)
            )
    (root / "metadata.json").write_text(json.dumps(metadata))
    archive = root / "snapshot.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for path in root.glob("*.json*"):
            tar.add(path, arcname=path.name)
    return archive


@pytest.mark.parametrize(
    "schema_version,omit", [(sql.SCHEMA_VERSION - 1, None), (sql.SCHEMA_VERSION, "state")]
)
def test_snapshot_preflight_rejects_before_reset(schema_version, omit):
    from xian.services.bds.snapshot import import_bds_snapshot

    bds = BDS(BdsConfig())
    bds.replace_schema = AsyncMock()
    with TemporaryDirectory() as directory:
        archive = _snapshot_archive(directory, schema_version=schema_version, omit=omit)
        with pytest.raises((ValueError, FileNotFoundError)):
            asyncio.run(import_bds_snapshot(bds=bds, snapshot_path=archive, clear_spool=True))
    bds.replace_schema.assert_not_awaited()


@pytest.mark.parametrize("runtime_json", ['{"n":-0}', '{"n":1e-400}', '{"__fixed__":"1.0"}'])
def test_snapshot_rejects_noncanonical_runtime_jsonb(runtime_json):
    from xian.services.bds.snapshot import TABLE_SPECS, _validate_snapshot_value

    state = next(spec for spec in TABLE_SPECS if spec.name == "state")
    with pytest.raises((ValueError, TypeError)):
        _validate_snapshot_value(state, {"key": "con_test.amount", "value": runtime_json})


def test_snapshot_rejects_bare_negative_zero_inside_an_object_row(tmp_path):
    from xian.services.bds.snapshot import _snapshot_rows

    path = tmp_path / "state_changes.jsonl"
    path.write_text('{"new_value":{"nested":-0},"block_time":1794386400123456789}\n')
    with pytest.raises(ValueError, match="negative zero"):
        list(_snapshot_rows(path))
    path.write_text('{"new_value":{"nested":0},"block_time":1794386400123456789}\n')
    assert next(_snapshot_rows(path))["block_time"] == 1794386400123456789


def test_snapshot_export_and_import_keep_typed_jsonb_and_block_protocols():
    from hashlib import sha256

    from test_bds_snapshot import _block_row, _chain_genesis, _FakeBds, _FakeConnection
    from xian_runtime_types.encoding import decode, encode

    from xian.services.bds.snapshot import export_bds_snapshot, import_bds_snapshot

    now = datetime(2026, 1, 1, tzinfo=UTC)
    wire = encode(ContractingSet([1, "1", True, None]))
    genesis = _chain_genesis()
    rows = {
        "bds_meta": [
            {"key": "genesis_sha256", "value": genesis_sha256(genesis), "updated_at": now},
            {"key": "schema_version", "value": str(sql.SCHEMA_VERSION), "updated_at": now},
        ],
        "blocks": [_block_row(0, "GENESIS", "GENESIS", now)],
        "state": [
            {
                "key": "con.s",
                "value": wire,
                "last_change_id": 1,
                "last_tx_hash": "TX",
                "last_block_height": 0,
                "updated_at": now,
            }
        ],
    }
    status = {
        "indexed": {
            "indexed_height": 0,
            "indexed_block_hash": "GENESIS",
            "indexed_app_hash": "GENESIS",
        },
        "spool_pending_count": 0,
    }
    with TemporaryDirectory() as directory:
        path = Path(directory) / "snapshot.tar.gz"
        bds = _FakeBds(_FakeConnection(rows), status)
        asyncio.run(export_bds_snapshot(bds=bds, output_path=path, genesis=genesis))
        connection = _FakeConnection({})
        destination = _FakeBds(connection, status)
        asyncio.run(
            import_bds_snapshot(
                bds=destination,
                snapshot_path=path,
                genesis=genesis,
                expected_sha256=sha256(path.read_bytes()).hexdigest(),
            )
        )
        restored = connection.inserted["state"][0][1]
        assert restored == wire
        assert isinstance(decode(restored), ContractingSet)
        assert connection.inserted["blocks"][0][-1] == 1


def test_reindex_decodes_typed_sets_in_results_only():
    from xian_runtime_types.encoding import encode

    from xian.services.bds.reindex import BdsReindexer

    wire = encode(
        {
            "state": [{"key": "con.s", "value": ContractingSet([True, 2])}],
            "result": ContractingSet(["a"]),
        }
    )
    result = BdsReindexer._decode_tx_result_data(base64.b64encode(wire.encode()).decode())
    assert isinstance(result["result"], ContractingSet)
    assert isinstance(result["state"][0]["value"], ContractingSet)


def test_reindex_malformed_json_is_rejected_instead_of_skipping_transaction():
    from xian.services.bds.reindex import BdsReindexer

    with pytest.raises(ValueError):
        BdsReindexer._decode_tx_result_data(base64.b64encode(b"{broken").decode())


def test_reindex_rejects_a_source_without_a_schedule_before_reading_blocks():
    from xian.services.bds.reindex import BdsReindexer

    source = SimpleNamespace(
        execution_schedule=AsyncMock(side_effect=ValueError("RPC execution schedule is missing")),
        block=AsyncMock(),
    )
    indexer = BdsReindexer(bds=None, block_source=source, state_patch_manager=None)
    with pytest.raises(ValueError, match="execution schedule"):
        asyncio.run(indexer.build_payload(1))
    source.block.assert_not_awaited()


def test_reindex_takes_each_block_protocol_from_a_final_schedule():
    """A schedule read at committed height c (local cutoff 5) is final up to
    c + 5: only a later height reads it again."""
    from xian.services.bds.reindex import BdsReindexer

    source = SimpleNamespace(
        latest_height=AsyncMock(return_value=30),
        execution_schedule=AsyncMock(return_value=scheduled_upgrade_text(activation_height=40)),
    )
    indexer = BdsReindexer(bds=None, block_source=source, state_patch_manager=None)

    async def protocols(*heights):
        return [await indexer._block_protocol(height) for height in heights]

    assert asyncio.run(protocols(0, 12, 35)) == [1, 1, 1]
    assert source.execution_schedule.await_count == 1
    source.latest_height.return_value = 45
    assert asyncio.run(protocols(36, 39, 40, 50)) == [1, 1, 2, 2]
    assert source.execution_schedule.await_count == 2
    asyncio.run(protocols(51))
    assert source.execution_schedule.await_count == 3


def test_typed_state_and_result_direct_and_spool_persistence_are_identical():
    from test_bds_persistence import _FakeConnection, _FakePool
    from xian_runtime_types.encoding import decode

    value = ContractingSet([True, 2, "2", None])
    tx = BdsTransactionPayload(
        0,
        {"payload": {"kwargs": {"literal": {"__fixed__": "3"}}}},
        {
            "sender": "alice",
            "nonce": 1,
            "contract": "con_test",
            "function": "run",
            "kwargs": {"literal": {"__fixed__": "3"}},
        },
        {
            "hash": "TX",
            "status": 0,
            "chi_used": 1,
            "state": [{"key": "con.values", "value": value}],
            "result": value,
            "events": [],
            "rewards": {},
        },
    )
    recovered = BdsBlockPayload.from_spool_dict(payload(12, [tx]).to_spool_dict())
    records = []
    for transaction in [tx, recovered.transactions[0]]:
        bds = BDS(BdsConfig())
        connection = _FakeConnection()
        bds.db.pool = _FakePool(connection)
        assert asyncio.run(bds.persist_block(payload(12, [transaction])))
        records.append(connection.execute_calls)
        inserted = next(
            args for query, args in connection.execute_calls if query == sql.insert_transaction()
        )
        assert isinstance(decode(inserted[12]), ContractingSet)
        assert json.loads(inserted[13])["kwargs"]["literal"] == {"__fixed__": "3"}
        state_values = next(
            args[8]
            for query, args in connection.execute_calls
            if query == sql.write_state_changes()
        )
        assert isinstance(decode(state_values[0]), ContractingSet)
    assert records[0] == records[1]


def test_reindex_reset_rejects_a_legacy_rpc_before_storage_initialization():
    from unittest.mock import patch

    from xian.services.bds.reindex import run_bds_reindex

    source = AsyncMock()
    source.execution_schedule.side_effect = ValueError("invalid execution schedule")
    bds = AsyncMock()
    genesis = {
        "abci_genesis": {"genesis": [{"key": "__execution_policy", "value": genesis_schedule()}]}
    }
    with (
        patch("xian.services.bds.reindex.load_genesis_data", return_value=genesis),
        patch("xian.services.bds.reindex.resolve_bds_config"),
        patch("xian.services.bds.reindex.BDS", return_value=bds),
        patch("xian.services.bds.reindex.resolve_rpc_url", return_value="http://127.0.0.1:26657"),
        patch("xian.services.bds.reindex.MalachiteRpcClient", return_value=source),
        patch("xian.services.bds.reindex.Driver"),
        patch("xian.services.bds.reindex.StatePatchManager"),
        patch("xian.services.bds.reindex.resolve_state_patch_dir", return_value="/tmp/patches"),
    ):
        with pytest.raises(ValueError, match="execution schedule"):
            asyncio.run(
                run_bds_reindex(constants=SimpleNamespace(STORAGE_HOME="unused"), reset=True)
            )
    bds.initialize_storage.assert_not_awaited()
    source.close.assert_awaited_once()


def _rpc_response(value: bytes) -> dict:
    return {
        "response": {
            "code": 0,
            "height": "272",
            "info": "dict",
            "value": base64.b64encode(value).decode(),
        }
    }


def _sorted(text: str) -> bytes:
    """A schedule as dict queries encode it: keys sorted."""
    return json.dumps(json.loads(text), sort_keys=True, separators=(",", ":")).encode()


@pytest.mark.parametrize("text", [genesis_schedule_text(), scheduled_upgrade_text()])
def test_rpc_schedule_rebuilds_the_stored_text_of_the_committed_schedule_query(text):
    from xian.services.bds.reindex import MalachiteRpcClient

    # /genesis carries no abci_genesis: the schedule comes from committed state.
    client = MalachiteRpcClient("http://127.0.0.1:26657")
    client._get = AsyncMock(return_value=_rpc_response(_sorted(text)))
    assert asyncio.run(client.execution_schedule()) == text
    client._get.assert_awaited_once_with("abci_query", {"path": '"/execution_schedule"'})


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"response": {"code": 1, "value": "e30="}},
        {"response": {"code": 0, "value": ""}},
        {"response": {"code": 0, "value": "not base64!"}},
        _rpc_response(b"null"),
        _rpc_response(b"{}"),
        _rpc_response(json.dumps(LEGACY_POLICY).encode()),
        _rpc_response(_sorted(genesis_schedule_text())[:-1] + b',"extra":1}'),
    ],
)
def test_rpc_schedule_fails_closed_on_absent_invalid_or_failed_response(response):
    from xian.services.bds.reindex import MalachiteRpcClient

    client = MalachiteRpcClient("http://127.0.0.1:26657")
    client._get = AsyncMock(return_value=response)
    with pytest.raises((ValueError, TypeError)):
        asyncio.run(client.execution_schedule())


@pytest.mark.parametrize("code", [False, 0.0, 1])
def test_rpc_schedule_requires_an_integer_success_code(code):
    from xian.services.bds.reindex import MalachiteRpcClient

    client = MalachiteRpcClient("http://127.0.0.1:26657")
    response = _rpc_response(_sorted(genesis_schedule_text()))
    response["response"]["code"] = code
    client._get = AsyncMock(return_value=response)
    with pytest.raises(ValueError, match="execution schedule query failed"):
        asyncio.run(client.execution_schedule())

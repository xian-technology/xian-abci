import base64
import json
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from contracting.storage.driver import Driver
from schedule_support import genesis_schedule, genesis_schedule_text
from xian_runtime_types.encoding import decode_wire_numbers

from xian.constants import Constants
from xian.services.bds.bds import BDS
from xian.services.bds.payloads import BdsBlockPayload
from xian.services.bds.reindex import (
    BdsReindexer,
    MalachiteRpcClient,
    ReindexPlan,
    _rpc_timestamp,
    _verified_archive_height,
    read_finalized_checkpoint,
    resolve_rpc_url,
    run_bds_reindex,
)
from xian.utils.encoding import canonical_json_text, encode_transaction_bytes
from xian.utils.state_patches import StatePatchManager


def test_default_bds_rpc_uses_loopback():
    assert resolve_rpc_url() == "http://127.0.0.1:26657"


class _FakeBlockSource:
    def __init__(self, latest_height=12):
        self._latest_height = latest_height
        self.blocks = {}
        self.block_results_map = {}

    async def execution_schedule(self) -> str:
        return genesis_schedule_text()

    async def latest_height(self) -> int:
        return self._latest_height

    async def block(self, height: int) -> dict:
        return self.blocks[height]

    async def block_results(self, height: int) -> dict:
        return {
            "height": str(height),
            "app_hash": base64.b64encode(bytes(range(32))).decode(),
            **self.block_results_map[height],
        }

    async def close(self) -> None:
        return None


class _FakeBds:
    first_height = 1

    def __init__(self, indexed_height=None):
        self.indexed_height = indexed_height

    async def get_status(self, current_block_height=None):
        return {
            "indexed": {
                "indexed_height": self.indexed_height,
            }
        }

    async def persist_block(self, payload):
        return True


class _FakeStatePatchManager:
    def __init__(self, patch_hash=None, patches=None):
        self.patch_hash = patch_hash
        self.patches = patches or []

    def build_applied_patches_for_block(self, height, system_receipt=None):
        return self.patch_hash, self.patches


def _tx_b64(tx: dict) -> str:
    tx_json = canonical_json_text(tx)
    return base64.b64encode(encode_transaction_bytes(tx_json)).decode("utf-8")


def _noncanonical_tx_b64(tx: dict) -> str:
    tx_json = json.dumps(tx)
    return base64.b64encode(encode_transaction_bytes(tx_json)).decode("utf-8")


def _tx_result_b64(tx_result: dict) -> str:
    return base64.b64encode(json.dumps(tx_result, separators=(",", ":")).encode("utf-8")).decode(
        "utf-8"
    )


class BdsReindexerTests(unittest.IsolatedAsyncioTestCase):
    async def test_rebuild_preflight_rejects_an_end_below_initial_height(self):
        reindexer = BdsReindexer(
            bds=_FakeBds(),
            block_source=_FakeBlockSource(),
            state_patch_manager=_FakeStatePatchManager(),
        )
        with self.assertRaisesRegex(ValueError, "end height must be at least 8"):
            await reindexer.verify_rebuild_range(8, None, 7)

    async def test_build_plan_rejects_a_start_that_would_skip_blocks(self):
        reindexer = BdsReindexer(
            bds=_FakeBds(indexed_height=9),
            block_source=_FakeBlockSource(latest_height=12),
            state_patch_manager=_FakeStatePatchManager(),
        )

        with self.assertRaisesRegex(ValueError, "next indexed height is 10"):
            await reindexer.build_plan(start_height=12)

    async def test_build_plan_defaults_to_indexed_height_plus_one(self):
        reindexer = BdsReindexer(
            bds=_FakeBds(indexed_height=9),
            block_source=_FakeBlockSource(latest_height=12),
            state_patch_manager=_FakeStatePatchManager(),
        )

        plan = await reindexer.build_plan()

        self.assertEqual(plan.start_height, 10)
        self.assertEqual(plan.end_height, 12)
        self.assertEqual(plan.total_blocks, 3)

    async def test_caught_up_plan_requires_the_same_finalized_tip(self):
        source, local = _FakeBlockSource(9), _FakeBlockSource(9)
        for node in (source, local):
            node.blocks[9] = {
                "block_id": {"hash": "BLOCK-9"},
                "block": {"header": {"chain_id": "test", "height": "9"}},
            }
            node.block_results_map[9] = {}
        bds = _FakeBds()
        indexed = {
            "indexed_height": 9,
            "indexed_block_hash": "BLOCK-9",
            "indexed_app_hash": bytes(range(32)).hex().upper(),
        }
        bds.get_status = mock.AsyncMock(return_value={"indexed": indexed})
        reader = BdsReindexer(
            bds=bds,
            block_source=source,
            trusted_block_source=local,
            state_patch_manager=_FakeStatePatchManager(),
            chain_id="test",
        )
        self.assertEqual((await reader.build_plan()).total_blocks, 0)
        with mock.patch.object(reader, "trusted_block_source", None):
            self.assertEqual((await reader.build_plan()).total_blocks, 0)
        for node in (source, local):
            with (
                mock.patch.dict(node.blocks[9]["block_id"], hash="OTHER"),
                self.assertRaisesRegex(ValueError, "tip disagrees"),
            ):
                await reader.build_plan()
        with (
            mock.patch.dict(indexed, indexed_app_hash="OTHER"),
            self.assertRaisesRegex(ValueError, "tip disagrees"),
        ):
            await reader.build_plan()
        source._latest_height = 8
        with self.assertRaisesRegex(ValueError, "ahead"):
            await reader.build_plan()

    async def test_empty_chain_needs_no_block_zero_checkpoint(self):
        reader = BdsReindexer(
            bds=_FakeBds(indexed_height=0),
            block_source=_FakeBlockSource(latest_height=0),
            state_patch_manager=_FakeStatePatchManager(),
        )
        self.assertEqual((await reader.build_plan()).total_blocks, 0)

    async def test_build_payload_reconstructs_block_transactions(self):
        amount = {"__fixed__": "9007199254740993.000000000000000000000000000001"}
        raw_units = {"__big_int__": str(2**256 + 1)}
        escrow = {"amount": amount, "deposits": [raw_units]}
        tx = {
            "payload": {
                "sender": "alice",
                "nonce": 7,
                "contract": "currency",
                "function": "transfer",
                "kwargs": {"to": "escrow", "amount": amount},
            },
            "metadata": {"signature": "sig"},
        }
        tx_result = {
            "status": 0,
            "state": [{"key": "con_escrow.deposit", "value": escrow}],
            "events": [],
            "chi_used": 7,
            "result": {"receipts": [escrow]},
        }
        source = _FakeBlockSource()
        source.blocks[12] = {
            "block_id": {"hash": "BLOCK-12"},
            "block": {
                "header": {
                    "height": "12",
                    "time": "2026-01-01T00:00:12.123456789Z",
                    "app_hash": "APP-12",
                },
                "data": {"txs": [_tx_b64(tx)]},
            },
        }
        source.block_results_map[12] = {
            "txs_results": [
                {
                    "code": "0",
                    "gas_used": "7",
                    "data": _tx_result_b64(tx_result),
                }
            ]
        }

        reindexer = BdsReindexer(
            bds=_FakeBds(indexed_height=0),
            block_source=source,
            state_patch_manager=_FakeStatePatchManager(
                patch_hash="PATCH-12",
                patches=[{"key": "x", "value": "1", "comment": "patch"}],
            ),
        )

        payload = await reindexer.build_payload(12)

        self.assertEqual(payload.block_meta["height"], 12)
        self.assertEqual(payload.block_meta["hash"], "BLOCK-12")
        self.assertEqual(payload.app_hash, bytes(range(32)).hex().upper())
        self.assertEqual(payload.state_patch_hash, "PATCH-12")
        self.assertEqual(payload.protocol, 1)
        self.assertEqual(payload.transactions[0].payload["sender"], "alice")
        self.assertEqual(payload.transactions[0].tx_result["status"], 0)
        self.assertIn("hash", payload.transactions[0].tx_result)

        nanos = 1767225612123456789
        self.assertEqual(payload.block_meta["nanos"], nanos)
        spool = json.loads(json.dumps(payload.to_spool_dict()))
        self.assertEqual(spool["block_meta"]["nanos"], {"__big_int__": str(nanos)})
        restored = BdsBlockPayload.from_spool_dict(spool)
        self.assertEqual(restored.block_meta["nanos"], nanos)
        journal = restored.transactions[0]
        self.assertEqual(journal.payload["kwargs"]["amount"], amount)
        self.assertEqual(
            journal.tx_result["result"]["receipts"][0], journal.tx_result["state"][0]["value"]
        )
        self.assertEqual(
            journal.tx_result["state"][0]["value"]["amount"], Decimal(amount["__fixed__"])
        )
        self.assertEqual(journal.tx_result["state"][0]["value"]["deposits"], [2**256 + 1])
        self.assertEqual(restored.to_spool_dict(), spool)

    async def test_source_must_match_the_requested_chain_and_height(self):
        source = _FakeBlockSource()
        source.blocks[4] = {"block": {"header": {"height": "4", "chain_id": "other"}}}
        source.block_results_map[4] = {"height": "3"}
        reader = BdsReindexer(
            bds=_FakeBds(),
            block_source=source,
            state_patch_manager=_FakeStatePatchManager(),
            chain_id="local",
        )
        with self.assertRaisesRegex(ValueError, "wrong height"):
            await reader.build_payload(4)
        source.block_results_map[4]["height"] = "4"
        with self.assertRaisesRegex(ValueError, "different chain"):
            await reader.build_payload(4)

    async def test_checkpoint_rejects_truncated_or_boolean_rpc_heights(self):
        source = _FakeBlockSource()
        header = {"height": "1", "chain_id": "local"}
        source.blocks[1] = {"block_id": {"hash": "AB"}, "block": {"header": header}}
        source.block_results_map[1] = {"height": 1}
        await read_finalized_checkpoint(source, 1, "local")
        for field in (header, source.block_results_map[1]):
            for value in (1.9, True):
                with self.subTest(field=field, value=value), mock.patch.dict(field, height=value):
                    with self.assertRaisesRegex(ValueError, "height"):
                        await read_finalized_checkpoint(source, 1, "local")

    async def test_reindex_and_checkpoint_require_the_same_block_hash(self):
        source = _FakeBlockSource()
        source.blocks[1] = {
            "block_id": {"hash": "ab"},
            "block": {"header": {"height": 1, "time": "2026-01-01T00:00:01Z"}},
        }
        source.block_results_map[1] = {}
        reader = BdsReindexer(
            bds=_FakeBds(),
            block_source=source,
            state_patch_manager=_FakeStatePatchManager(),
        )
        self.assertEqual(
            await reader.index_block(1), await read_finalized_checkpoint(source, 1, None)
        )
        for value in (None, "", 42, False):
            with self.subTest(value=value):
                source.blocks[1]["block_id"]["hash"] = value
                with self.assertRaisesRegex(ValueError, "block hash"):
                    await reader.index_block(1)
                with self.assertRaisesRegex(ValueError, "block hash"):
                    await read_finalized_checkpoint(source, 1, None)

    async def test_reindex_rejects_invalid_receipts_before_writing(self):
        source = _FakeBlockSource()
        tx = {"payload": {"sender": "alice", "nonce": 0}, "metadata": {"signature": "sig"}}
        source.blocks[1] = {
            "block_id": {"hash": "AB"},
            "block": {
                "header": {"height": 1, "time": "2026-01-01T00:00:01Z"},
                "data": {"txs": [_tx_b64(tx)]},
            },
        }
        receipt = {"status": 1, "state": [], "chi_used": 7}
        result = {"code": "1", "gas_used": "0", "data": _tx_result_b64(receipt)}
        source.block_results_map[1] = {"txs_results": [result]}
        bds = _FakeBds()
        bds.persist_block = mock.AsyncMock(return_value=True)
        reader = BdsReindexer(
            bds=bds, block_source=source, state_patch_manager=_FakeStatePatchManager()
        )
        await reader.index_block(1)
        recorded = bds.persist_block.await_args.args[0].transactions[0].tx_result
        self.assertEqual((recorded["status"], recorded["chi_used"]), (1, 7))
        bds.persist_block.reset_mock()
        for field, value in (
            ("code", True),
            ("code", 1.5),
            ("gas_used", False),
            ("gas_used", 0.1),
            ("status", 0),
            ("status", True),
            ("chi_used", False),
            ("chi_used", -1),
        ):
            change = {field: value}
            if field in receipt:
                change = {"data": _tx_result_b64({**receipt, **change})}
            with self.subTest(field=field, value=value), mock.patch.dict(result, change):
                with self.assertRaisesRegex(ValueError, field):
                    await reader.index_block(1)
        bds.persist_block.assert_not_awaited()

    def test_trusted_receipt_comparison_does_not_round_rpc_numbers(self):
        receipt = {"code": 0, "data": "AQI=", "gas_used": "1"}
        valid = {"app_hash": base64.b64encode(bytes(32)).decode(), "txs_results": [receipt]}
        for field, value in (("code", False), ("code", 0.1), ("gas_used", 1.5), ("gas_used", True)):
            invalid = {**valid, "txs_results": [{**receipt, field: value}]}
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                BdsReindexer._verify_finalized_results(1, valid, invalid)

    def test_trusted_system_changes_keep_wire_types_and_ignore_object_order(self):
        def result(value, *, sorted_keys=False):
            change = {"value": value, "key": "policy.enabled"}
            receipt = {"state": [change], "events": []}
            text = json.dumps(receipt, sort_keys=sorted_keys)
            attribute = {"key": "data", "value": text}
            return {
                "app_hash": base64.b64encode(bytes(32)).decode(),
                "finalize_block_events": [{"type": "SystemReceipt", "attributes": [attribute]}],
            }

        one = result(1)
        BdsReindexer._verify_finalized_results(1, one, result(1, sorted_keys=True))
        for value in (True, {"__fixed__": "1"}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "system receipt"):
                BdsReindexer._verify_finalized_results(1, result(value), one)

    async def test_invalid_system_receipts_cannot_advance_index(self):
        source = _FakeBlockSource()
        source.blocks[1] = {
            "block_id": {"hash": "BLOCK-1"},
            "block": {"header": {"height": "1", "time": "2026-01-01T00:00:01Z"}},
        }
        bds = _FakeBds()
        bds.persist_block = mock.AsyncMock(return_value=True)
        reader = BdsReindexer(
            bds=bds, block_source=source, state_patch_manager=_FakeStatePatchManager()
        )

        def event(receipt, key="data"):
            attribute = {"key": key, "value": json.dumps(receipt)}
            return {"type": "SystemReceipt", "attributes": [attribute]}

        valid = {"state": [], "events": []}
        for events in (
            [event(valid), event(valid)],
            [event(valid, "other")],
            [event(None)],
            [event({"state": [], "events": {}})],
            [event({"state": {}, "events": []})],
        ):
            source.block_results_map[1] = {"finalize_block_events": events}
            with self.subTest(events=events), self.assertRaisesRegex(ValueError, "system receipt"):
                await reader.index_block(1)
        bds.persist_block.assert_not_awaited()

    async def test_build_payload_rejects_noncanonical_block_transaction(self):
        tx = {
            "payload": {
                "sender": "alice",
                "nonce": 7,
                "contract": "currency",
                "function": "transfer",
                "kwargs": {"to": "bob", "amount": 1},
            },
            "metadata": {"signature": "sig"},
        }
        tx_result = {
            "status": 0,
            "state": [{"key": "currency.balances:alice", "value": "99"}],
            "events": [],
            "chi_used": 7,
        }
        source = _FakeBlockSource()
        source.blocks[12] = {
            "block_id": {"hash": "BLOCK-12"},
            "block": {
                "header": {
                    "height": "12",
                    "time": "2026-01-01T00:00:12Z",
                    "app_hash": "APP-12",
                },
                "data": {"txs": [_noncanonical_tx_b64(tx)]},
            },
        }
        source.block_results_map[12] = {
            "txs_results": [
                {
                    "code": "0",
                    "gas_used": "7",
                    "data": _tx_result_b64(tx_result),
                }
            ]
        }
        reindexer = BdsReindexer(
            bds=_FakeBds(indexed_height=0),
            block_source=source,
            state_patch_manager=_FakeStatePatchManager(),
        )

        with self.assertRaisesRegex(ValueError, "Transaction bytes are not canonical"):
            await reindexer.build_payload(12)

    async def test_build_payload_rejects_source_hash_mismatch_against_trusted_block(self):
        source = _FakeBlockSource()
        source.blocks[12] = {
            "block_id": {"hash": "BLOCK-12"},
            "block": {
                "header": {
                    "height": "12",
                    "time": "2026-01-01T00:00:12Z",
                    "app_hash": "APP-12",
                },
                "data": {"txs": []},
            },
        }
        source.block_results_map[12] = {"txs_results": []}

        trusted = _FakeBlockSource()
        trusted.blocks[12] = {
            "block_id": {"hash": "BLOCK-999"},
            "block": {
                "header": {
                    "height": "12",
                    "time": "2026-01-01T00:00:12Z",
                    "app_hash": "APP-12",
                },
                "data": {"txs": []},
            },
        }

        reindexer = BdsReindexer(
            bds=_FakeBds(indexed_height=0),
            block_source=source,
            state_patch_manager=_FakeStatePatchManager(),
            trusted_block_source=trusted,
        )

        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            await reindexer.build_payload(12)

    async def test_build_payload_skips_non_indexable_error_results(self):
        source = _FakeBlockSource()
        source.blocks[4] = {
            "block_id": {"hash": "BLOCK-4"},
            "block": {
                "header": {
                    "height": "4",
                    "time": "2026-01-01T00:00:04Z",
                    "app_hash": "APP-4",
                },
                "data": {"txs": [base64.b64encode(b"malformed").decode()]},
            },
        }
        source.block_results_map[4] = {
            "txs_results": [
                {
                    "code": "1",
                    "gas_used": "0",
                    "data": _tx_result_b64({"error": "decode failure"}),
                }
            ]
        }

        reindexer = BdsReindexer(
            bds=_FakeBds(indexed_height=0),
            block_source=source,
            state_patch_manager=_FakeStatePatchManager(),
        )

        payload = await reindexer.build_payload(4)

        self.assertEqual(payload.transactions, [])
        result = source.block_results_map[4]["txs_results"][0]
        for change in ({"code": 0}, {"data": _tx_result_b64({})}):
            with (
                mock.patch.dict(result, change),
                self.assertRaisesRegex(ValueError, "missing execution receipt"),
            ):
                await reindexer.build_payload(4)

    async def test_the_system_receipt_of_a_block_reaches_the_index(self):
        stake = {"__fixed__": "9007199254740993.5"}
        receipt = {
            "events": [{"contract": "currency", "event": "Transfer", "data": {"amount": stake}}],
            "state": [{"key": "validators.statuses:abc", "value": "jailed"}],
        }

        empty = {"height": "12", "app_hash": base64.b64encode(b"a" * 32).decode()}

        def results(receipt):
            attribute = {"key": "data", "value": json.dumps(receipt), "index": False}
            event = {"type": "SystemReceipt", "attributes": [attribute]}
            return {**empty, "finalize_block_events": [event]}

        source = _FakeBlockSource()
        source.blocks[12] = {
            "block_id": {"hash": "BLOCK-12"},
            "block": {"header": {"height": "12", "time": "2026-01-01T00:00:12Z"}},
        }
        source.block_results_map[12] = results(receipt)
        reindexer = BdsReindexer(
            bds=_FakeBds(indexed_height=0),
            block_source=source,
            state_patch_manager=_FakeStatePatchManager(),
        )

        payload = await reindexer.build_payload(12)

        self.assertEqual(payload.system_receipt, decode_wire_numbers(receipt))
        spooled = json.loads(json.dumps(payload.to_spool_dict()))
        self.assertEqual(BdsBlockPayload.from_spool_dict(spooled), payload)

        source.block_results_map[12] = empty
        self.assertIsNone((await reindexer.build_payload(12)).system_receipt)

        changed = {**receipt, "state": [{"key": "validators.statuses:abc", "value": "active"}]}
        with self.assertRaisesRegex(ValueError, "system receipt mismatch"):
            reindexer._verify_finalized_results(12, results(receipt), results(changed))
        reindexer._verify_finalized_results(12, results(receipt), results(receipt))

    async def test_build_payload_rejects_tx_result_count_mismatch(self):
        source = _FakeBlockSource()
        source.blocks[5] = {
            "block_id": {"hash": "BLOCK-5"},
            "block": {
                "header": {
                    "height": "5",
                    "time": "2026-01-01T00:00:05Z",
                    "app_hash": "APP-5",
                },
                "data": {"txs": [_tx_b64({"payload": {}, "metadata": {}})]},
            },
        }
        source.block_results_map[5] = {"txs_results": []}

        reindexer = BdsReindexer(
            bds=_FakeBds(indexed_height=0),
            block_source=source,
            state_patch_manager=_FakeStatePatchManager(),
        )

        with self.assertRaisesRegex(ValueError, "tx/result count mismatch"):
            await reindexer.build_payload(5)

    async def test_verify_rejects_app_hash_mismatch_against_trusted_block(self):
        block = {
            "block_id": {"hash": "BLOCK-6"},
            "block": {"header": {"app_hash": "APP-SOURCE"}},
        }
        trusted = _FakeBlockSource()
        trusted.blocks[6] = {
            "block_id": {"hash": "BLOCK-6"},
            "block": {"header": {"app_hash": "APP-TRUSTED"}},
        }
        reindexer = BdsReindexer(
            bds=_FakeBds(),
            block_source=_FakeBlockSource(),
            state_patch_manager=_FakeStatePatchManager(),
            trusted_block_source=trusted,
        )

        with self.assertRaisesRegex(ValueError, "app hash mismatch"):
            await reindexer._verify_block_against_trusted_source(
                height=6,
                block_response=block,
                block_results={},
            )

    async def test_verify_checks_finalized_receipts_even_when_block_header_matches(self):
        block = {
            "block_id": {"hash": "BLOCK-6"},
            "block": {"header": {"app_hash": "PREVIOUS", "height": 6}},
        }
        trusted = _FakeBlockSource()
        trusted.blocks[6] = block
        results = {
            "height": "6",
            "app_hash": base64.b64encode(b"a" * 32).decode(),
            "txs_results": [{"code": 0, "data": "AQI="}],
        }
        trusted.block_results_map[6] = results
        reindexer = BdsReindexer(
            bds=_FakeBds(),
            block_source=_FakeBlockSource(),
            state_patch_manager=_FakeStatePatchManager(),
            trusted_block_source=trusted,
        )
        await reindexer._verify_block_against_trusted_source(
            height=6,
            block_response=block,
            block_results=results,
        )
        trusted_header = {**block["block"]["header"], "height": 6.0}
        malformed = {**block, "block": {"header": trusted_header}}
        for blocks, receipts in ((malformed, results), (block, {**results, "height": 6.5})):
            with (
                mock.patch.dict(trusted.blocks, {6: blocks}),
                mock.patch.dict(trusted.block_results_map, {6: receipts}),
                self.assertRaisesRegex(ValueError, "height"),
            ):
                await reindexer._verify_block_against_trusted_source(
                    height=6, block_response=block, block_results=results
                )
        with self.assertRaisesRegex(ValueError, "finalized app hash mismatch"):
            await reindexer._verify_block_against_trusted_source(
                height=6,
                block_response=block,
                block_results={**results, "app_hash": base64.b64encode(b"b" * 32).decode()},
            )
        for receipt in [{"code": 0, "data": "AwQ="}, {"code": 0, "data": "AQI=", "gas_used": "1"}]:
            with self.assertRaisesRegex(ValueError, "transaction receipt mismatch"):
                await reindexer._verify_block_against_trusted_source(
                    height=6,
                    block_response=block,
                    block_results={**results, "txs_results": [receipt]},
                )

    async def test_reindex_range_stops_at_first_failed_write(self):
        class _SelectiveBds(_FakeBds):
            def __init__(self):
                super().__init__(indexed_height=0)
                self.heights = []

            async def persist_block(self, payload):
                self.heights.append(payload.block_meta["height"])
                return len(self.heights) % 2 == 1

        bds = _SelectiveBds()
        reindexer = BdsReindexer(
            bds=bds,
            block_source=_FakeBlockSource(),
            state_patch_manager=_FakeStatePatchManager(),
        )

        async def _payload(height):
            return SimpleNamespace(
                block_meta={"height": height, "hash": str(height)}, app_hash="APP"
            )

        plan = ReindexPlan(latest_height=4, indexed_height=0, start_height=1, end_height=4)
        with (
            mock.patch.object(reindexer, "build_payload", side_effect=_payload),
            self.assertRaisesRegex(RuntimeError, "block 2"),
        ):
            await reindexer.reindex_range(plan)

        self.assertEqual(bds.heights, [1, 2])

    def test_extract_block_txs_handles_all_shapes(self):
        extract = BdsReindexer._extract_block_txs

        self.assertEqual(extract({"data": {"txs": ["a"]}}), ["a"])
        self.assertEqual(extract({"data": {"txs": None}}), [])
        self.assertEqual(extract({"data": ["b"]}), ["b"])
        self.assertEqual(extract({"data": 42}), [])

    def test_decode_tx_result_data_handles_empty_and_non_dict(self):
        decode = BdsReindexer._decode_tx_result_data

        self.assertIsNone(decode(None))
        self.assertIsNone(decode(""))
        non_dict = base64.b64encode(b"[1, 2]").decode("utf-8")
        self.assertIsNone(decode(non_dict))

    def test_is_indexable_tx_result_requires_consensus_fields(self):
        is_indexable = BdsReindexer._is_indexable_tx_result

        self.assertFalse(is_indexable(None))
        self.assertFalse(is_indexable({"status": 0}))
        self.assertTrue(is_indexable({"status": 0, "state": [], "chi_used": 0}))


class RpcTimestampTests(unittest.TestCase):
    def test_reads_fractions_and_offsets_as_utc_nanoseconds(self):
        whole = 1_767_225_604_000_000_000
        for text, fraction in {
            "2026-01-01T00:00:04Z": 0,
            "2026-01-01T00:00:04.123456789Z": 123_456_789,
            "2026-01-01T02:00:04.5+02:00": 500_000_000,
            "2025-12-31T22:00:04.25-02:00": 250_000_000,
        }.items():
            with self.subTest(text):
                self.assertEqual(_rpc_timestamp(text).ToNanoseconds(), whole + fraction)


class MalachiteRpcClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_heights_are_nonnegative_integers_or_decimal_strings(self):
        client = MalachiteRpcClient("http://127.0.0.1:26657")
        invalid = ((value, None) for value in (False, 0.2, -1, "-1", None))
        for value, expected in (*invalid, (0, 0), ("0", 0), ("12", 12), (12, 12)):
            sync = {"latest_block_height": value, "earliest_block_height": value}
            with mock.patch.object(client, "_get", return_value={"sync_info": sync}):
                for get in (client.latest_height, client.earliest_height):
                    with self.subTest(value=value, method=get.__name__):
                        if expected is None:
                            with self.assertRaisesRegex(ValueError, "height"):
                                await get()
                        else:
                            self.assertEqual(await get(), expected)

    async def test_native_block_reader_gets_block_and_receipts_from_one_published_page(self):
        client = MalachiteRpcClient("http://127.0.0.1:26657")
        block = {"block_id": {"hash": "aa"}, "block": {"header": {"height": "7"}}}
        receipts = {"height": "7", "txs_results": []}
        with mock.patch.object(
            client,
            "_get",
            side_effect=[{"blocks": [{**block, "block_results": receipts}]}, {"blocks": []}],
        ) as requested:
            self.assertEqual(await client.committed_block(7), (block, receipts))
            requested.assert_awaited_once_with("committed_blocks", {"after_height": "6"})
            with self.assertRaisesRegex(ValueError, "Committed block 8 is unavailable"):
                await client.committed_block(8)

    async def test_endpoints_delegate_to_get(self):
        client = MalachiteRpcClient("tcp://0.0.0.0:26657")
        self.assertEqual(client.rpc_url, "http://0.0.0.0:26657")

        calls = []

        async def _get(path, params=None):
            calls.append((path, params))
            return {"sync_info": {"latest_block_height": "12"}}

        with mock.patch.object(client, "_get", side_effect=_get):
            height = await client.latest_height()
            await client.block(3)
            await client.block_results(4)

        self.assertEqual(height, 12)
        self.assertEqual(
            calls,
            [
                ("status", None),
                ("block", {"height": "3"}),
                ("block_results", {"height": "4"}),
            ],
        )

    async def test_close_shuts_down_session_once(self):
        client = MalachiteRpcClient("http://127.0.0.1:26657")
        session = mock.AsyncMock()
        client._session = session

        await client.close()
        await client.close()

        session.close.assert_awaited_once()
        self.assertIsNone(client._session)


class RunBdsReindexTests(unittest.IsolatedAsyncioTestCase):
    def _constants(self):
        return SimpleNamespace(STORAGE_HOME="/tmp/xian-test-storage")

    async def test_archive_must_agree_with_the_local_finalized_checkpoint(self):
        local, archive = (_FakeBlockSource(12) for _ in range(2))
        for source in (local, archive):
            source.blocks[12] = {
                "block_id": {"hash": "BLOCK-12"},
                "block": {"header": {"height": "12", "chain_id": "test-chain"}},
            }
            source.block_results_map[12] = {}
        archive.block_results_map[12]["app_hash"] = base64.b64encode(bytes(32)).decode()
        with self.assertRaisesRegex(ValueError, "archive disagrees with local block 12"):
            await _verified_archive_height(archive, local, chain_id="test-chain", initial_height=1)

    async def test_trusted_archive_checks_shared_checkpoint_and_reads_pruned_history(self):
        chain_id = "test-chain"
        archive = _FakeBlockSource(latest_height=13)
        local = _FakeBlockSource(latest_height=12)
        for height in (1, 2, 12):
            archive.blocks[height] = {
                "block_id": {"hash": f"BLOCK-{height}"},
                "block": {
                    "header": {
                        "chain_id": chain_id,
                        "height": str(height),
                        "app_hash": "PREVIOUS",
                        "time": "2026-01-01T00:00:00Z",
                    },
                    "data": {"txs": []},
                },
            }
            archive.block_results_map[height] = {"txs_results": []}
        local.blocks[12] = archive.blocks[12]
        local.block_results_map[12] = archive.block_results_map[12]
        local.block = mock.AsyncMock(wraps=local.block)
        archive.block = mock.AsyncMock(wraps=archive.block)
        bds = mock.AsyncMock(spec=BDS)
        bds.first_height = 1
        bds.get_status.return_value = {"indexed": {"indexed_height": 0}}
        bds.initialize_storage.side_effect = lambda *args, **kwargs: self.assertEqual(
            [call.args[0] for call in archive.block.await_args_list], [12, 1, 2]
        )
        genesis = {
            "chain_id": chain_id,
            "abci_genesis": {
                "genesis": [{"key": "__execution_policy", "value": genesis_schedule()}]
            },
        }
        home = Path(self.enterContext(TemporaryDirectory()))
        constants = Constants(home)
        constants.XIAN_CONFIG.parent.mkdir()
        constants.XIAN_CONFIG.write_text('[bds]\nrpc_url = "http://node:30123"\n', encoding="utf-8")
        with (
            mock.patch("xian.services.bds.reindex.load_genesis_data", return_value=genesis),
            mock.patch("xian.services.bds.reindex.BDS", return_value=bds),
            mock.patch("xian.services.bds.reindex.Driver"),
            mock.patch("xian.services.bds.reindex.StatePatchManager") as patch_manager,
            mock.patch("xian.services.bds.reindex.resolve_state_patch_dir"),
            mock.patch(
                "xian.services.bds.reindex.MalachiteRpcClient", side_effect=[archive, local]
            ) as rpc_client,
        ):
            patch_manager.return_value.build_applied_patches_for_block.return_value = (None, [])
            result = await run_bds_reindex(
                constants=constants,
                trusted_archive_rpc_url="http://archive:26657",
                end_height=2,
                reset=True,
            )

        self.assertEqual(
            rpc_client.call_args_list,
            [mock.call("http://archive:26657"), mock.call("http://node:30123")],
        )
        local.block.assert_awaited_once_with(12)
        self.assertEqual(result.latest_height, 12)
        self.assertEqual(
            [call.args[0].block_meta["height"] for call in bds.persist_block.await_args_list],
            [1, 2],
        )

    async def test_reindexes_an_applied_chain_bound_state_patch(self):
        chain_id = "test-chain"
        height = 12
        patch_id = "test-patch"
        change = {"key": "test_contract.value", "value": "patched", "comment": ""}
        directory = Path(self.enterContext(TemporaryDirectory()))
        patch_file = directory / "patch.json"
        patch_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "patch_id": patch_id,
                    "chain_id": chain_id,
                    "activation_height": height,
                    "changes": [change],
                }
            ),
            encoding="utf-8",
        )
        constants = SimpleNamespace(STORAGE_HOME=directory / "storage")
        with Driver(vm_profile="xian_vm_v2", storage_home=constants.STORAGE_HOME) as driver:
            manager = StatePatchManager(driver, chain_id=chain_id)
            manager.load_patches(patch_file)
            driver.set_var("governance", "scheduled_patches", [height, patch_id], True)
            for field, value in {
                "status": "approved",
                "proposal_id": 7,
                "bundle_hash": manager.local_bundles[patch_id].bundle_hash,
                "activation_height": height,
            }.items():
                driver.set_var("governance", "patches", [patch_id, field], value)
            patch_hash, applied_patches = manager.apply_patches_for_block(height, 1)
            driver.commit()

        source = _FakeBlockSource(latest_height=height)
        source.blocks[height] = {
            "block_id": {"hash": "BLOCK-12"},
            "block": {
                "header": {
                    "height": str(height),
                    "chain_id": chain_id,
                    "time": "2026-01-01T00:00:12Z",
                },
                "data": {"txs": []},
            },
        }
        source.block_results_map[height] = {"txs_results": []}
        genesis = {
            "chain_id": chain_id,
            "abci_genesis": {
                "genesis": [{"key": "__execution_policy", "value": genesis_schedule()}]
            },
        }
        bds = mock.AsyncMock(spec=BDS)
        bds.first_height = 1
        bds.get_status.return_value = {"indexed": {"indexed_height": height - 1}}
        with (
            mock.patch("xian.services.bds.reindex.load_genesis_data", return_value=genesis),
            mock.patch("xian.services.bds.reindex.resolve_bds_config"),
            mock.patch("xian.services.bds.reindex.BDS", return_value=bds),
            mock.patch(
                "xian.services.bds.reindex.resolve_state_patch_dir", return_value=patch_file
            ),
            mock.patch(
                "xian.services.bds.reindex.resolve_rpc_url", return_value="http://localhost"
            ),
            mock.patch("xian.services.bds.reindex.MalachiteRpcClient", return_value=source),
        ):
            await run_bds_reindex(constants=constants)

        bds.persist_block.assert_awaited_once()
        payload = bds.persist_block.await_args.args[0]
        self.assertEqual(payload.state_patch_hash, patch_hash)
        self.assertEqual(payload.state_patches, applied_patches)

    async def test_returns_early_when_caught_up(self):
        bds = mock.AsyncMock()
        block_source = mock.AsyncMock()
        block_source.rpc_url = "http://127.0.0.1:26657"
        block_source.execution_schedule.return_value = genesis_schedule_text()
        plan = ReindexPlan(
            latest_height=10,
            indexed_height=10,
            start_height=11,
            end_height=10,
        )
        reindexer = mock.AsyncMock()
        reindexer.build_plan.return_value = plan

        with (
            mock.patch(
                "xian.services.bds.reindex.load_genesis_data",
                return_value={
                    "abci_genesis": {
                        "genesis": [{"key": "__execution_policy", "value": genesis_schedule()}]
                    }
                },
            ),
            mock.patch("xian.services.bds.reindex.resolve_bds_config"),
            mock.patch("xian.services.bds.reindex.BDS", return_value=bds),
            mock.patch("xian.services.bds.reindex.Driver"),
            mock.patch("xian.services.bds.reindex.StatePatchManager"),
            mock.patch(
                "xian.services.bds.reindex.resolve_state_patch_dir",
                return_value="/tmp/patches",
            ),
            mock.patch(
                "xian.services.bds.reindex.resolve_rpc_url",
                return_value="http://127.0.0.1:26657",
            ),
            mock.patch(
                "xian.services.bds.reindex.MalachiteRpcClient",
                return_value=block_source,
            ) as client_cls,
            mock.patch(
                "xian.services.bds.reindex.BdsReindexer",
                return_value=reindexer,
            ) as reindexer_cls,
        ):
            result = await run_bds_reindex(constants=self._constants())

        self.assertIs(result, plan)
        # Source and trusted URL are identical, so only one client exists and
        # no trusted source is wired up.
        client_cls.assert_called_once()
        self.assertIsNone(reindexer_cls.call_args.kwargs["trusted_block_source"])
        reindexer.reindex_range.assert_not_awaited()
        block_source.close.assert_awaited_once()
        bds.close.assert_awaited_once()

    async def test_reindexes_with_trusted_source_for_remote_rpc(self):
        bds = mock.AsyncMock()
        source_client = mock.AsyncMock()
        source_client.rpc_url = "http://remote:26657"
        source_client.execution_schedule.return_value = genesis_schedule_text()
        trusted_client = mock.AsyncMock()
        trusted_client.rpc_url = "http://127.0.0.1:26657"
        trusted_client.execution_schedule.return_value = genesis_schedule_text()
        plan = ReindexPlan(
            latest_height=10,
            indexed_height=2,
            start_height=3,
            end_height=10,
        )
        reindexer = mock.AsyncMock()
        reindexer.build_plan.return_value = plan

        with (
            mock.patch(
                "xian.services.bds.reindex.load_genesis_data",
                return_value={
                    "abci_genesis": {
                        "genesis": [{"key": "__execution_policy", "value": genesis_schedule()}]
                    }
                },
            ),
            mock.patch("xian.services.bds.reindex.resolve_bds_config"),
            mock.patch("xian.services.bds.reindex.BDS", return_value=bds),
            mock.patch("xian.services.bds.reindex.Driver"),
            mock.patch("xian.services.bds.reindex.StatePatchManager"),
            mock.patch(
                "xian.services.bds.reindex.resolve_state_patch_dir",
                return_value="/tmp/patches",
            ),
            mock.patch(
                "xian.services.bds.reindex.resolve_rpc_url",
                side_effect=["http://remote:26657", "http://127.0.0.1:26657"],
            ),
            mock.patch(
                "xian.services.bds.reindex.MalachiteRpcClient",
                side_effect=[source_client, trusted_client],
            ),
            mock.patch(
                "xian.services.bds.reindex.BdsReindexer",
                return_value=reindexer,
            ) as reindexer_cls,
        ):
            result = await run_bds_reindex(
                constants=self._constants(),
                rpc_url="http://remote:26657",
            )

        self.assertIs(result, plan)
        self.assertIs(
            reindexer_cls.call_args.kwargs["trusted_block_source"],
            trusted_client,
        )
        reindexer.reindex_range.assert_awaited_once_with(plan)
        source_client.close.assert_awaited_once()
        trusted_client.close.assert_awaited_once()
        bds.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()

import logging
import unittest
from unittest.mock import AsyncMock, patch

import pytest
from receipt_fixture import receipt_response
from xian_runtime_types.decimal import ContractingDecimal

from abci.malachite.v1.types_pb2 import (
    RequestFinalizeBlock,
    RequestQuery,
)
from xian.perf import PerfTracker
from xian.xian_abci import Xian

logging.disable(logging.CRITICAL)


def per_tx(process_tx):
    """A ``process_block`` stand-in that processes each transaction alone."""
    return lambda txs, raw_txs, **kwargs: [receipt_response(process_tx(tx)) for tx in txs]


@pytest.mark.usefixtures("node_fixture")
class TestFinalizeBlock(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = await Xian.create(constants=self.constants)
        self.addCleanup(self.app.client.close)
        self.addAsyncCleanup(self.app.close)
        self.app.current_block_meta = {"height": 0, "nanos": 0}

    async def test_block_metrics_include_system_work_and_rejections(self):
        self.app.profiler = PerfTracker(
            output_path=self.constants.STORAGE_HOME / "block-profile.json",
            node_name="test",
            chain_id=self.app.chain_id,
            execution_mode="xian_vm_v2",
        )
        with patch("xian.methods.finalize_block.logger") as log:
            response = await self.app._finalize_block(
                RequestFinalizeBlock(height=1, txs=[b"invalid"])
            )
        counts = {
            entry.kwargs["stage"]: entry.kwargs["rejected_tx_count"]
            for entry in log.bind.call_args_list
            if "rejected_tx_count" in entry.kwargs
        }
        self.assertEqual(counts, {"finalize_decode": 1, "finalize_complete": 1})
        self.assertNotEqual(response.tx_results[0].code, 0)
        block = self.app.profiler.blocks[-1]
        self.assertEqual(block.metadata["decoded_tx_count"], 0)
        self.assertEqual(block.metadata["error_tx_count"], 1)
        self.assertEqual(block.metadata["finalized_tx_result_count"], 1)
        for stage in (
            "evidence",
            "time_checkpoints",
            "stake_time_anchor",
            "decode",
            "tx_loop",
            "penalty_batch",
            "epoch_rebalance",
            "commit_prepare",
            "state_root",
        ):
            self.assertEqual(block.metrics[f"finalize_{stage}"].count, 1)

    async def test_finalize_block_emits_standard_contract_events(self):
        tx_result = {
            "hash": "ABC123",
            "status": 0,
            "state": [
                {"key": "currency.balances:alice", "value": "99"},
            ],
            "events": [
                {
                    "event": "Transfer",
                    "contract": "currency",
                    "signer": "alice",
                    "caller": "alice",
                    "data_indexed": {"to": "bob"},
                    "data": {"amount": "10"},
                }
            ],
        }

        with (
            patch(
                "xian.methods.batch_admission.decode_and_validate_transaction_static_bytes",
                return_value={
                    "payload": {
                        "sender": "alice",
                        "nonce": 0,
                        "chi_supplied": 100,
                        "contract": "currency",
                        "function": "transfer",
                    }
                },
            ),
            patch.object(
                self.app.tx_processor,
                "process_block",
                side_effect=per_tx(lambda tx: tx_result),
            ),
        ):
            response = await self.app._finalize_block(RequestFinalizeBlock(txs=[b"dummy"]))

        tx_events = response.tx_results[0].events
        self.assertEqual([event.type for event in tx_events], ["StateChange", "Transfer"])
        self.assertEqual(
            [[(a.key, a.value, a.index) for a in event.attributes] for event in tx_events],
            [
                [("currency_balances__alice", "99", False)],
                [
                    ("contract", "currency", True),
                    ("signer", "alice", True),
                    ("caller", "alice", True),
                    ("to", "bob", True),
                    ("amount", "10", False),
                ],
            ],
        )

    async def test_finalize_block_formats_decimal_event_values_plainly(self):
        tx_result = {
            "hash": "ABC123",
            "status": 0,
            "state": [],
            "events": [
                {
                    "event": "Transfer",
                    "contract": "currency",
                    "signer": "alice",
                    "caller": "alice",
                    "data_indexed": {"to": "bob"},
                    "data": {"amount": ContractingDecimal("5000")},
                }
            ],
        }

        with (
            patch(
                "xian.methods.batch_admission.decode_and_validate_transaction_static_bytes",
                return_value={
                    "payload": {
                        "sender": "alice",
                        "nonce": 0,
                        "chi_supplied": 100,
                        "contract": "currency",
                        "function": "transfer",
                    }
                },
            ),
            patch.object(
                self.app.tx_processor,
                "process_block",
                side_effect=per_tx(lambda tx: tx_result),
            ),
        ):
            response = await self.app._finalize_block(RequestFinalizeBlock(txs=[b"dummy"]))

        transfer_event = response.tx_results[0].events[0]
        attrs = {attr.key: attr.value for attr in transfer_event.attributes}
        self.assertEqual(attrs["amount"], "5000")

    async def test_finalize_stages_writes_and_releases_lock_before_commit(self):
        tx = {
            "payload": {
                "sender": "alice",
                "nonce": 0,
                "contract": "currency",
                "function": "transfer",
                "chi_supplied": 100,
                "kwargs": {},
            }
        }
        tx_result = {
            "hash": "ABC123",
            "status": 0,
            "state": [
                {"key": "currency.balances:alice", "value": 99},
            ],
            "events": [],
        }

        def process_tx(*args, **kwargs):
            del args, kwargs
            self.app.client.raw_driver.apply_writes({"currency.balances:alice": 99})
            return tx_result

        with (
            patch(
                "xian.methods.batch_admission.decode_and_validate_transaction_static_bytes",
                return_value=tx,
            ),
            patch.object(
                self.app.tx_processor,
                "process_block",
                side_effect=per_tx(process_tx),
            ),
        ):
            await self.app._finalize_block(RequestFinalizeBlock(txs=[b"dummy"]))

        self.assertFalse(self.app._state_transition_lock.locked())
        self.assertEqual(self.app.client.raw_driver.pending_items(), [])
        self.assertTrue(self.app._block_session.has_pending)
        self.assertIsNone(self.app.nonce_storage.get_nonce("alice"))
        self.assertIsNone(self.app.client.raw_driver.get("currency.balances:alice"))

        await self.app.commit()

        self.assertFalse(self.app._block_session.has_pending)
        self.assertEqual(self.app.nonce_storage.get_nonce("alice"), 0)
        self.assertEqual(
            self.app.client.raw_driver.get("currency.balances:alice"),
            99,
        )

    async def test_finalize_block_halts_when_processor_returns_no_receipt(self):
        # Deterministic failures become receipts inside the processor. A
        # missing receipt or hash is a broken invariant, never a free tx.
        tx = {
            "payload": {
                "sender": "alice",
                "nonce": 1,
                "contract": "currency",
                "function": "transfer",
                "chi_supplied": 100,
            },
            "metadata": {"signature": "sig"},
        }
        no_hash = {"status": 0, "state": [], "events": [], "chi_used": 1, "result": "ok"}
        for result in (
            receipt_response(None),
            receipt_response(no_hash),
            {"tx_result": no_hash | {"hash": "ABC123"}},
        ):
            with self.subTest(result=result):
                with (
                    patch(
                        "xian.methods.batch_admission.decode_and_validate_transaction_static_bytes",
                        return_value=dict(tx),
                    ),
                    patch.object(
                        self.app.tx_processor,
                        "process_block",
                        return_value=[result],
                    ),
                ):
                    with self.assertRaisesRegex(RuntimeError, "no receipt"):
                        await self.app._finalize_block(RequestFinalizeBlock(txs=[b"dummy"]))
                self.assertIsNone(self.app.nonce_storage.get_nonce("alice"))
                self.assertFalse(self.app._block_session.has_pending)
                self.app.client.raw_driver.flush_cache()

    async def test_finalize_block_app_hash_commits_state_writes(self):
        base_result = {
            "hash": "SAME_TX_HASH",
            "status": 0,
            "state": [{"key": "currency.balances:alice", "value": "99"}],
            "events": [],
            "chi_used": 1,
            "result": "ok",
        }
        changed_result = {
            **base_result,
            "state": [{"key": "currency.balances:alice", "value": "98"}],
        }

        def process_result(tx_result):
            for state_write in tx_result["state"]:
                self.app.client.raw_driver.set(
                    state_write["key"],
                    state_write["value"],
                )
            return tx_result

        async def finalize_with(tx_result):
            with (
                patch(
                    "xian.methods.batch_admission.decode_and_validate_transaction_static_bytes",
                    return_value={
                        "payload": {
                            "sender": "alice",
                            "nonce": 1,
                            "contract": "currency",
                            "function": "transfer",
                            "chi_supplied": 100,
                        },
                        "metadata": {"signature": "sig"},
                    },
                ),
                patch.object(
                    self.app.tx_processor,
                    "process_block",
                    side_effect=per_tx(lambda tx: process_result(tx_result)),
                ),
            ):
                response = await self.app._finalize_block(RequestFinalizeBlock(txs=[b"dummy"]))
            # Compare identical parents and nonces so only the writes can
            # account for a changed state root.
            self.app._discard_pending_commit_driver_state()
            return response.app_hash

        first_hash = await finalize_with(base_result)
        self.assertEqual(first_hash, await finalize_with(base_result))
        second_hash = await finalize_with(changed_result)

        self.assertNotEqual(first_hash, second_hash)

    async def test_query_reads_committed_state_between_finalize_and_commit(self):
        tx_result = {
            "hash": "ABC123",
            "status": 0,
            "state": [{"key": "currency.balances:alice", "value": "99"}],
            "events": [],
            "chi_used": 1,
            "result": "ok",
        }

        def process_result():
            for state_write in tx_result["state"]:
                self.app.client.raw_driver.set(
                    state_write["key"],
                    state_write["value"],
                )
            return tx_result

        with (
            patch(
                "xian.methods.batch_admission.decode_and_validate_transaction_static_bytes",
                return_value={
                    "payload": {
                        "sender": "alice",
                        "nonce": 1,
                        "contract": "currency",
                        "function": "transfer",
                        "chi_supplied": 100,
                    },
                    "metadata": {"signature": "sig"},
                },
            ),
            patch.object(
                self.app.tx_processor,
                "process_block",
                side_effect=per_tx(lambda tx: process_result()),
            ),
        ):
            await self.app._finalize_block(RequestFinalizeBlock(txs=[b"dummy"], height=7))

        pre_commit_response = await self.app.query(
            RequestQuery(path="/get/currency.balances:alice")
        )
        self.assertEqual(pre_commit_response.value, b"")
        self.assertEqual(pre_commit_response.height, 0)

        await self.app.commit()
        query_response = await self.app.query(RequestQuery(path="/get/currency.balances:alice"))

        self.assertEqual(query_response.value, b"99")
        self.assertEqual(query_response.height, 7)

    async def test_finalize_block_returns_receipt_without_contacting_bds(self):
        tx_result = {
            "hash": "ABC123",
            "status": 0,
            "state": [],
            "events": [],
            "chi_used": 1,
            "result": "ok",
        }
        self.app.bds_enabled = True
        self.app.bds = type(
            "FakeBDS",
            (),
            {
                "enqueue_block": AsyncMock(side_effect=RuntimeError("bds down")),
                "close": AsyncMock(),
            },
        )()

        with (
            patch(
                "xian.methods.batch_admission.decode_and_validate_transaction_static_bytes",
                return_value={
                    "payload": {
                        "sender": "alice",
                        "nonce": 1,
                        "contract": "currency",
                        "function": "transfer",
                        "chi_supplied": 100,
                    },
                    "metadata": {"signature": "sig"},
                },
            ),
            patch.object(
                self.app.tx_processor,
                "process_block",
                side_effect=per_tx(lambda tx: tx_result),
            ),
        ):
            response = await self.app._finalize_block(RequestFinalizeBlock(txs=[b"dummy"]))

        self.assertEqual(len(response.tx_results), 1)
        self.assertEqual(response.tx_results[0].code, self.constants.OkCode)
        # gas fields enter the execution result hash; chi is reported in data.
        self.assertEqual(response.tx_results[0].gas_used, 0)
        self.assertEqual(response.tx_results[0].gas_wanted, 0)
        self.app.bds.enqueue_block.assert_not_called()

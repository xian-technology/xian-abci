"""Parity of the ordered block and proposal loops with the original Python path."""

import asyncio
import random
from unittest.mock import patch

import admission_reference
import pytest
import xian_vm_core

from abci.malachite.v1.types_pb2 import RequestPrepareProposal, RequestProcessProposal
from xian.account_registry import COMPACT_PREFIX
from xian.exceptions import TransactionException
from xian.fee_policy import TxFeePolicy
from xian.methods.batch_admission import admit_decided
from xian.methods.prepare_proposal import prepare_proposal
from xian.methods.process_proposal import process_proposal
from xian.xian_abci import Xian


def test_native_admission_fault_cannot_become_an_empty_block(node_fixture, node_constants):
    app = Xian(constants=node_constants)
    try:
        with patch.object(xian_vm_core, "select_proposal", side_effect=RuntimeError("selection")):
            with pytest.raises(RuntimeError, match="selection"):
                asyncio.run(prepare_proposal(app, RequestPrepareProposal()))
        with patch.object(xian_vm_core, "admit_batch", side_effect=RuntimeError("admission")):
            with pytest.raises(RuntimeError, match="admission"):
                asyncio.run(process_proposal(app, RequestProcessProposal()))
            with pytest.raises(RuntimeError, match="admission"):
                admit_decided(app, [], pytest.fail)
    finally:
        asyncio.run(app.close())
        app.client.close()


class Batch:
    refusal = TransactionException

    def __init__(self, txs, *, metered=True):
        self.txs = txs
        self.trace = []
        self.policy = (
            TxFeePolicy.paid_metered(max_tx_chi=100, max_block_chi=240)
            if metered
            else TxFeePolicy.system_unmetered()
        )
        self.chi_limit = self.policy.max_block_chi

    def decode(self, raw, remaining):
        self.trace.append(("decode", raw, remaining))
        if raw == b"invalid":
            raise TransactionException("invalid transaction")
        if raw == b"fault":
            raise RuntimeError("unavailable parent")
        payload = self.txs[raw]
        if remaining is not None and payload["chi_supplied"] > remaining:
            return None
        return {"payload": payload}

    def cost(self, tx, size):
        self.policy.validate_tx(tx, wire_bytes=size)
        return self.policy.tx_chi_supplied(tx)

    def validate_total(self, total):
        self.trace.append(("total", total))
        self.policy.validate_block_total(total)

    def get_nonce(self, sender):
        self.trace.append(("get", sender))
        if sender == "fault":
            raise RuntimeError("unavailable nonce")
        return {"a": 2, "b": None, "c": 2**64 - 2}[sender]

    def accept(self, tx):
        self.trace.append(("accept", tx["payload"]))

    def error(self, raw, tx, exc):
        self.trace.append(("error", raw, tx, type(exc), str(exc)))

    def success(self, raw, tx):
        self.trace.append(("success", raw, tx))


def _methods():
    return (
        (admission_reference.select_proposal, xian_vm_core.select_proposal),
        (admission_reference.admit_batch, xian_vm_core.admit_batch),
    )


def _observe(method, batch, raws, budget, stop):
    if budget is not None:
        selected, counts = method(raws, batch, budget, COMPACT_PREFIX)
        result = (selected, list(counts.items()))
    else:
        result = method(raws, batch, batch.error, None if stop else batch.success)
    return result, batch.trace


@pytest.mark.parametrize("metered", [True, False])
def test_ordered_admission_matches_legacy_including_skips_and_parent_reads(metered):
    select, admit = _methods()
    rng = random.Random(331)
    for _ in range(100):
        txs = {}
        for i in range(32):
            raw = (COMPACT_PREFIX if rng.randrange(3) else b"text") + bytes([i])
            txs[raw] = dict(
                sender=rng.choice(("a", "a", "a", "b", "c")),
                nonce=rng.choice((0, 1, 2, 3, 5, 6, 1024, 1026, 1027, 2050, 2**64 - 1)),
                chi_supplied=rng.choice((1, 19, 50, 80, 100, 101)),
            )
        raws = [*txs, b"invalid", b"fault"]
        rng.shuffle(raws)
        for methods, budget, stop in (
            (select, rng.choice((-1, 0, 4, 52, 200)), False),
            (admit, None, True),
            (admit, None, False),
        ):
            inputs = raws if budget is not None or stop else [r for r in raws if r != b"fault"]
            before, after = [
                _observe(fn, Batch(txs, metered=metered), inputs, budget, stop) for fn in methods
            ]
            assert after == before


def test_read_fault_never_becomes_a_receipt():
    select, admit = _methods()
    txs = {b"tx": dict(sender="fault", nonce=1, chi_supplied=100)}
    for fn in admit:
        for raw in [b"tx", b"fault"]:
            batch = Batch(txs)
            with pytest.raises(RuntimeError, match="unavailable"):
                fn([raw], batch, batch.error, batch.success)
            assert not any(e[0] == "error" for e in batch.trace)
    for fn in select:
        with pytest.raises(RuntimeError, match="unavailable nonce"):
            fn([b"tx"], Batch(txs), 10, COMPACT_PREFIX)


def test_selection_rechecks_actual_cost_and_survives_refused_nonce_read():
    # A legacy decoder may omit the early budget filter. Admission must
    # still enforce the cap without consuming the nonce of a skipped tx.
    class Unfiltered(Batch):
        def decode(self, raw, remaining):
            return super().decode(raw, None)

        def get_nonce(self, sender):
            if sender == "refused":
                raise TransactionException("unusable nonce")
            return super().get_nonce(sender)

    txs = {
        b"a": dict(sender="a", nonce=3, chi_supplied=100),
        b"b": dict(sender="a", nonce=4, chi_supplied=100),
        b"c": dict(sender="a", nonce=5, chi_supplied=41),
        b"d": dict(sender="refused", nonce=1, chi_supplied=1),
        b"e": dict(sender="a", nonce=5, chi_supplied=40),
        b"f": dict(sender="b", nonce=0, chi_supplied=1),
    }
    methods, _ = _methods()
    for select in methods:
        batch = Unfiltered(txs)
        selected, counts = select(list(txs), batch, 4, COMPACT_PREFIX)
        assert selected == [b"a", b"b", b"e"]
        assert counts == {"included_txs": 3, "skipped_over_block_chi": 1, "skipped_nonce": 1}
        assert ("decode", b"f", None) not in batch.trace


def test_cancellation_never_becomes_a_skip_or_receipt():
    class Cancelled(Batch):
        def decode(self, raw, remaining):
            raise asyncio.CancelledError

    select, admit = _methods()
    for method, budget, stop in (
        (select, 10, False),
        (admit, None, True),
        (admit, None, False),
    ):
        for implementation in method:
            batch = Cancelled({})
            with pytest.raises(asyncio.CancelledError):
                _observe(implementation, batch, [b"tx"], budget, stop)
            assert not batch.trace

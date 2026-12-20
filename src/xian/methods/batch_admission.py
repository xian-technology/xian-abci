"""One live admission context per candidate proposal or decided block."""

import xian_vm_core

from xian.account_registry import registry_for_app
from xian.exceptions import TransactionException
from xian.nonce import BlockNonceTracker
from xian.utils.tx import decode_and_validate_transaction_static_bytes


class BatchAdmission:
    """Only static wire facts may survive a batch via the admission cache."""

    refusal = TransactionException

    def __init__(self, app, *, preparing=False):
        self._app = app
        self._registry = registry_for_app(app)
        self._max_bytes = app.max_tx_bytes if preparing else None
        self.get_nonce = app.nonce_storage.get_nonce
        self.accept = self._registry.accept
        self._fees = app.tx_fee_policy
        self.validate_total = self._fees.validate_block_total
        self.chi_limit = self._fees.max_block_chi if self._fees.meter_execution else None

    def decode(self, raw, remaining):
        return decode_and_validate_transaction_static_bytes(
            raw,
            chain_id=self._app.chain_id,
            max_raw_tx_bytes=self._max_bytes,
            admission_cache=self._app.transaction_admission_cache,
            account_registry=self._registry,
            proposal_chi_remaining=remaining,
        )

    def cost(self, tx, size):
        self._fees.validate_tx(tx, wire_bytes=size)
        return self._fees.tx_chi_supplied(tx)


def _admit_batch_python(raws, batch, on_error, on_success):
    """Compatibility path for VM builds before native batch admission."""
    tracker = BlockNonceTracker(batch.get_nonce)
    block_chi = 0
    refused = batch.refusal if on_success is not None else Exception
    for raw in raws:
        tx = None
        try:
            tx = batch.decode(raw, None)
            total = block_chi + batch.cost(tx, len(raw))
            batch.validate_total(total)
            tracker.validate_and_advance(tx)
            batch.accept(tx)
            block_chi = total
        except refused as exc:
            on_error(raw, tx, exc)
            if on_success is None:
                return False
        else:
            if on_success is not None:
                on_success(raw, tx)
    return True


admit_batch = getattr(xian_vm_core, "admit_batch", _admit_batch_python)


def admit_decided(app, raws, on_error):
    """Produce one entry per input. Only deterministic failures become receipts."""
    entries = []

    def failed(raw, tx, error):
        entries.append({"tx_bytes": raw, "error": on_error(raw, tx, error)})

    def accepted(raw, tx):
        # Never change the signed document until validation is complete.
        tx["b_meta"] = app.current_block_meta
        entries.append({"tx": tx, "tx_bytes": raw})

    admit_batch(raws, BatchAdmission(app), failed, accepted)
    return entries

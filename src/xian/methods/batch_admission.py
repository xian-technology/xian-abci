"""One live admission context per candidate proposal or decided block."""

import xian_vm_core

from xian.account_registry import registry_for_app
from xian.exceptions import TransactionException
from xian.methods import private_fee
from xian.utils.tx import decode_and_validate_transaction_static_bytes


class BatchAdmission:
    """Only static wire facts may survive a batch via the admission cache."""

    refusal = TransactionException

    def __init__(self, app, *, preparing=False):
        self._app = app
        self._registry = registry_for_app(app)
        self._max_bytes = app.max_tx_bytes if preparing else None
        self.get_nonce = app.nonce_storage.get_nonce
        self._claims = set()
        self._candidate = None
        self._fees = app.tx_fee_policy
        self.validate_total = self._fees.validate_block_total
        self.chi_limit = self._fees.max_block_chi if self._fees.meter_execution else None

    def accept(self, tx):
        if self._candidate is not None and self._candidate[0] is tx:
            self._claims.update(self._candidate[1])
            self._candidate = None
        else:
            self._registry.accept(tx)

    def decode(self, raw, remaining):
        self._candidate = None
        if raw.startswith(private_fee.PREFIXES):
            tx, claims = private_fee.check(self._app, raw, max_bytes=self._max_bytes)
            if not self._claims.isdisjoint(claims):
                raise TransactionException("Conflicting private fee spends")
            self._candidate = (tx, claims)
            return tx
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


def admit_decided(app, raws, on_error):
    """Produce one entry per input. Only deterministic failures become receipts."""
    entries = []

    def failed(raw, tx, error):
        entries.append({"tx_bytes": raw, "error": on_error(raw, tx, error)})

    def accepted(raw, tx):
        # Never change the signed document until validation is complete.
        tx["b_meta"] = app.current_block_meta
        entries.append({"tx": tx, "tx_bytes": raw})

    xian_vm_core.admit_batch(raws, BatchAdmission(app), failed, accepted)
    return entries

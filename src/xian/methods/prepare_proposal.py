from collections import Counter

from loguru import logger

from abci.malachite.v1.types_pb2 import ResponsePrepareProposal
from xian.account_registry import COMPACT_PREFIX, registry_for_app
from xian.app_logging import build_log_fields
from xian.exceptions import TransactionException
from xian.nonce import validate_nonce
from xian.utils.tx import (
    decode_and_validate_transaction_static_bytes,
)


class _ProposalOrder:
    """Keep admission priority, but order adjacent compact spends by nonce.

    Different relay paths can deliver a sender's later spend first. Committing
    it first would permanently invalidate the earlier one. Never move a spend
    across another sender or a registry transition.
    """

    def __init__(self, get_nonce):
        self._get_nonce = get_nonce
        self._latest = {}
        self._sender = None
        self._spends = {}
        self._highest = None
        self.txs = []

    def flush(self):
        if self._spends:
            ordered = sorted(self._spends)
            self.txs.extend(self._spends[n] for n in ordered)
            self._latest[self._sender] = self._highest
            self._highest = None
            self._spends.clear()
            self._sender = None

    def include(self, tx, raw):
        sender = tx["payload"]["sender"]
        nonce = tx["payload"]["nonce"]
        compact = raw.startswith(COMPACT_PREFIX)
        if not compact or sender != self._sender:
            self.flush()
        if sender not in self._latest:
            self._latest[sender] = self._get_nonce(sender)
        latest = self._latest[sender]
        if compact:
            self._buffer_spend(sender, nonce, latest, raw)
        else:
            validate_nonce(nonce, latest)
            self._latest[sender] = nonce
            self.txs.append(raw)

    def _buffer_spend(self, sender, nonce, latest, raw):
        if nonce in self._spends:
            raise TransactionException("Duplicate spend nonce")
        if self._highest is None or nonce > self._highest:
            validate_nonce(nonce, latest if self._highest is None else self._highest)
            self._highest = nonce
        elif latest is not None and nonce <= latest:
            validate_nonce(nonce, latest)
        # Inserting between validated endpoints only shortens the two jumps.
        self._sender = sender
        self._spends[nonce] = raw


def _admit(
    self,
    raw_tx: bytes,
    block_chi_supplied: int,
    chi_remaining: int | None,
    order,
    account_registry,
) -> tuple[str, int]:
    """Classify one mempool transaction for this proposal: ``included`` or a skip reason.

    Skipped transactions cost no log record each: under load the mempool holds
    many blocks' worth of transactions, and a record per skip made proposal
    preparation outlast the propose timeout.
    """
    try:
        tx = decode_and_validate_transaction_static_bytes(
            raw_tx,
            chain_id=self.chain_id,
            max_raw_tx_bytes=self.max_tx_bytes,
            admission_cache=self.transaction_admission_cache,
            account_registry=account_registry,
            proposal_chi_remaining=chi_remaining,
        )
        if tx is not None:
            self.tx_fee_policy.validate_tx(tx, wire_bytes=len(raw_tx))
    except Exception:
        return "skipped_invalid", block_chi_supplied
    if tx is None:
        return "skipped_over_block_chi", block_chi_supplied
    next_block_chi_supplied = block_chi_supplied + self.tx_fee_policy.tx_chi_supplied(tx)
    if not self.tx_fee_policy.fits_block(next_block_chi_supplied):
        # Keep looking for a smaller transaction, as for the byte budget.
        return "skipped_over_block_chi", block_chi_supplied
    try:
        order.include(tx, raw_tx)
    except TransactionException:
        return "skipped_nonce", block_chi_supplied
    account_registry.accept(tx)
    return "included_txs", next_block_chi_supplied


async def prepare_proposal(self, req) -> ResponsePrepareProposal:
    account_registry = registry_for_app(self)
    order = _ProposalOrder(self.nonce_storage.get_nonce)
    counts = Counter()
    block_chi_supplied = 0
    block_tx_bytes = 0
    chi_limit = self.tx_fee_policy.max_block_chi if self.tx_fee_policy.meter_execution else None

    for raw_tx in req.txs:
        # A valid wire transaction takes bytes and, on metered chains, positive chi.
        if block_tx_bytes == req.max_tx_bytes or block_chi_supplied == chi_limit:
            break
        next_block_tx_bytes = block_tx_bytes + len(raw_tx)
        if next_block_tx_bytes > req.max_tx_bytes:
            # Keep looking for a smaller transaction without advancing nonce
            # or chi accounting for a transaction that cannot be included.
            counts["skipped_over_block_bytes"] += 1
            continue
        chi_remaining = None if chi_limit is None else chi_limit - block_chi_supplied
        outcome, block_chi_supplied = _admit(
            self, raw_tx, block_chi_supplied, chi_remaining, order, account_registry
        )
        counts[outcome] += 1
        if outcome == "included_txs":
            block_tx_bytes = next_block_tx_bytes

    order.flush()
    txs = order.txs
    if len(txs) != len(req.txs):
        counts["skipped_at_capacity"] = len(req.txs) - counts.total()
        logger.bind(
            **build_log_fields(
                stage="prepare_proposal",
                block_height=getattr(req, "height", None),
                extra={**counts, "included_txs": len(txs)},
            )
        ).info("Skipped mempool transactions during proposal preparation")
    return ResponsePrepareProposal(txs=txs)

"""Test-only reference loops for native block admission and proposal selection."""

from collections import Counter

from xian.account_registry import COMPACT_PREFIXES
from xian.exceptions import TransactionException
from xian.nonce import validate_nonce


class BlockNonceTracker:
    """Validate against committed state and previously included transactions."""

    def __init__(self, get_committed_nonce):
        self._get_committed_nonce = get_committed_nonce
        self._latest_nonces: dict[str, int] = {}

    def validate_and_advance(self, tx: dict) -> None:
        payload = tx["payload"]
        sender = payload["sender"]
        nonce = payload["nonce"]
        latest = self._latest_nonces.get(sender)
        if latest is None:
            latest = self._get_committed_nonce(sender)
        validate_nonce(nonce, latest)
        self._latest_nonces[sender] = nonce


def admit_batch(raws, batch, on_error, on_success):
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

    def include(self, tx, raw, compact):
        sender = tx["payload"]["sender"]
        nonce = tx["payload"]["nonce"]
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


def _admit(batch, order, raw, chi_left):
    try:
        tx = batch.decode(raw, chi_left)
        if tx is None:
            return "skipped_over_block_chi", 0
        cost = batch.cost(tx, len(raw))
    except Exception:
        return "skipped_invalid", 0
    if chi_left is not None and cost > chi_left:
        return "skipped_over_block_chi", 0
    try:
        order.include(tx, raw, raw.startswith(COMPACT_PREFIXES))
    except TransactionException:
        return "skipped_nonce", 0
    batch.accept(tx)
    return "included_txs", cost


def select_proposal(raws, batch, byte_limit):
    order = _ProposalOrder(batch.get_nonce)
    counts = Counter()
    chi_left = batch.chi_limit
    bytes_left = byte_limit
    for raw in raws:
        if bytes_left == 0 or chi_left == 0:
            break
        if len(raw) > bytes_left:
            counts["skipped_over_block_bytes"] += 1
            continue
        outcome, cost = _admit(batch, order, raw, chi_left)
        counts[outcome] += 1
        if outcome == "included_txs":
            bytes_left -= len(raw)
            if chi_left is not None:
                chi_left -= cost
    order.flush()
    return order.txs, counts

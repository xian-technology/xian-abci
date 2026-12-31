from loguru import logger
from xian_vm_core import LmdbStorageError, charged_bytes, decode_account_candidate

from abci.malachite.v1.types_pb2 import ResponseCheckTx
from xian.account_registry import (
    ACCOUNT_PREFIXES,
    COMPACT_PREFIXES,
    OPENING_PREFIX,
    registry_for_app,
)
from xian.app_logging import build_log_fields
from xian.constants import Constants as c
from xian.exceptions import TransactionException
from xian.log_safety import error_fields
from xian.utils.tx import (
    admission_cache_for_chain,
    decode_and_validate_transaction_static_bytes,
    validate_raw_tx_size,
    validate_transaction_after_static,
)


class AdmissionUnavailable(ValueError):
    """No transaction verdict. The private transport reports a request error."""


def _rejected_check_tx(self, *, error: Exception, raw_tx: bytes) -> ResponseCheckTx:
    """Refuse a transaction; the refusal is counted, not logged one by one.

    Anyone can send a public node invalid transactions, so a rejection costs a
    counter update and a DEBUG record that does not re-encode the transaction;
    Commit reports the counts once per block (``report_check_tx_rejections``).
    """
    error_type = type(error).__name__
    self.check_tx_rejections[error_type] += 1
    logger.bind(
        **build_log_fields(stage="check_tx", raw_tx=raw_tx, extra=error_fields(error))
    ).debug("Rejected transaction during CheckTx")
    return ResponseCheckTx(code=c.ErrorCode, log=f"{error_type}: {error}")


def _admitted(self, raw_tx, tx=None) -> ResponseCheckTx:
    """Accept, naming the sender and nonce for the node's one-per-pair mempool."""
    if tx is None:
        # Native admission retained the document it just checked.
        cache = self.transaction_admission_cache
        compact = raw_tx.startswith(COMPACT_PREFIXES)
        tx = cache.account_document(raw_tx) if compact else cache.decode(raw_tx)
    payload = tx["payload"]
    return ResponseCheckTx(code=c.OkCode, sender=payload["sender"], nonce=payload["nonce"])


def report_check_tx_rejections(self, *, height: int) -> None:
    """Log the CheckTx rejections since the last report as one record."""
    if not self.check_tx_rejections:
        return
    counts = dict(self.check_tx_rejections)
    self.check_tx_rejections.clear()
    logger.bind(
        **build_log_fields(
            stage="check_tx",
            block_height=height,
            extra={"rejected_txs": sum(counts.values()), **counts},
        )
    ).info("Rejected transactions during CheckTx")


def _validate_live(self, tx, raw_tx):
    with (
        self.profiler.scope("check_tx_live_admission"),
        self.client.raw_driver.discarding_changes(),
    ):
        validate_transaction_after_static(
            self.client,
            self.nonce_storage,
            tx,
            fee_policy=self.tx_fee_policy,
            wire_bytes=charged_bytes(raw_tx),
        )


def _check_compact(self, raw_tx, cache, storage, *, committed_only=False):
    validate_raw_tx_size(raw_tx, self.max_tx_bytes)

    def live(**kwargs):
        with self.profiler.scope("check_tx_compact_live"):
            return cache.check_account_live(
                raw_tx,
                *storage,
                max_chi=self.tx_fee_policy.max_tx_chi,
                min_chi=self.tx_fee_policy.minimum_chi(charged_bytes(raw_tx)),
                require_balance=self.tx_fee_policy.require_chi_balance,
                **kwargs,
            )

    if live():
        return True
    registry = registry_for_app(self)
    with self.profiler.scope("check_tx_static_admission"):
        tx = decode_account_candidate(raw_tx, self.chain_id)
        registry.check_rules(tx, raw_tx)
    # The native snapshot must match exactly the authority used by the verifier.
    authority = registry.committed_authority(tx["payload"]["sender"])
    # Anybody can make addresses for free. One without money is not worth a proof.
    if raw_tx.startswith(OPENING_PREFIX) and not live(authority=authority, proven=False):
        if committed_only:
            return False
        _validate_live(self, tx, raw_tx)
    with self.profiler.scope("check_tx_static_admission"):
        registry.verify(tx, raw_tx)
    if not live(authority=authority):
        if committed_only:
            return False
        _validate_live(self, tx, raw_tx)
        cache.remember_account(raw_tx, *authority)
    return True


def check_executing_parent(self, raw_tx, storage):
    """Check compact spends against committed LMDB only. Defer irregular state."""
    cache = admission_cache_for_chain(self.transaction_admission_cache, self.chain_id)
    if cache is None or not raw_tx.startswith(COMPACT_PREFIXES):
        return None
    try:
        if _check_compact(self, raw_tx, cache, storage, committed_only=True):
            return _admitted(self, raw_tx)
    except LmdbStorageError:
        return None  # Retry under the transition lock.
    except Exception as error:
        if isinstance(error, ValueError):
            error = TransactionException(str(error))
        return _rejected_check_tx(self, error=error, raw_tx=raw_tx)
    return None


def _admit_or_decode(self, raw_tx):
    if self.strict_accounts and not raw_tx.startswith(ACCOUNT_PREFIXES):
        raise TransactionException("Hybrid authorization required")
    cache = admission_cache_for_chain(self.transaction_admission_cache, self.chain_id)
    storage = self.client.raw_driver.committed_storage()
    if cache is not None and storage is not None:
        try:
            if raw_tx.startswith(COMPACT_PREFIXES):
                _check_compact(self, raw_tx, cache, storage)
                return None
            if not raw_tx.startswith(ACCOUNT_PREFIXES):
                with self.profiler.scope("check_tx_native_admission"):
                    validate_raw_tx_size(raw_tx, self.max_tx_bytes)
                    tx = cache.check_live(
                        raw_tx,
                        *storage,
                        max_chi=self.tx_fee_policy.max_tx_chi,
                        min_chi=self.tx_fee_policy.minimum_chi(charged_bytes(raw_tx)),
                        require_balance=self.tx_fee_policy.require_chi_balance,
                    )
                if tx is not None:
                    # Native admission defers overlays and irregular stored values.
                    registry_for_app(self).authorize(tx, raw_tx)
                return tx
        except ValueError as error:
            raise TransactionException(str(error)) from error
    with self.profiler.scope("check_tx_static_admission"):
        return decode_and_validate_transaction_static_bytes(
            raw_tx,
            chain_id=self.chain_id,
            max_raw_tx_bytes=self.max_tx_bytes,
            admission_cache=cache,
            account_registry=registry_for_app(self),
        )


async def check_tx(self, raw_tx) -> ResponseCheckTx:
    try:
        tx = _admit_or_decode(self, raw_tx)
        if tx is not None:
            _validate_live(self, tx, raw_tx)
        return _admitted(self, raw_tx, tx)
    except LmdbStorageError as error:
        logger.warning("CheckTx could not read committed state")
        raise AdmissionUnavailable("Transaction admission temporarily unavailable") from error
    except Exception as e:
        return _rejected_check_tx(self, error=e, raw_tx=raw_tx)

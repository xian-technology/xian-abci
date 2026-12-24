import asyncio
import json
from functools import partial

from loguru import logger
from xian_vm_core import BlockState

from abci.malachite.v1.types_pb2 import Event, EventAttribute, ExecTxResult, ResponseFinalizeBlock
from xian.app_logging import build_log_fields
from xian.constants import Constants as c
from xian.evidence_policy import stage_evidence_policy, validate_finalized_time
from xian.execution_policy import apply_protocol_changes, block_protocol, stop_for_protocol
from xian.log_safety import error_fields
from xian.methods._evidence import maybe_apply_evidence_penalties
from xian.methods._penalties import maybe_process_pending_slashes
from xian.methods._stake_time import maybe_process_time_anchors
from xian.methods._time_checkpoints import maybe_process_time_checkpoints
from xian.methods.batch_admission import admit_decided
from xian.utils.block import (
    SYSTEM_RECEIPT_EVENT,
    get_nanotime_from_block_time,
)
from xian.utils.encoding import (
    convert_binary_to_hex,
    event_attribute_text,
)

STATE_CHANGE_TRANSLATION_TABLE = str.maketrans({".": "_", ":": "__"})
SYSTEM_REBALANCE_SENDER = "__validator_epoch_driver__"


def _error_tx_result(message: str, **log_context) -> ExecTxResult:
    logger.bind(**build_log_fields(**log_context)).error("Transaction rejected during finalization")
    return ExecTxResult(
        code=c.ErrorCode,
        data=json.dumps({"error": message}).encode(),
        gas_used=0,
    )


def _rebalance_due(driver, height: int) -> bool:
    """Whether a new epoch began since the last rebalance. The records are
    whatever governance wrote: the interval has no upper bound, and a value
    that is no usable integer counts as every block (the contract then
    decides), so neither can fail a block."""
    if driver.get("validators.config:selection_mode") in (None, "manual"):
        return False
    interval = driver.get("validators.config:rebalance_interval")
    if type(interval) is not int or interval <= 0:
        interval = 1
    last = driver.get("validators.last_rebalance_epoch")
    return type(last) is not int or height // interval > last


def _maybe_run_validator_epoch_rebalance(self, *, height: int):
    if not _rebalance_due(self.client.raw_driver, height):
        return None, False

    rebalance_tx = {
        "payload": {
            "sender": SYSTEM_REBALANCE_SENDER,
            "contract": "validators",
            "function": "rebalance",
            "kwargs": {},
            "chi_supplied": 0,
        },
        "metadata": {
            "signature": f"validator-epoch-rebalance:{height}",
        },
        "b_meta": self.current_block_meta,
    }
    result = self.tx_processor.process_system_tx(rebalance_tx)
    tx_result = result.get("tx_result")
    if tx_result is None or tx_result.get("status") != 0:
        logger.bind(
            **build_log_fields(
                stage="finalize_epoch_rebalance",
                block_height=height,
                block_hash=self.current_block_meta["hash"],
                status=(tx_result or {}).get("status"),
            )
        ).warning("Automatic epoch rebalance did not apply")
        return tx_result, False

    logger.bind(
        **build_log_fields(
            stage="finalize_epoch_rebalance",
            block_height=height,
            block_hash=self.current_block_meta["hash"],
            extra={
                "state_write_count": len(tx_result.get("state", [])),
            },
        )
    ).info("Applied automatic validator epoch rebalance")
    return tx_result, len(tx_result.get("state", [])) > 0


def _state_change_event(tx_result):
    state_changes = []
    for state in tx_result["state"]:
        state_key = state["key"].translate(STATE_CHANGE_TRANSLATION_TABLE)
        state_value = str(state["value"])
        state_changes.append(EventAttribute(key=state_key, value=state_value))
    if not state_changes:
        return None
    return Event(type="StateChange", attributes=state_changes)


def _contract_event_attributes(contract_event):
    attrs = [
        EventAttribute(
            key="contract",
            value=str(contract_event.get("contract", "")),
            index=True,
        ),
        EventAttribute(
            key="signer",
            value=str(contract_event.get("signer", "")),
            index=True,
        ),
        EventAttribute(
            key="caller",
            value=str(contract_event.get("caller", "")),
            index=True,
        ),
    ]
    for key, value in contract_event.get("data_indexed", {}).items():
        attrs.append(
            EventAttribute(
                key=str(key),
                value=event_attribute_text(value),
                index=True,
            )
        )
    for key, value in contract_event.get("data", {}).items():
        attrs.append(
            EventAttribute(
                key=str(key),
                value=event_attribute_text(value),
                index=False,
            )
        )
    return attrs


def _build_tx_events(tx_result):
    if tx_result["status"] != 0:
        return []

    tx_events = []
    state_event = _state_change_event(tx_result)
    if state_event is not None:
        tx_events.append(state_event)

    for contract_event in tx_result.get("events", []):
        tx_events.append(
            Event(
                type=str(contract_event.get("event", "ContractEvent")),
                attributes=_contract_event_attributes(contract_event),
            )
        )
    return tx_events


def _initialize_block(self, req):
    req.time.ToJsonString()  # Reject noncanonical protobuf seconds/nanos before execution.
    nanos = get_nanotime_from_block_time(req.time)
    validate_finalized_time(self.client.raw_driver, nanos)
    block_hash = convert_binary_to_hex(req.hash)
    height = req.height
    self.current_block_meta = {
        "nanos": nanos,
        "height": height,
        "hash": block_hash,
        "chain_id": self.chain_id,
    }
    logger.bind(
        **build_log_fields(
            stage="finalize_start",
            block_height=height,
            block_hash=block_hash,
            extra={"tx_count": len(req.txs)},
        )
    ).info("Finalizing block")
    return nanos, block_hash, height


def _decode_block_transactions(self, req, *, height: int, block_hash: str):
    def on_error(raw, tx, error):
        prefix = "Error decoding transaction" if tx is None else "Invalid transaction in block"
        return _error_tx_result(
            f"{prefix}: {error}",
            extra=error_fields(error),
            stage="finalize_decode",
            tx=tx,
            raw_tx=raw,
            block_height=height,
            block_hash=block_hash,
        )

    with self.profiler.scope("finalize_decode", block_scoped=True):
        decoded_entries = admit_decided(self, req.txs, on_error)

    decoded_txs = [entry["tx"] for entry in decoded_entries if "tx" in entry]
    rejected_tx_count = sum(1 for entry in decoded_entries if "error" in entry)
    logger.bind(
        **build_log_fields(
            stage="finalize_decode",
            block_height=height,
            block_hash=block_hash,
            extra={
                "decoded_tx_count": len(decoded_txs),
                "rejected_tx_count": rejected_tx_count,
            },
        )
    ).info("Finished block transaction validation")
    return decoded_entries, decoded_txs


def _transfer_block(entries):
    # Overlap helps when admission limits throughput. Leave the CPU to the
    # VM for contract-heavy and mixed blocks. This only selects scheduling.
    for entry in entries:
        if "tx" not in entry:
            return False
        payload = entry["tx"]["payload"]
        if payload["contract"] != "currency" or payload["function"] != "transfer":
            return False
    return bool(entries)


async def _run_transactions(self, entries, *, height, block_hash):
    # The worker owns the entire VM run, including creation and disposal of
    # the thread-local executor. The event loop only reads committed LMDB.
    if self.profiler.enabled or not _transfer_block(entries):
        return _execute_block_transactions(self, entries, height=height, block_hash=block_hash)
    environment, _ = self.client.raw_driver.committed_storage()
    work = asyncio.get_running_loop().run_in_executor(
        None,
        partial(_execute_block_transactions, self, entries, height=height, block_hash=block_hash),
    )
    self._admission_parent = (environment, BlockState())
    try:
        # Never release the transition lock while the worker still owns the
        # overlay, even if the consensus connection is cancelled repeatedly.
        cancelled = False
        # wait() observes completion via a loop callback even if the worker
        # finished before run_in_executor returned. A cancellation already
        # queued by then must run before we stage the block for Commit.
        while True:
            try:
                await asyncio.wait((work,))
            except asyncio.CancelledError:
                cancelled = True
            if work.done():
                break
        result = work.result()
        if cancelled:
            raise asyncio.CancelledError
        return result
    finally:
        self._admission_parent = None


def _execute_block_transactions(
    self,
    decoded_entries: list[dict],
    *,
    height: int,
    block_hash: str,
):
    processed_entries = []
    with self.profiler.scope("finalize_execute", block_scoped=True):
        # The processor turns every deterministic failure into a receipt;
        # anything it raises is a host fault and must halt the node.
        decoded = [entry for entry in decoded_entries if "tx" in entry]
        processed_results = []
        if decoded:
            processed_results = self.tx_processor.process_block(
                [entry["tx"] for entry in decoded],
                [entry["tx_bytes"] for entry in decoded],
                fee_policy=self.tx_fee_policy,
                receipt_details=False,
                admission_cache=self.transaction_admission_cache,
            )
        processed_iter = iter(processed_results)
        for block_tx_index, entry in enumerate(decoded_entries):
            if "error" in entry:
                processed_entries.append({"error": entry["error"]})
                continue

            tx = entry["tx"]
            result = next(processed_iter)
            tx_result = result.get("tx_result")
            receipt = result.get("receipt")
            if tx_result is None or not tx_result.get("hash") or receipt is None:
                raise RuntimeError("transaction processor returned no receipt")

            processed_entries.append(
                {
                    "block_tx_index": block_tx_index,
                    "tx": tx,
                    "tx_result": tx_result,
                    "receipt": receipt,
                }
            )
    return processed_entries


def _assemble_tx_results(
    self,
    processed_entries: list[dict],
    *,
    height: int,
    block_hash: str,
) -> ResponseFinalizeBlock:
    # Add each result directly to its final protobuf arena. Passing a list
    # to the block constructor would copy the entire batch of receipts.
    response = ResponseFinalizeBlock()
    with self.profiler.scope("finalize_result_assembly", block_scoped=True):
        for entry in processed_entries:
            if "error" in entry:
                response.tx_results.append(entry["error"])
                continue

            block_tx_index = entry["block_tx_index"]
            tx = entry["tx"]
            tx_result = entry["tx_result"]

            tx_hash = tx_result["hash"]
            # The evidence-policy pass only needs the outcome and writes.
            parsed_tx_result = entry.pop("receipt")
            if self.transaction_trace_debug_logging:
                logger.bind(
                    **build_log_fields(
                        stage="finalize_tx_result",
                        tx=tx,
                        tx_hash=tx_hash,
                        block_height=height,
                        block_hash=block_hash,
                        tx_index=block_tx_index,
                        status=tx_result["status"],
                        extra={
                            "chi_used": tx_result["chi_used"],
                            "state_write_count": len(tx_result["state"]),
                            "event_count": len(tx_result.get("events", [])),
                        },
                    )
                ).debug("Finalized transaction result")
            if self.transaction_trace_full_logging:
                logger.bind(
                    **build_log_fields(
                        stage="finalize_tx_result",
                        tx=tx,
                        tx_hash=tx_hash,
                        block_height=height,
                        block_hash=block_hash,
                        tx_index=block_tx_index,
                        status=tx_result["status"],
                        extra={
                            "receipt_bytes": len(parsed_tx_result),
                        },
                    )
                ).trace("Encoded finalized transaction receipt")

            response.tx_results.add(
                code=tx_result["status"],
                data=parsed_tx_result,
                gas_used=0,
                events=_build_tx_events(tx_result),
            )

    return response


def _prepare_commit_boundary(
    self,
    *,
    height: int,
    nanos: int,
    block_hash: str,
    processed_entries: list,
):
    with self.profiler.scope("finalize_state_root", block_scoped=True):
        with self.profiler.scope("finalize_commit_prepare", block_scoped=True):
            validator_updates = self.validator_handler.build_validator_updates(height)

            patch_hash = None
            applied_patches = []
            if hasattr(self, "state_patch_manager"):
                patch_hash, applied_patches = self.state_patch_manager.apply_patches_for_block(
                    height,
                    nanos,
                    block_hash=block_hash,
                )

                if patch_hash:
                    logger.bind(
                        **build_log_fields(
                            stage="finalize_state_root",
                            block_height=height,
                            block_hash=block_hash,
                            extra={"patch_hash": patch_hash},
                        )
                    ).info("Applied state patch before state-root calculation")

            apply_protocol_changes(self.client.raw_driver, height)

            consensus_updates = stage_evidence_policy(
                self.client.raw_driver,
                nanos=nanos,
                height=height,
                processed_entries=processed_entries,
                applied_patches=applied_patches,
            )

            # Commit boundary: pending writes are now represented by app_hash,
            # but only the commit step may persist and clear them.
            self.merkle_root_hash = self.state_root_cache.prepare_driver(self.client.raw_driver)
    return validator_updates, consensus_updates


def _finish_finalize_logging(
    self,
    *,
    decoded_entries: list[dict],
    decoded_txs: list[dict],
    result_count: int,
    height: int,
    block_hash: str,
):
    rejected_tx_count = sum(1 for entry in decoded_entries if "error" in entry)
    self.profiler.set_block_metadata(
        decoded_tx_count=len(decoded_txs),
        error_tx_count=rejected_tx_count,
        finalized_tx_result_count=result_count,
    )
    logger.bind(
        **build_log_fields(
            stage="finalize_complete",
            block_height=height,
            block_hash=block_hash,
            extra={
                "decoded_tx_count": len(decoded_txs),
                "rejected_tx_count": rejected_tx_count,
                "finalized_tx_result_count": result_count,
                "app_hash": self.merkle_root_hash.hex().upper(),
            },
        )
    ).info("Completed block finalization")


class _BlockHost:
    """Per-request chain services for the VM block session.

    The session orders the synchronous work on either side of the worker.
    This adapter owns only request data, profiling and the application hooks.
    """

    def __init__(self, app, request):
        self.app = app
        self.request = request
        self.nanos, self.block_hash, self.height = _initialize_block(app, request)

    def _service(self, scope, run, *args):
        with self.app.profiler.scope(scope, block_scoped=True):
            run(self.app, *args, height=self.height)

    def evidence(self):
        self._service("finalize_evidence", maybe_apply_evidence_penalties, self.request)

    def checkpoints(self):
        self._service("finalize_time_checkpoints", maybe_process_time_checkpoints)

    def anchors(self):
        self._service("finalize_stake_time_anchor", maybe_process_time_anchors)

    def admit(self):
        self.entries, self.transactions = _decode_block_transactions(
            self.app, self.request, height=self.height, block_hash=self.block_hash
        )
        return self.entries

    def assemble(self, processed):
        self.processed = processed
        return _assemble_tx_results(
            self.app, processed, height=self.height, block_hash=self.block_hash
        )

    def penalties(self):
        self._service("finalize_penalty_batch", maybe_process_pending_slashes)

    def rebalance(self):
        self._service("finalize_epoch_rebalance", _maybe_run_validator_epoch_rebalance)

    def prepare(self, response):
        validators, consensus = _prepare_commit_boundary(
            self.app,
            height=self.height,
            nanos=self.nanos,
            block_hash=self.block_hash,
            processed_entries=self.processed,
        )
        _finish_finalize_logging(
            self.app,
            decoded_entries=self.entries,
            decoded_txs=self.transactions,
            result_count=len(response.tx_results),
            height=self.height,
            block_hash=self.block_hash,
        )
        response.validator_updates.extend(validators)
        response.consensus_param_updates.CopyFrom(consensus)
        response.app_hash = self.app.merkle_root_hash

    def system_receipt(self, response, receipt):
        """Publish what the chain itself changed: no transaction receipt has it."""
        response.events.append(
            Event(type=SYSTEM_RECEIPT_EVENT, attributes=[EventAttribute(key="data", value=receipt)])
        )


def _require_block_protocol(self, height: int) -> None:
    """Run the block under its protocol, or exit 86 without executing it."""
    try:
        self.tx_processor.protocol = block_protocol(self.client.raw_driver, height)
    except ValueError as exc:
        stop_for_protocol(str(exc))


async def finalize_block(self, req) -> ResponseFinalizeBlock:
    _require_block_protocol(self, req.height)
    host = _BlockHost(self, req)
    session = self._block_session
    entries = session.begin(host)
    with self.profiler.scope("finalize_tx_loop", block_scoped=True):
        processed = await _run_transactions(
            self, entries, height=host.height, block_hash=host.block_hash
        )
        response = session.receipts(host, processed)
    return session.finalize(host, response)

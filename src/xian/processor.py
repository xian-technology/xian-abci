from contracting.runtime_features import RUNTIME_FEATURE_ZK, runtime_feature_without_state
from loguru import logger
from xian_runtime_types.encoding import safe_repr
from xian_vm_core import BlockExecutor, native_error_result

from xian.account_registry import POLICY_KEY, RegistryPolicy, is_registry_transaction
from xian.app_logging import build_log_fields
from xian.execution_policy import EXECUTION_POLICY_KEY
from xian.fee_policy import CHI_MINIMUMS_KEY, TxFeePolicy
from xian.perf import NoopPerfTracker
from xian.utils.encoding import normalize_contract_result
from xian.utils.tx import transaction_bytes, tx_hash_from_tx


def _format_receipt_failure(status, result, exception):
    return safe_repr(native_error_result(status, result, exception=exception))


class TxProcessor:
    """Runs a block's transactions in the Rust block executor (vm-core
    ``BlockExecutor``) and turns each outcome into its transaction
    response: the receipt FinalizeBlock returns, with the per-transaction
    log records."""

    def __init__(self, client, profiler=None, trace_logging: bool = False):
        self.client = client
        # `tx_process_total`: the time a block's transactions take to run
        # and to become receipts (the node's perf summary subtracts it from
        # `finalize_block`).
        self.profiler = profiler or NoopPerfTracker()
        self.trace_logging = trace_logging

    def process_system_tx(self, tx) -> dict:
        """The transaction response for a system transaction (epoch
        rebalance, evidence penalty): unmetered, no fees, no rewards."""
        fee_policy = TxFeePolicy.system_unmetered()
        with self.profiler.scope("tx_process_total", block_scoped=True):
            with self.profiler.scope("tx_native_prepare", block_scoped=True):
                executor = self._block_executor([tx], [transaction_bytes(tx)], fee_policy)
            if self.profiler.enabled:
                [outcome], execution_ns, conversion_ns = executor.run_profiled()
                self.profiler.observe("tx_native_execute", execution_ns, block_scoped=True)
                self.profiler.observe("tx_native_to_python", conversion_ns, block_scoped=True)
            else:
                [outcome] = executor.run()
            with self.profiler.scope("tx_receipt_conversion", block_scoped=True):
                return self._native_response(tx, outcome, fee_policy, tx_hash=tx_hash_from_tx(tx))

    def process_block(
        self,
        txs,
        raw_txs,
        *,
        fee_policy: TxFeePolicy,
        receipt_details: bool = True,
        admission_cache=None,
    ) -> list[dict]:
        """Transaction responses for a block's transactions, in order.

        ``raw_txs`` are the transactions' wire bytes (``txs`` decoded, with
        ``b_meta``). The transactions run in Rust over the block overlay with
        the GIL released; Rust reads each one's call, arguments and context
        from its bytes and gives every one a receipt. Only a host fault
        raises (the node halts). The fee policy decides metering, fees and
        fee rewards. An admission cache can supply immutable wire documents
        only. Policy and block context always come from this call.
        """
        if not txs:
            return []
        details = receipt_details or self.trace_logging
        with self.profiler.scope("tx_process_total", block_scoped=True):
            with self.profiler.scope("tx_native_prepare", block_scoped=True):
                executor = self._block_executor(txs, raw_txs, fee_policy, admission_cache)
                hashes = [tx_hash_from_tx(tx) for tx in txs]
            receipts = self._run_receipts(executor, hashes, details)
            with self.profiler.scope("tx_receipt_conversion", block_scoped=True):
                responses = []
                for tx, tx_hash, (wire, outcome) in zip(txs, hashes, receipts, strict=True):
                    response = self._native_response(
                        tx, outcome, fee_policy, tx_hash=tx_hash, receipt_details=details
                    )
                    response["receipt"] = wire
                    responses.append(response)
                return responses

    def _run_receipts(self, executor, hashes, details):
        if not self.profiler.enabled:
            return executor.run_receipts(hashes, details, _format_receipt_failure)
        receipts, execution_ns, encoding_ns, conversion_ns = executor.run_receipts_profiled(
            hashes, details, _format_receipt_failure
        )
        self.profiler.observe("tx_native_execute", execution_ns, block_scoped=True)
        self.profiler.observe("tx_native_receipt_encoding", encoding_ns, block_scoped=True)
        self.profiler.observe("tx_native_to_python", conversion_ns, block_scoped=True)
        return receipts

    def _block_executor(self, txs, raw_txs, fee_policy: TxFeePolicy, admission_cache=None):
        environment, overlay = self.client.raw_driver.committed_storage()
        executor = BlockExecutor(
            environment,
            overlay,
            meter_execution=fee_policy.meter_execution,
            charge_fees=fee_policy.charge_fees,
            distribute_fee_rewards=fee_policy.distribute_fee_rewards,
            protected_keys=[EXECUTION_POLICY_KEY, CHI_MINIMUMS_KEY],
            zk_enabled_without_state=runtime_feature_without_state(
                self.client.raw_driver, RUNTIME_FEATURE_ZK
            ),
            block_meta=txs[0]["b_meta"],
        )
        admitted = zip(txs, raw_txs, strict=True)
        if hasattr(executor, "add_batch"):
            minimums = fee_policy.minimums if fee_policy.meter_execution else None
            executor.add_batch(
                admitted,
                transition_chi=self._transition_chi,
                minimums=(minimums.min_tx_chi, minimums.bytes_per_chi) if minimums else None,
                admission_cache=admission_cache,
            )
        else:
            self._add_individually(executor, admitted, fee_policy)
        return executor

    def _transition_chi(self):
        return RegistryPolicy.parse(
            self.client.raw_driver.value_from_disk(POLICY_KEY)
        ).transition_chi

    def _add_individually(self, executor, admitted, fee_policy):
        """Compatibility path for VM releases before native batch preparation."""
        transition_chi = None
        for tx, raw in admitted:
            minimum = fee_policy.minimum_chi(len(raw))
            if is_registry_transaction(tx):
                if transition_chi is None:
                    transition_chi = self._transition_chi()
                executor.add_account_transition(raw, transition_chi, minimum_chi=minimum)
            else:
                executor.add(raw, minimum_chi=minimum)

    def _native_response(
        self, tx, outcome, fee_policy: TxFeePolicy, *, tx_hash, receipt_details=True
    ) -> dict:
        """The response of a transaction, with its log records."""
        (status, result, exception, writes, events, chi_used, rewards, chi_rate, output_writes) = (
            outcome
        )
        if self.trace_logging:
            self._log_execution(tx, chi_rate, fee_policy.meter_execution)
        if status:
            result = native_error_result(status, result, exception=exception)
        self._log_output(tx, status, chi_used, output_writes, result)
        tx_result = {
            "hash": tx_hash,
            "status": status,
            "state": [{"key": key, "value": value} for key, value in writes],
            "events": events,
            "chi_used": chi_used,
        }
        if receipt_details:
            rewards, _reward_deltas, reward_records = rewards or (None, {}, [])
            tx_result.update(
                result=safe_repr(result) if status else normalize_contract_result(result),
                rewards=rewards or None,
                reward_records=reward_records or None,
            )
        if self.trace_logging:
            self._log_result(tx, tx_result)
        return {
            "tx_result": tx_result,
            "chi_rewards_amount": chi_used,
            "chi_rewards_contract": tx["payload"]["contract"],
        }

    # The per-transaction log records. The DEBUG records need trace logging.

    @staticmethod
    def _log_execution(tx, chi_cost, metering: bool) -> None:
        logger.bind(
            **build_log_fields(
                stage="execute_tx",
                tx=tx,
                extra={"chi_cost": chi_cost, "metering": metering},
            )
        ).debug("Executing transaction")

    def _log_output(self, tx, status: int, chi_used, write_count: int, result) -> None:
        """The executor output; a failure is a warning whatever the level."""
        extra = {"chi_used": chi_used, "write_count": write_count}
        if self.trace_logging:
            logger.bind(
                **build_log_fields(stage="process_tx_output", tx=tx, status=status, extra=extra)
            ).debug("Processing executor output")
        if status > 0:
            logger.bind(
                **build_log_fields(
                    stage="process_tx_output",
                    tx=tx,
                    status=status,
                    extra={**extra, "error_type": type(result).__name__},
                )
            ).warning("Transaction execution returned a non-zero status")

    @staticmethod
    def _log_result(tx, tx_result: dict) -> None:
        logger.bind(
            **build_log_fields(
                stage="tx_result",
                tx=tx,
                tx_hash=tx_result["hash"],
                status=tx_result["status"],
                extra={
                    "chi_used": tx_result["chi_used"],
                    "state_write_count": len(tx_result["state"]),
                    "event_count": len(tx_result["events"]),
                },
            )
        ).debug("Produced transaction result")

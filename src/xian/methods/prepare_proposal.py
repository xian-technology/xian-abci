import xian_vm_core
from loguru import logger

from abci.malachite.v1.types_pb2 import ResponsePrepareProposal
from xian.account_registry import COMPACT_PREFIX
from xian.app_logging import build_log_fields
from xian.methods.batch_admission import BatchAdmission


async def prepare_proposal(self, req) -> ResponsePrepareProposal:
    txs, counts = xian_vm_core.select_proposal(
        req.txs, BatchAdmission(self, preparing=True), req.max_tx_bytes, COMPACT_PREFIX, req.hold
    )
    # Report once per block. Logging each rejection can exceed the proposal timeout.
    if len(txs) != len(req.txs):
        counts["skipped_at_capacity"] = len(req.txs) - sum(counts.values())
        logger.bind(
            **build_log_fields(
                stage="prepare_proposal",
                block_height=getattr(req, "height", None),
                extra={**counts, "included_txs": len(txs)},
            )
        ).info("Skipped mempool transactions during proposal preparation")
    return ResponsePrepareProposal(txs=txs)

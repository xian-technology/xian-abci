import xian_vm_core
from loguru import logger

from abci.malachite.v1.types_pb2 import ResponseProcessProposal
from xian.app_logging import build_log_fields
from xian.execution_policy import block_protocol
from xian.log_safety import error_fields
from xian.methods.batch_admission import BatchAdmission


async def process_proposal(self, req) -> ResponseProcessProposal:
    try:
        block_protocol(self.client.raw_driver, req.height)
    except ValueError as exc:
        logger.bind(**build_log_fields(stage="process_proposal", block_height=req.height)).warning(
            f"Rejecting proposal this build cannot run: {exc}"
        )
        return ResponseProcessProposal(status=ResponseProcessProposal.REJECT)

    def rejected(raw, tx, exc):
        logger.bind(
            **build_log_fields(
                stage="process_proposal",
                tx=tx,
                raw_tx=raw,
                block_height=getattr(req, "height", None),
                extra=error_fields(exc),
            )
        ).warning("Rejecting invalid proposal transaction")

    valid = xian_vm_core.admit_batch(req.txs, BatchAdmission(self), rejected, None)
    status = ResponseProcessProposal.ACCEPT if valid else ResponseProcessProposal.REJECT
    return ResponseProcessProposal(status=status)

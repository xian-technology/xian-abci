from tendermint.abci.types_pb2 import ResponseCommit
from xian.methods.check_tx import report_check_tx_rejections
from xian.utils.block import stage_latest_block, try_write_latest_block


def _persist_block(self, consensus_block_id: str | None) -> dict:
    staged = self._pending_commit_driver_state is not None
    self._restore_pending_commit_driver_state()
    try:
        latest_block = stage_latest_block(
            self.client.raw_driver,
            block_hash=self.merkle_root_hash,
            height=self.current_block_meta["height"],
            nanos=self.current_block_meta["nanos"],
            consensus_block_id=consensus_block_id,
        )
        self.client.raw_driver.commit()
        return latest_block
    except Exception:
        # A failed atomic write leaves the overlay intact. Hide it from
        # readers and keep the block finalized while Commit is retried.
        if staged:
            self._stage_pending_commit_driver_state()
        raise


async def commit(self, *, consensus_block_id: str | None = None) -> ResponseCommit:
    latest_block = _persist_block(self, consensus_block_id)
    self.state_root_cache.commit()
    # The next block runs under the fee policy and runtime features this block committed.
    self.refresh_tx_fee_policy()
    self.refresh_runtime_features()

    # This file remains for compatibility with offline tools. The LMDB marker
    # above is authoritative and startup/Info reconcile this mirror after a
    # crash between the two persistence steps.
    try_write_latest_block(latest_block, self.client.raw_driver.storage_home)

    # unset current_block_meta & cleanup
    self.merkle_root_hash = None
    self.current_block_rewards = {}

    retain_height = 0
    if self.pruning_enabled:
        if self.current_block_meta["height"] > self.blocks_to_keep:
            # CometBFT keeps this height and every later block.
            retain_height = self.current_block_meta["height"] - self.blocks_to_keep

    report_check_tx_rejections(self, height=self.current_block_meta["height"])
    self.current_block_meta = None

    return ResponseCommit(retain_height=retain_height)

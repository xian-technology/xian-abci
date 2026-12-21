from xian.execution_policy import after_commit
from xian.methods.check_tx import report_check_tx_rejections
from xian.utils.block import stage_latest_block, try_write_latest_block


async def commit(self, *, consensus_block_id: str | None = None) -> None:
    def stage_marker():
        return stage_latest_block(
            self.client.raw_driver,
            block_hash=self.merkle_root_hash,
            height=self.current_block_meta["height"],
            nanos=self.current_block_meta["nanos"],
            consensus_block_id=consensus_block_id,
        )

    latest_block = self._block_session.commit(self.state_root_cache, stage_marker)
    # Exit 86 after the last height this build can run (the block is durable).
    self.upgrade_warned_at = after_commit(
        self.client.raw_driver, latest_block["height"], self.upgrade_warned_at
    )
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

    report_check_tx_rejections(self, height=self.current_block_meta["height"])
    self.current_block_meta = None

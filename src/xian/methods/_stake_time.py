"""Anchor one bounded batch of staking clocks in a successor block."""

from collections.abc import Mapping

from xian.methods._time_batch import is_clock_integer, process_time_batch

TIME_ANCHOR_HEAD = "validator_penalties.time_anchor_head"
TIME_ANCHOR_JOBS = "validator_penalties.time_anchor_jobs:"
SYSTEM_STAKE_TIME_SENDER = "__stake_time_driver__"


def _readable_job(value) -> bool:
    return isinstance(value, Mapping) and is_clock_integer(value.get("height"), 0)


def validate_anchor_changes(changes) -> None:
    """Refuse patched records that no later block could read. Deleting one is a repair."""
    head = changes.get(TIME_ANCHOR_HEAD)
    if head is not None and not is_clock_integer(head, 1):
        raise ValueError(f"invalid staking time-anchor record {TIME_ANCHOR_HEAD}")
    for key, value in changes.items():
        if key.startswith(TIME_ANCHOR_JOBS) and value is not None and not _readable_job(value):
            raise ValueError(f"invalid staking time-anchor record {key}")


def anchor_batch_due(get, height: int) -> bool:
    """Whether this block runs a batch. Raises on records it cannot read."""
    head = get(TIME_ANCHOR_HEAD)
    if head is None:
        return False
    if not is_clock_integer(head, 1):
        raise RuntimeError("invalid staking time-anchor queue head")
    job = get(TIME_ANCHOR_JOBS + str(head))
    if not _readable_job(job):
        raise RuntimeError("invalid staking time-anchor queue job")
    return job["height"] < height


def require_readable_anchors(changes, get) -> None:
    """Check the queue the next block reads, including records already on chain."""
    if any(key == TIME_ANCHOR_HEAD or key.startswith(TIME_ANCHOR_JOBS) for key in changes):
        anchor_batch_due(lambda key: changes[key] if key in changes else get(key), height=0)


def maybe_process_time_anchors(self, *, height: int) -> None:
    """Read only the head; the contract enforces one shared 32-unit budget.

    Same-height jobs cannot start their own clock. Evidence processing has already
    run, but pending penalty jobs must not block timing-only anchor updates.
    """
    if not anchor_batch_due(self.client.raw_driver.get, height):
        return
    process_time_batch(
        self,
        height=height,
        contract="validator_penalties",
        sender=SYSTEM_STAKE_TIME_SENDER,
        signature="stake-time-anchor-batch",
        stage="finalize_stake_time_anchor",
        message="Processed staking time-anchor batch",
    )

"""Initialize and advance the canonical immutable successor-time registry."""

from xian.methods._time_batch import process_time_batch

PREFIX = "time_checkpoints."
MARKERS = ("protocol_version", "keeper_ready", "queue_head")
_MAX_INTEGER = 2**63 - 1  # the native application reads these as i64


def _integer(value, minimum):
    return type(value) is int and minimum <= value <= _MAX_INTEGER


# What every block must be able to read. A patch may write nothing else.
_READABLE = {
    "protocol_version": lambda value: type(value) is int and value == 1,
    "keeper_ready": lambda value: type(value) is bool,
    "queue_head": lambda value: _integer(value, 0),
    "job_heights": lambda value: _integer(value, 1),
    "job_next": lambda value: _integer(value, 0),
}


def validate_checkpoint_changes(changes):
    """Refuse patched records that no later block could read.

    Deleting a job is a repair. The three markers exist together or not at all.
    """
    deleted = [name for name in MARKERS if changes.get(PREFIX + name, ...) is None]
    if deleted and len(deleted) != len(MARKERS):
        raise ValueError("time-checkpoint markers can only be deleted together")
    for key, value in changes.items():
        readable = _READABLE.get(key.removeprefix(PREFIX).partition(":")[0])
        if key.startswith(PREFIX) and readable and value is not None and not readable(value):
            raise ValueError(f"invalid time-checkpoint record {key}")


def checkpoint_batch_due(get, height):
    """Whether this block runs a batch. Raises on records it cannot read."""
    version, ready, head = markers = [get(PREFIX + name) for name in MARKERS]
    if markers == [None, None, None]:
        # Universal runtimes may run a genesis without this optional service.
        # Consumers themselves refuse custody until the service is ready.
        return False
    if not (_READABLE["protocol_version"](version) and _READABLE["keeper_ready"](ready)):
        raise RuntimeError("invalid time-checkpoint protocol/readiness marker")
    if not _READABLE["queue_head"](head):
        raise RuntimeError("invalid time-checkpoint queue head")
    if head == 0:
        return not ready
    requested_height = get(f"{PREFIX}job_heights:{head}")
    if not _READABLE["job_heights"](requested_height):
        raise RuntimeError("invalid time-checkpoint requested height")
    return not ready or requested_height < height


def require_readable_queue(changes, get):
    """Check the queue the next block reads, including records already on chain."""
    if any(key.startswith(PREFIX) for key in changes):
        checkpoint_batch_due(lambda key: changes[key] if key in changes else get(key), height=0)


def maybe_process_time_checkpoints(self, *, height):
    """One bounded trusted call before paid custody; no callbacks or scans."""
    if checkpoint_batch_due(self.client.raw_driver.get, height):
        process_time_batch(
            self,
            height=height,
            contract="time_checkpoints",
            sender="__time_checkpoints__",
            signature="time-checkpoint-batch",
            stage="finalize_time_checkpoints",
            message="Processed immutable time-checkpoint batch",
        )

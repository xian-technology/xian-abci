"""Verify the copied application database for a native Malachite checkpoint."""

from pathlib import Path

from contracting.storage.lmdb_environment import standalone_environment
from xian_vm_core import StateRootTree, schedule_check_genesis, schedule_protocol_at

from xian.evidence_policy import validate_committed_evidence_policy
from xian.execution_policy import CommittedReader, committed_schedule_text, require_runnable
from xian.malachite_application import committed_block_id
from xian.state_root import HASHED_NODE_KEYS, HASHED_NODE_PREFIXES
from xian.utils.block import get_committed_latest_block


class _ReadonlyState(CommittedReader):
    def keys(self, prefix):
        raw_prefix = prefix.encode()
        after = None
        while True:
            page, more = self.environment.key_page(raw_prefix, after or raw_prefix, after, 1024)
            yield from (key.decode() for key in page)
            if not more:
                return
            after = page[-1]


def inspect_malachite_lmdb(lmdb: Path) -> dict:
    """Recompute a native checkpoint from the copied LMDB without writing to it."""
    if not (lmdb / "data.mdb").is_file():
        raise ValueError("snapshot is missing its Xian LMDB")
    with standalone_environment(lmdb, readonly=True, lock=False) as environment:
        state = _ReadonlyState(environment)
        schedule = committed_schedule_text(state)
        schedule_check_genesis(schedule, checkpoint=True)
        validate_committed_evidence_policy(state)
        checkpoint = get_committed_latest_block(state)
        block_id = committed_block_id(state)
        if checkpoint["height"] <= 0 or not block_id:
            raise ValueError("snapshot requires a committed Malachite block")
        root = StateRootTree.from_storage(
            environment, list(HASHED_NODE_KEYS), list(HASHED_NODE_PREFIXES)
        ).root_hash
        if root != bytes.fromhex(checkpoint["hash"]):
            raise ValueError("snapshot application root mismatch")
        # A snapshot this build cannot run on is refused like a restart (exit 86).
        require_runnable(schedule, checkpoint["height"])
        return {
            "height": checkpoint["height"],
            "app_hash": root.hex(),
            "block_id": block_id.hex(),
            "time_nanos": checkpoint["nanos"],
            "protocol": schedule_protocol_at(schedule, checkpoint["height"]),
        }

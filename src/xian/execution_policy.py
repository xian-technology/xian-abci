"""The chain's execution schedule (``__execution_policy``): the protocol each
height runs under.

vm-core owns the schedule's format and every rule (``xian_vm_core.schedule_*``).
A schedule crosses as its stored text, the exact bytes LMDB holds for the key.
This module reads and writes that text and turns vm-core's answers into node
behaviour: the startup refusal, the stop after the last height this build can
run, and the governed protocol changes at the end of a block.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import xian_vm_core
from contracting.storage.lmdb_environment import (
    DEFAULT_ENVIRONMENT_POOL,
    standalone_environment,
)
from loguru import logger
from xian_runtime_types.encoding import decode, encode

from xian.evidence_policy import committed_marker_height

VM_EXECUTION_MODE = "xian_vm_v2"
# The node <-> VM interface (vm-core `XIAN_VM_HOST_API_REVISION`): what this
# node calls in xian_vm_core. The VM bumps it whenever any of that changes
# signature or semantics; the node starts only on an exact match. Not part of
# the chain's execution schedule.
VM_HOST_API_REVISION = "xvm-host-api-3"
EXECUTION_POLICY_KEY = "__execution_policy"
LATEST_BLOCK_KEY = "__latest_block"
GOVERNANCE_CONTRACT = "governance"
# A new chain runs the newest released protocol of this build from height 1.
GENESIS_PROTOCOL = xian_vm_core.NEWEST_RELEASE_PROTOCOL
# The exit status of a node that cannot run the next height.
PROTOCOL_STOP_EXIT_CODE = xian_vm_core.runtime_info(VM_EXECUTION_MODE)["protocol_stop_exit_code"]
# How often a node that runs on toward an upgrade it does not support warns.
UPGRADE_WARNING_INTERVAL = 1_000
_MAX_PROPOSAL_ID = 2**64 - 1
_RECORD_FIELDS = ("kind", "status", "protocol", "activation_height", "components")


@dataclass(frozen=True, slots=True)
class ScheduleLimits:
    """The genesis-fixed lead floor and cancel cutoff of a new chain's schedule."""

    min_lead_blocks: int
    cancel_cutoff_blocks: int


PUBLIC_SCHEDULE_LIMITS = ScheduleLimits(min_lead_blocks=10_000, cancel_cutoff_blocks=1_000)


class ProtocolStop(SystemExit):
    """This build cannot run the next height: the node exits with status 86."""

    def __init__(self, message: str):
        super().__init__(PROTOCOL_STOP_EXIT_CODE)
        self.message = message


def stop_for_protocol(message: str):
    logger.error(f"protocol stop: {message}")
    raise ProtocolStop(message)


def initial_schedule_text(limits: ScheduleLimits = PUBLIC_SCHEDULE_LIMITS) -> str:
    return xian_vm_core.initial_schedule_json(
        GENESIS_PROTOCOL,
        min_lead_blocks=limits.min_lead_blocks,
        cancel_cutoff_blocks=limits.cancel_cutoff_blocks,
    )


def schedule_text(value) -> str:
    """The stored text of a schedule object read from state."""
    if value is None:
        raise ValueError("the execution schedule is missing")
    return encode(value)


_SCHEDULE_FIELDS = ("version", "min_lead_blocks", "cancel_cutoff_blocks", "entries")
_ENTRY_FIELDS = ("from_height", "protocol", "components", "proposal_id")
_COMPONENT_FIELDS = tuple(xian_vm_core.protocol_components(GENESIS_PROTOCOL))


def _in_field_order(value, fields):
    """``value`` with ``fields`` first, in that order; other keys follow, so
    vm-core still refuses them."""
    if not isinstance(value, Mapping):
        return value
    known = {name: value[name] for name in fields if name in value}
    return known | {name: item for name, item in value.items() if name not in fields}


def canonical_schedule_text(value) -> str:
    """The stored text of a schedule object whose fields arrive in another
    order: dict query responses (``/execution_schedule``) sort their keys."""
    schedule = _in_field_order(value, _SCHEDULE_FIELDS)
    if isinstance(schedule, dict) and isinstance(schedule.get("entries"), list):
        entries = [_in_field_order(entry, _ENTRY_FIELDS) for entry in schedule["entries"]]
        for entry in entries:
            if isinstance(entry, dict) and "components" in entry:
                entry["components"] = _in_field_order(entry["components"], _COMPONENT_FIELDS)
        schedule["entries"] = entries
    return schedule_text(schedule)


def write_schedule(driver, text: str) -> None:
    # json.loads keeps the field order, so the stored bytes are the text.
    driver.set(EXECUTION_POLICY_KEY, json.loads(text))


class CommittedReader:
    """Committed values of an LMDB environment or snapshot (``get(bytes)``)."""

    def __init__(self, environment):
        self.environment = environment

    def value_from_disk(self, key: str):
        raw = self.environment.get(key.encode())
        return None if raw is None else decode(raw, vm_profile=VM_EXECUTION_MODE)


def committed_schedule_text(driver) -> str:
    """The committed schedule's text; ``driver`` reads committed values."""
    return schedule_text(driver.value_from_disk(EXECUTION_POLICY_KEY))


def committed_height(driver) -> int:
    from xian.utils.block import get_committed_latest_block

    return get_committed_latest_block(driver)["height"]


def next_protocol(driver) -> int:
    """The protocol of the next height under the committed schedule.

    Readonly calls (simulations, contract views) run under it; ``ValueError``
    carries the stop message when this build does not implement it.
    """
    text = committed_schedule_text(driver)
    return xian_vm_core.schedule_protocol_for(text, committed_height(driver) + 1)


def stop_message(text: str, height: int) -> str | None:
    """Why this build cannot run on after committing ``height``, or None."""
    return xian_vm_core.schedule_status(text, height)["stop"]


def require_runnable(text: str, height: int) -> None:
    """Exit with the protocol stop when the next height is not runnable."""
    message = stop_message(text, height)
    if message is not None:
        stop_for_protocol(message)


def block_protocol(driver, height: int) -> int:
    """The protocol block ``height`` runs under: the committed schedule's."""
    return xian_vm_core.schedule_protocol_for(committed_schedule_text(driver), height)


def after_commit(driver, height: int, warned_at: int | None) -> int | None:
    """Stop after committing the last height this build can run; warn ahead.

    ``warned_at`` is the height of the last upgrade warning: it repeats at
    most every ``UPGRADE_WARNING_INTERVAL`` blocks. Returns the new one.
    """
    status = xian_vm_core.schedule_status(committed_schedule_text(driver), height)
    if status["stop"] is not None:
        stop_for_protocol(status["stop"])
    if not status["upgrade_required"]:
        return None
    if warned_at is not None and height - warned_at < UPGRADE_WARNING_INTERVAL:
        return warned_at
    upgrade = status["next_upgrade"]
    supported = ", ".join(str(protocol) for protocol in status["supported_protocols"])
    logger.warning(
        f"protocol {upgrade['protocol']} activates at height {upgrade['from_height']}; "
        f"this build supports protocols {supported}; install a release that "
        f"supports protocol {upgrade['protocol']}"
    )
    return height


def genesis_schedule_text(genesis: Mapping) -> str:
    state = genesis.get("abci_genesis", genesis)
    entries = state.get("genesis", []) if isinstance(state, Mapping) else []
    schedules = [
        entry.get("value")
        for entry in entries
        if isinstance(entry, Mapping) and entry.get("key") == EXECUTION_POLICY_KEY
    ]
    if len(schedules) != 1:
        raise ValueError("genesis must contain exactly one execution policy")
    return schedule_text(schedules[0])


def validate_genesis_execution_policy(genesis: Mapping, *, checkpoint=False):
    xian_vm_core.schedule_check_genesis(genesis_schedule_text(genesis), checkpoint=checkpoint)
    state = genesis.get("abci_genesis", genesis)
    entries = state.get("genesis", [])
    if any(
        row.get("key") == "__runtime_features.zk" and row.get("value") is not False
        for row in entries
    ):
        raise ValueError("historical release required for a legacy zk-enabled genesis")
    from xian.account_registry import validate_account_genesis
    from xian.matrict import validate_genesis

    accounts = validate_account_genesis(state, checkpoint=checkpoint)
    validate_genesis(state, accounts, checkpoint=checkpoint)
    return accounts


def _read_raw(path: Path, keys: tuple[bytes, ...]) -> tuple[list[bytes | None], int]:
    """Raw values of ``keys`` and the entry count, without creating or resizing storage."""
    values = []
    entries = 0
    for key in keys:
        existing = DEFAULT_ENVIRONMENT_POOL.read_existing_value(path, key)
        if existing is None:
            with standalone_environment(path, readonly=True, lock=False) as env:
                existing = env.get_with_entries(key)
        raw, entries = existing
        values.append(raw)
    return values, entries


def persisted_schedule(storage_home: Path) -> tuple[str, int] | None:
    """The stored schedule text and committed height of existing state, or
    None for empty state. Inspects without creating directories."""
    path = Path(storage_home) / "lmdb"
    if not (path / "data.mdb").exists():
        return None
    (raw, marker), entries = _read_raw(
        path, (EXECUTION_POLICY_KEY.encode(), LATEST_BLOCK_KEY.encode())
    )
    if entries == 0:
        return None
    if raw is None:
        raise ValueError("the execution schedule is missing")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid persisted execution schedule") from exc
    xian_vm_core.schedule_check_genesis(text, checkpoint=True)
    height = (
        0
        if marker is None
        else committed_marker_height(decode(marker, vm_profile=VM_EXECUTION_MODE))
    )
    return text, height


def validate_persisted_execution_policy(storage_home: Path) -> bool:
    """Refuse state this build cannot run on (exit 86); True when state exists."""
    persisted = persisted_schedule(storage_home)
    if persisted is None:
        return False
    require_runnable(*persisted)
    return True


def initialize_execution_policy(storage_home: Path, genesis: Mapping) -> None:
    """Write the genesis schedule into empty state before ContractingClient
    commits its local helpers."""
    if validate_persisted_execution_policy(storage_home):
        return
    path = Path(storage_home) / "lmdb"
    path.mkdir(parents=True, exist_ok=True)
    encoded = genesis_schedule_text(genesis).encode()
    with standalone_environment(path) as env:
        if not env.write_if_empty([(EXECUTION_POLICY_KEY.encode(), encoded)]):
            raise ValueError("state changed during execution policy initialization")


def _record_value(value):
    """A governance value as JSON: str, int, bool, None, dict and list map to
    themselves; any other type (decimal, datetime, bytes, ...) to null."""
    if value is None or isinstance(value, (str, bool)) or type(value) is int:
        return value
    if type(value) is dict:
        return {key: _record_value(item) for key, item in value.items()}
    if type(value) is list:
        return [_record_value(item) for item in value]
    return None


def _marked_proposals(driver, height: int) -> list[int]:
    prefix = f"{GOVERNANCE_CONTRACT}.protocol_changes:{height}:"
    ids = []
    for key, marked in driver.items(prefix).items():
        proposal = key[len(prefix) :]
        if marked is True and proposal.isascii() and proposal.isdigit():
            if int(proposal) <= _MAX_PROPOSAL_ID:
                ids.append(int(proposal))
    return ids


def _proposal_record(driver, proposal_id: int) -> str:
    record = {
        field: _record_value(driver.get_var(GOVERNANCE_CONTRACT, "proposals", [proposal_id, field]))
        for field in _RECORD_FIELDS
    }
    return json.dumps(record, separators=(",", ":"))


def apply_protocol_changes(driver, height: int) -> None:
    """Apply the protocol proposals governance approved in block ``height``.

    Reads the block's working state. Writes the changed schedule and the
    proposals' statuses; refusal reasons go to the log only.
    """
    ids = _marked_proposals(driver, height)
    if not ids:
        return
    text = schedule_text(driver.get(EXECUTION_POLICY_KEY))
    governed, statuses, refusals = xian_vm_core.schedule_apply_governance(
        text,
        height=height,
        records=[(proposal_id, _proposal_record(driver, proposal_id)) for proposal_id in ids],
    )
    for proposal_id, reason in refusals:
        logger.warning(f"protocol proposal {proposal_id} refused: {reason}")
    if governed != text:
        write_schedule(driver, governed)
    for proposal_id, status in statuses:
        driver.set_var(GOVERNANCE_CONTRACT, "proposals", [proposal_id, "status"], status)

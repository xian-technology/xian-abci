from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from contracting import constants as contracting_constants
from contracting.storage.driver import Driver
from xian_accounts import Ed25519Account
from xian_runtime_types.encoding import decode, encode
from xian_vm_core import schedule_check_genesis

from xian.account_registry import RegistryPolicy, validate_policy_change
from xian.checkpoint_validation import canonical_hex
from xian.constants import Constants
from xian.evidence_policy import (
    EVIDENCE_POLICY_KEY,
    evidence_checkpoint_height,
    evidence_checkpoint_nanos,
    validate_genesis_evidence_policy,
    validated_checkpoint_policy,
)
from xian.execution_policy import (
    EXECUTION_POLICY_KEY,
    VM_EXECUTION_MODE,
    genesis_schedule_text,
    persisted_schedule,
    schedule_text,
    stop_message,
    validate_genesis_execution_policy,
)
from xian.fee_policy import (
    CHI_MINIMUMS_KEY,
    CHI_RATE_KEY,
    FEE_POLICY_KEY,
    TxFeePolicy,
    validated_chi_rate,
)
from xian.genesis_builder import hash_state_changes
from xian.malachite_application import validate_checkpoint_submission, validate_genesis_checkpoint
from xian.matrict import validate_checkpoint_identity
from xian.state_root import (
    compute_driver_state_root,
    compute_exported_state_root,
    exported_state_items,
    is_consensus_state_key,
)
from xian.utils.block import (
    LATEST_BLOCK_DEFAULT,
    get_latest_block_hash,
    get_latest_block_height,
    get_latest_block_nanos,
    stage_latest_block,
    try_write_latest_block,
)
from xian.validator_keys import ValidatorSuite, validate_persisted_validator_suite


def fetch_filebased_state(
    *,
    storage_home: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    # Contract values and the durable block marker must share one read snapshot.
    with Driver(vm_profile=VM_EXECUTION_MODE, storage_home=storage_home) as driver:
        state = driver.items()
    contract_state = {key: value for key, value in state.items() if not key.startswith("__")}
    run_state = {key: value for key, value in state.items() if key.startswith("__")}
    return contract_state, run_state


def _hashed_run_state_entries(run_state: dict[str, Any], nonce_prefix: str) -> list[dict]:
    # Hashed run-state entries other than nonces (execution policy, runtime
    # features) travel in the genesis list, exactly as the app hash sees them.
    return [
        {"key": key, "value": value}
        for key, value in run_state.items()
        if value is not None
        and key.startswith("__")
        and is_consensus_state_key(key)
        and not key.startswith(nonce_prefix)
    ]


def build_exported_state(
    *,
    founder_private_key: str | None,
    contract_state: dict[str, Any],
    run_state: dict[str, Any],
    latest_block_hash: bytes | None = None,
    latest_block_height: int | None = None,
    latest_block_nanos: int | None = None,
    storage_home: Path | None = None,
) -> dict[str, Any]:
    schedule_check_genesis(schedule_text(run_state.get(EXECUTION_POLICY_KEY)), checkpoint=True)
    latest_app_hash = _given_or_stored(latest_block_hash, get_latest_block_hash, storage_home)
    block_height = _given_or_stored(latest_block_height, get_latest_block_height, storage_home)
    block_nanos = _given_or_stored(latest_block_nanos, get_latest_block_nanos, storage_home)

    exported_state = {
        "hash": "",
        "number": block_height,
        "nanos": block_nanos,
        "origin": {
            "signature": "",
            "sender": "",
        },
        "genesis": [],
    }

    nonce_prefix = f"__n{contracting_constants.INDEX_SEPARATOR}"
    nonces = [
        {"key": key[len(nonce_prefix) :], "value": value}
        for key, value in run_state.items()
        if key.startswith(nonce_prefix)
    ]
    nonces = sorted(nonces, key=lambda item: item["key"])

    for key, value in contract_state.items():
        if value is not None:
            exported_state["genesis"].append({"key": key, "value": value})
    exported_state["genesis"].extend(_hashed_run_state_entries(run_state, nonce_prefix))

    exported_state["genesis"] = sorted(
        exported_state["genesis"],
        key=lambda item: item["key"],
    )
    exported_state["nonces"] = nonces
    state_root = compute_exported_state_root(exported_state)
    if latest_app_hash and latest_app_hash != state_root:
        raise ValueError("exported state root does not match latest block app hash")
    exported_state["hash"] = state_root.hex()

    if founder_private_key:
        exported_state["origin"] = _signed_origin(founder_private_key, exported_state["genesis"])

    return exported_state


def _given_or_stored(value, read_stored, storage_home: Path | None):
    return value if value is not None else read_stored(storage_home)


def _signed_origin(founder_private_key: str, genesis: list[dict]) -> dict[str, str]:
    founder_wallet = Ed25519Account(founder_private_key)
    return {
        "signature": founder_wallet.sign_msg(hash_state_changes(genesis)),
        "sender": founder_wallet.public_key,
    }


def _checkpoint_block_id(record: dict, height: int) -> str | None:
    # Older application-only exports have no consensus identifier. Never
    # infer it from the application hash, which can repeat across blocks.
    if "consensus_block_id" not in record:
        return None
    if height == 0:
        raise ValueError("genesis cannot have a consensus block ID")
    return canonical_hex(record["consensus_block_id"], "consensus block ID")


def export_state(
    *,
    output_dir: Path,
    founder_private_key: str | None = None,
    storage_home: Path | None = None,
    output_filename: str = "exported_state.json",
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    contract_state, run_state = fetch_filebased_state(storage_home=storage_home)
    latest_block = run_state.get(Constants.LATEST_BLOCK_KEY)
    if run_state.get(FEE_POLICY_KEY) is not None:
        validated_checkpoint_policy(run_state.get(EVIDENCE_POLICY_KEY), latest_block)
    elif latest_block is None:
        latest_block = LATEST_BLOCK_DEFAULT
    exported_state = build_exported_state(
        founder_private_key=founder_private_key,
        contract_state=contract_state,
        run_state=run_state,
        latest_block_hash=bytes.fromhex(latest_block["hash"]),
        latest_block_height=latest_block["height"],
        latest_block_nanos=latest_block["nanos"],
        storage_home=storage_home,
    )

    block_id = _checkpoint_block_id(latest_block, latest_block["height"])
    if block_id is not None:
        exported_state["consensus_block_id"] = block_id

    output_path = output_dir / output_filename
    output_path.write_text(encode(exported_state, vm_profile=VM_EXECUTION_MODE), encoding="utf-8")
    return output_path


def load_exported_state(path: Path) -> dict[str, Any]:
    return decode(path.read_text(encoding="utf-8"), vm_profile=VM_EXECUTION_MODE)


def _import_state_writes(exported_state: dict[str, Any]) -> dict[str, Any]:
    writes: dict[str, Any] = {}
    for key, value in exported_state_items(exported_state):
        if key in writes:
            raise ValueError(f"exported state contains duplicate key: {key}")
        if not is_consensus_state_key(key):
            raise ValueError(f"exported state contains non-consensus key: {key}")
        writes[key] = value
    return writes


@dataclass(frozen=True)
class PreparedStateImport:
    state_root: bytes
    writes: dict[str, Any]
    height: int
    nanos: int
    consensus_block_id: str | None


def _validate_node_snapshot(
    prepared: PreparedStateImport, accounts: RegistryPolicy | None, genesis: dict
) -> None:
    """Apply the node's startup checks before publishing or replacing anything."""
    read = prepared.writes.get
    validate_checkpoint_identity(read, genesis)
    if prepared.height == 0:
        validate_genesis_checkpoint(prepared.state_root, prepared.nanos, genesis)
    initial = validate_genesis_execution_policy(genesis)
    validate_policy_change(initial, accounts, read("__runtime_features.zk"))
    validate_persisted_validator_suite(read, ValidatorSuite.from_genesis(genesis))
    # Fees can change under governance. Check the effective records together.
    TxFeePolicy.from_chain_state(read(FEE_POLICY_KEY), read(CHI_MINIMUMS_KEY))
    validated_chi_rate(read(CHI_RATE_KEY))
    validate_checkpoint_submission(read)


def prepare_state_import(
    exported_state: dict[str, Any], *, reference_genesis: dict | None = None
) -> PreparedStateImport:
    """Validate source state without opening or modifying destination storage."""
    accounts = validate_genesis_execution_policy(exported_state, checkpoint=True)
    height = evidence_checkpoint_height(exported_state)
    # The restored node must be able to run the height after the checkpoint.
    stop = stop_message(genesis_schedule_text(exported_state), height)
    if stop is not None:
        raise ValueError(stop)
    evidence_policy = validate_genesis_evidence_policy(exported_state)
    state_root = compute_exported_state_root(exported_state)
    advertised_hash = bytes.fromhex(exported_state.get("hash", ""))
    if advertised_hash != state_root:
        raise ValueError("exported state root mismatch")
    prepared = PreparedStateImport(
        state_root=state_root,
        writes=_import_state_writes(exported_state),
        height=height,
        nanos=evidence_checkpoint_nanos(exported_state, evidence_policy),
        consensus_block_id=_checkpoint_block_id(exported_state, height),
    )
    if reference_genesis is not None:
        _validate_node_snapshot(prepared, accounts, reference_genesis)
    return prepared


def import_state(
    *,
    exported_state: dict[str, Any],
    storage_home: Path | None = None,
) -> dict[str, Any]:
    return _commit_prepared_state(prepare_state_import(exported_state), storage_home)


def _commit_prepared_state(
    prepared: PreparedStateImport, storage_home: Path | None
) -> dict[str, Any]:
    """Install validated writes and check the destination root before committing."""
    resolved_storage_home = Path(storage_home) if storage_home else None
    # Existing state must be current state (never rewrite another format).
    persisted_schedule(resolved_storage_home or contracting_constants.STORAGE_HOME)

    with Driver(vm_profile=VM_EXECUTION_MODE, storage_home=resolved_storage_home) as driver:
        # Replace stale keys and imported state in one atomic LMDB transaction.
        # Flushing first would destroy the previous state if import fails.
        driver.apply_writes({key: None for key in driver.keys_from_disk()})
        driver.apply_writes(prepared.writes)
        latest_block = stage_latest_block(
            driver,
            block_hash=prepared.state_root,
            height=prepared.height,
            nanos=prepared.nanos,
            consensus_block_id=prepared.consensus_block_id,
        )
        # State and its authoritative commit marker must become visible together.
        # Info reconciles the JSON mirror from this marker after import/restart.
        if compute_driver_state_root(driver) != prepared.state_root:
            raise ValueError("imported state root mismatch")
        driver.commit()
    try_write_latest_block(latest_block, resolved_storage_home)

    return {
        "height": prepared.height,
        "app_hash": prepared.state_root.hex(),
        "nanos": prepared.nanos,
        "keys_imported": len(prepared.writes),
    }

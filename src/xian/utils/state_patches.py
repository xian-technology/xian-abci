from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from contracting.artifacts import build_contract_artifacts
from contracting.runtime_features import RUNTIME_FEATURE_STATE_PREFIX
from contracting.storage.driver import XIAN_VM_V1_IR_KEY
from contracting.storage.lmdb_environment import validate_storage_key
from loguru import logger
from xian_runtime_types.encoding import decode_wire_numbers, loads_wire_json
from xian_vm_core import contract_import_failure, module_load_failure_json

from xian.account_registry import (
    POLICY_KEY,
    RegistryPolicy,
    validate_policy_change,
    validate_transition_budget,
)
from xian.evidence_policy import EVIDENCE_POLICY_KEY, UNBONDING_PERIOD_KEY, validated_unbonding_days
from xian.execution_policy import EXECUTION_POLICY_KEY, GOVERNANCE_CONTRACT, VM_EXECUTION_MODE
from xian.fee_policy import (
    CHI_MINIMUMS_KEY,
    CHI_RATE_KEY,
    FEE_POLICY_KEY,
    ChiMinimums,
    TxFeePolicy,
    validated_chi_rate,
)
from xian.methods._stake_time import require_readable_anchors, validate_anchor_changes
from xian.methods._time_checkpoints import require_readable_queue, validate_checkpoint_changes
from xian.runtime_features import require_runtime_feature_support, runtime_feature_change
from xian.utils.encoding import hash_bytes
from xian.validator_keys import CONSENSUS_VALIDATORS_KEY

STATE_PATCH_BUNDLE_VERSION = 1
DEFAULT_GOVERNANCE_CONTRACT = GOVERNANCE_CONTRACT
# Records only the node writes, or that are fixed at genesis.
NODE_KEYS = {
    EXECUTION_POLICY_KEY: "patch the protected execution policy",
    "validators.consensus_key_type": "change the validator authority suite",
    CONSENSUS_VALIDATORS_KEY: "patch the node's consensus validator record",
    EVIDENCE_POLICY_KEY: "patch the protected evidence policy",
}
PATCH_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{2,127}$")


def resolve_state_patch_dir(constants) -> Path:
    return constants.NODE_HOME / "config" / "state-patches"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _hash_text(value: str) -> str:
    hash_obj = hash_bytes(value.encode("utf-8"))
    if isinstance(hash_obj, bytes):
        return hash_obj.hex()
    return hash_obj


def _canonical_change(change: dict[str, Any]) -> dict[str, Any]:
    return {
        "comment": change.get("comment", ""),
        "key": change["key"],
        "value": change["value"],
    }


def build_contract_artifacts_from_source(
    change: dict[str, Any],
) -> tuple[str, str]:
    contract_name = change["key"].split(".", 1)[0]
    try:
        artifacts = build_contract_artifacts(
            module_name=contract_name,
            source=change["value"],
            vm_profile=VM_EXECUTION_MODE,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid source patch for {change['key']}: {exc}") from exc
    return (
        artifacts["source"],
        artifacts["vm_ir_json"],
    )


def _patched_code(changes) -> dict[str, str]:
    """The generated IR of each contract whose source the expanded changes replace."""
    suffix = f".{XIAN_VM_V1_IR_KEY}"
    return {
        change["key"].removesuffix(suffix): change["value"]
        for change in changes
        if change["key"].endswith(suffix)
    }


def _import_failure(code: dict[str, str], read_ir) -> str | None:
    """Why no call of a patched contract could prepare its imports, such as a cycle."""

    def ir(contract: str) -> str | None:
        value = code[contract] if contract in code else read_ir(contract)
        return value if isinstance(value, str) else None

    failures = (contract_import_failure(contract, ir) for contract in sorted(code))
    return next((failure for failure in failures if failure is not None), None)


def _validate_patched_code(code: dict[str, str]) -> None:
    """Refuse source that no call could load, whatever the chain holds."""
    for contract, ir in code.items():
        if (failure := module_load_failure_json(ir)) is not None:
            raise ValueError(
                f"invalid source patch for {contract}.__source__: contract cannot load: {failure}"
            )
    if (failure := _import_failure(code, lambda _: None)) is not None:
        raise ValueError(f"invalid source patch: {failure}")


def _validate_patched_keys(bundle_file: Path, key: str) -> None:
    """Refuse a change whose writes LMDB cannot store: it would fail at Commit."""
    contract_name, _, variable = key.partition(".")
    written = [key]
    if variable.startswith("__source__."):
        raise ValueError(f"{bundle_file} must patch source at contract_name.__source__")
    if variable == "__source__":
        written.append(f"{contract_name}.{XIAN_VM_V1_IR_KEY}")
    for written_key in written:
        try:
            validate_storage_key(written_key)
        except ValueError as exc:
            raise ValueError(f"{bundle_file}: {exc}") from exc


def _is_node_record(key: str) -> bool:
    """Whether only the node writes this key, such as a nonce. Governance decides
    the fee policy, the chi minimums and the runtime features."""
    return (
        key.startswith("__")
        and key not in (FEE_POLICY_KEY, CHI_MINIMUMS_KEY)
        and not key.startswith(RUNTIME_FEATURE_STATE_PREFIX)
    )


def _validate_patch_key(bundle_file: Path, key: str) -> None:
    """Refuse a key no bundle may write."""
    from xian.matrict import FLAG, ID, POOL

    if key in (FLAG, ID, "currency.balances:" + POOL) or key.startswith(
        (POOL + ".", "currency.approvals:" + POOL + ":")
    ):
        raise ValueError(
            f"{bundle_file} cannot patch immutable native XIAN pool identity or ledger"
        )
    if key.startswith("_accounts.") and key != POLICY_KEY:
        raise ValueError(f"{bundle_file} cannot patch account registry records or code")
    if key in NODE_KEYS:
        raise ValueError(f"{bundle_file} cannot {NODE_KEYS[key]}")
    if _is_node_record(key):
        raise ValueError(f"{bundle_file} cannot patch {key!r}, a record of the node")
    if key.endswith(".__code__"):
        raise ValueError(f"{bundle_file} cannot patch __code__ directly; use __source__")
    if key.endswith(f".{XIAN_VM_V1_IR_KEY}"):
        raise ValueError(f"{bundle_file} cannot patch {XIAN_VM_V1_IR_KEY} directly; use __source__")
    _validate_patched_keys(bundle_file, key)


def _validate_patch_value(bundle_file: Path, key: str, value: Any) -> None:
    """Refuse a fee policy, chi rate or runtime feature that genesis and the
    node's readers would reject.

    Every node reads these from the activation block on, so an invalid value
    would be committed and then halt the chain for good.
    """
    try:
        if key == POLICY_KEY:
            RegistryPolicy.parse(value)
        elif key == UNBONDING_PERIOD_KEY:
            validated_unbonding_days(value)
        elif key == FEE_POLICY_KEY:
            TxFeePolicy.from_state(value)
        elif key == CHI_MINIMUMS_KEY:
            ChiMinimums.from_state(value)
        elif key == CHI_RATE_KEY:
            validated_chi_rate(value)
        elif key.startswith(RUNTIME_FEATURE_STATE_PREFIX):
            runtime_feature_change(key, value)
    except ValueError as exc:
        raise ValueError(f"{bundle_file}: {exc}") from exc


def _validate_fee_changes(changes, read_value):
    """Check the combined policy, including any cap changed in this same bundle."""
    if changes.keys().isdisjoint((FEE_POLICY_KEY, CHI_MINIMUMS_KEY)):
        return

    def effective(key):
        return changes[key] if key in changes else read_value(key)

    TxFeePolicy.from_chain_state(effective(FEE_POLICY_KEY), effective(CHI_MINIMUMS_KEY))


def _validate_authority_changes(read_var, changes, read_value=None):
    _validate_fee_changes(changes, read_value)
    decoded = decode_wire_numbers(changes)
    require_readable_queue(decoded, read_value)
    require_readable_anchors(decoded, read_value)
    zk_key = f"{RUNTIME_FEATURE_STATE_PREFIX}zk"
    treasury_changes = any(key.startswith("currency.__") for key in changes)
    if (treasury_changes or FEE_POLICY_KEY in changes) and read_var(
        "__runtime_features", "matrict"
    ) is True:
        if treasury_changes or changes[FEE_POLICY_KEY]["tx_fee_mode"] != "paid_metered":
            raise ValueError("the native XIAN pool requires canonical currency and paid metering")
    protected = any(key.startswith(("validators.", "validator_key_proofs.")) for key in changes)
    if not protected and changes.keys().isdisjoint((POLICY_KEY, zk_key, FEE_POLICY_KEY)):
        return
    value = read_var("_accounts", "policy")
    current = RegistryPolicy.parse(value) if value is not None else None
    candidate = (
        RegistryPolicy.parse(decode_wire_numbers(changes[POLICY_KEY]))
        if POLICY_KEY in changes
        else current
    )
    if (
        candidate is not None
        and candidate.version == 2
        and (current is None or current.version != 2)
    ):
        raise ValueError("strict account activation requires a coordinated network upgrade")
    zk = changes[zk_key] if zk_key in changes else read_var("__runtime_features", "zk")
    validate_policy_change(current, candidate, zk)
    if candidate is not None and (POLICY_KEY in changes or FEE_POLICY_KEY in changes):
        fees = changes.get(FEE_POLICY_KEY)
        if FEE_POLICY_KEY not in changes:
            fees = read_value(FEE_POLICY_KEY)
        validate_transition_budget(candidate, fees)
    if protected and (
        (current is not None and current.version == 2)
        or read_var("validators", "consensus_key_type") == "ml_dsa_65"
    ):
        raise ValueError("governed patches cannot rewrite validator authority in hardened state")


def _require_runtime_feature_support(bundle: StatePatchBundle) -> None:
    """Refuse to activate a runtime feature this node cannot execute.

    Raising before the block's state root halts this node at the activation
    block with its committed state untouched; once the operator installs the
    missing support, the node replays the block.
    """
    require_runtime_feature_support(
        dict(
            runtime_feature_change(change["key"], change["value"])
            for change in bundle.changes
            if change["key"].startswith(RUNTIME_FEATURE_STATE_PREFIX)
        )
    )


def _normalize_change(bundle_file: Path, raw_change: object) -> dict[str, Any]:
    if not isinstance(raw_change, dict):
        raise ValueError(f"{bundle_file} contains a non-object patch change")
    key = raw_change.get("key")
    if not isinstance(key, str) or key == "":
        raise ValueError(f"{bundle_file} contains a patch change with no key")
    # The bundle hash sorts object keys recursively. LMDB preserves their
    # order, so apply that same canonical representation on every validator.
    value = loads_wire_json(_canonical_json(raw_change.get("value")))
    return {"key": key, "value": value, "comment": raw_change.get("comment", "")}


def _normalize_changes(bundle_file: Path, changes: object) -> list[dict[str, Any]]:
    """The changes as the bundle hash covers them, whatever a release thinks of them."""
    if not isinstance(changes, list) or len(changes) == 0:
        raise ValueError(f"{bundle_file} must define a non-empty changes list")
    normalized_changes: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for raw_change in changes:
        change = _normalize_change(bundle_file, raw_change)
        if change["key"] in seen_keys:
            raise ValueError(f"{bundle_file} contains duplicate key {change['key']!r}")
        seen_keys.add(change["key"])
        normalized_changes.append(change)
    return normalized_changes


def _validate_changes(bundle_file: Path, changes: list[dict[str, Any]]) -> None:
    """Refuse changes that this release would not apply."""
    decoded = {change["key"]: decode_wire_numbers(change["value"]) for change in changes}
    for change in changes:
        key = change["key"]
        _validate_patch_key(bundle_file, key)
        # Generated IR embeds this comment as text. Displaying an object would
        # depend on field order even though the approval hash sorts object keys.
        if key.partition(".")[2] == "__source__" and not isinstance(change["comment"], str):
            raise ValueError(f"{bundle_file} requires a plain text comment for {key}")
        _validate_patch_value(bundle_file, key, decoded[key])
    try:
        validate_checkpoint_changes(decoded)
        validate_anchor_changes(decoded)
    except ValueError as exc:
        raise ValueError(f"{bundle_file}: {exc}") from exc


def _expanded_changes(
    changes: tuple[dict[str, Any], ...], artifacts=build_contract_artifacts_from_source
) -> tuple[dict[str, Any], ...]:
    """The changes with normalized source and generated IR, as execution commits them."""
    expanded: list[dict[str, Any]] = []
    for change in changes:
        expanded.append(dict(change))
        contract_name, _, variable = change["key"].partition(".")
        if variable == "__source__":
            normalized_source, vm_ir_json = artifacts(change)
            expanded[-1]["value"] = normalized_source
            expanded.append(
                {
                    "key": f"{contract_name}.{XIAN_VM_V1_IR_KEY}",
                    "value": vm_ir_json,
                    "comment": f"Persisted VM IR for {change['comment']}",
                }
            )
    return tuple(sorted(expanded, key=lambda item: item["key"]))


def _bundle_identity(bundle_file: Path, payload: dict[str, Any]) -> tuple[str, int]:
    version = payload.get("version")
    if type(version) is not int or version != STATE_PATCH_BUNDLE_VERSION:
        raise ValueError(f"{bundle_file} has unsupported state patch bundle version")
    patch_id = payload.get("patch_id")
    if not isinstance(patch_id, str) or not PATCH_ID_PATTERN.fullmatch(patch_id):
        raise ValueError(f"{bundle_file} has invalid patch_id")
    activation_height = payload.get("activation_height")
    if type(activation_height) is not int or activation_height <= 0:
        raise ValueError(f"{bundle_file} must set a positive activation_height")
    return patch_id, activation_height


def _bundle_target(
    bundle_file: Path, payload: dict[str, Any], default_governance_contract: str
) -> tuple[str, str | None]:
    governance_contract = payload.get("governance_contract", default_governance_contract)
    if not isinstance(governance_contract, str) or governance_contract == "":
        raise ValueError(f"{bundle_file} has invalid governance_contract")
    chain_id = payload.get("chain_id")
    if chain_id is not None and (not isinstance(chain_id, str) or chain_id == ""):
        raise ValueError(f"{bundle_file} has invalid chain_id")
    return governance_contract, chain_id


def _hash_from_bundle_payload(payload: dict[str, Any]) -> str:
    canonical_changes = sorted(
        (_canonical_change(change) for change in payload["changes"]),
        key=lambda item: item["key"],
    )
    canonical_payload = {
        "activation_height": payload["activation_height"],
        "chain_id": payload.get("chain_id"),
        "changes": canonical_changes,
        "governance_contract": payload["governance_contract"],
        "patch_id": payload["patch_id"],
        "summary": payload.get("summary", ""),
        "uri": payload.get("uri", ""),
        "version": payload["version"],
    }
    return _hash_text(_canonical_json(canonical_payload))


@dataclass(frozen=True, slots=True)
class StatePatchBundle:
    patch_id: str
    activation_height: int
    governance_contract: str
    bundle_hash: str
    summary: str
    uri: str
    chain_id: str | None
    changes: tuple[dict[str, Any], ...]
    # None for a file the chain records as applied: it is identified by its hash
    # and neither judged nor compiled again.
    applied_changes: tuple[dict[str, Any], ...] | None
    file_path: str

    def to_inventory_record(self) -> dict[str, Any]:
        return {
            "patch_id": self.patch_id,
            "activation_height": self.activation_height,
            "governance_contract": self.governance_contract,
            "bundle_hash": self.bundle_hash,
            "summary": self.summary,
            "uri": self.uri,
            "chain_id": self.chain_id,
            "change_count": len(self.changes),
            "file_path": self.file_path,
        }


@dataclass(frozen=True, slots=True)
class ScheduledPatchRecord:
    patch_id: str
    proposal_id: int
    bundle_hash: str
    activation_height: int
    governance_contract: str
    summary: str
    uri: str
    emergency: bool
    status: str

    def to_dict(self, *, local_bundle: StatePatchBundle | None) -> dict[str, Any]:
        return {
            "patch_id": self.patch_id,
            "proposal_id": self.proposal_id,
            "bundle_hash": self.bundle_hash,
            "activation_height": self.activation_height,
            "governance_contract": self.governance_contract,
            "summary": self.summary,
            "uri": self.uri,
            "emergency": self.emergency,
            "status": self.status,
            "local_bundle_available": local_bundle is not None,
            "local_file_path": None if local_bundle is None else local_bundle.file_path,
        }


def _execution_hash(record: ScheduledPatchRecord, changes: tuple[dict[str, Any], ...]) -> str:
    canonical_payload = {
        "activation_height": record.activation_height,
        "bundle_hash": record.bundle_hash,
        "changes": sorted(map(_canonical_change, changes), key=lambda item: item["key"]),
        "emergency": record.emergency,
        "governance_contract": record.governance_contract,
        "patch_id": record.patch_id,
        "proposal_id": record.proposal_id,
    }
    return _hash_text(_canonical_json(canonical_payload))


@dataclass(frozen=True, slots=True)
class PatchExecution:
    record: ScheduledPatchRecord
    bundle: StatePatchBundle
    execution_hash: str
    applied_changes: tuple[dict[str, Any], ...]

    def to_payload_dict(self) -> dict[str, Any]:
        return {
            "patch_id": self.record.patch_id,
            "proposal_id": self.record.proposal_id,
            "bundle_hash": self.record.bundle_hash,
            "execution_hash": self.execution_hash,
            "activation_height": self.record.activation_height,
            "governance_contract": self.record.governance_contract,
            "summary": self.record.summary,
            "uri": self.record.uri,
            "emergency": self.record.emergency,
            "changes": [dict(change) for change in self.applied_changes],
        }


class StatePatchManager:
    def __init__(
        self,
        raw_driver,
        *,
        chain_id: str | None = None,
        governance_contract: str = DEFAULT_GOVERNANCE_CONTRACT,
    ):
        self.raw_driver = raw_driver
        self.chain_id = chain_id
        self.governance_contract = governance_contract
        self.local_bundles: dict[str, StatePatchBundle] = {}
        self.loaded = False

    def load_patches(self, patch_path: str | Path) -> None:
        path = Path(patch_path)
        if not path.exists():
            logger.info("No state patch bundle path found at {}", path)
            self.local_bundles = {}
            self.loaded = True
            return

        bundle_files = [path] if path.is_file() else sorted(path.glob("*.json"))
        bundles: dict[str, StatePatchBundle] = {}
        try:
            for bundle_file in bundle_files:
                bundle = self._load_bundle_file(bundle_file)
                if bundle.patch_id in bundles:
                    raise ValueError(f"duplicate patch_id '{bundle.patch_id}' in bundle inventory")
                bundles[bundle.patch_id] = bundle
        except Exception:
            self.local_bundles = {}
            self.loaded = False
            logger.exception("Error loading state patch bundles from {}", path)
            raise

        self.local_bundles = bundles
        self.loaded = True
        logger.info(
            "Loaded {} local state patch bundle(s) from {}",
            len(self.local_bundles),
            path,
        )

    def _require_loaded(self) -> None:
        if not self.loaded:
            raise RuntimeError("State patch bundle inventory is not loaded")

    def _load_bundle_file(self, bundle_file: Path) -> StatePatchBundle:
        payload = loads_wire_json(bundle_file.read_bytes())
        patch_id, activation_height = _bundle_identity(bundle_file, payload)
        governance_contract, chain_id = _bundle_target(
            bundle_file, payload, self.governance_contract
        )
        normalized_changes = tuple(_normalize_changes(bundle_file, payload.get("changes")))

        bundle_hash = _hash_from_bundle_payload(
            {
                "version": payload["version"],
                "patch_id": patch_id,
                "activation_height": activation_height,
                "governance_contract": governance_contract,
                "chain_id": chain_id,
                "summary": payload.get("summary", ""),
                "uri": payload.get("uri", ""),
                "changes": normalized_changes,
            }
        )

        return StatePatchBundle(
            patch_id=patch_id,
            activation_height=activation_height,
            governance_contract=governance_contract,
            bundle_hash=bundle_hash,
            summary=payload.get("summary", ""),
            uri=payload.get("uri", ""),
            chain_id=chain_id,
            changes=normalized_changes,
            applied_changes=(
                None
                if self._is_applied(patch_id, bundle_hash)
                else self._judged_changes(bundle_file, normalized_changes)
            ),
            file_path=str(bundle_file.resolve()),
        )

    def _patch_field(self, patch_id: str, name: str) -> Any:
        return self.raw_driver.get_var(self.governance_contract, "patches", [patch_id, name])

    def _is_applied(self, patch_id: str, bundle_hash: str) -> bool:
        """Whether committed state records that exactly this bundle was applied."""
        return (
            self.raw_driver is not None
            and self._patch_field(patch_id, "status") == "applied"
            and self._patch_field(patch_id, "bundle_hash") == bundle_hash
        )

    @staticmethod
    def _judged_changes(bundle_file: Path, changes: tuple[dict[str, Any], ...]):
        """Compile at inventory load so an invalid program fails before activation."""
        _validate_changes(bundle_file, list(changes))
        expanded = _expanded_changes(changes)
        _validate_patched_code(_patched_code(expanded))
        return expanded

    def get_local_bundle_inventory(self) -> list[dict[str, Any]]:
        self._require_loaded()
        return [
            bundle.to_inventory_record()
            for bundle in sorted(self.local_bundles.values(), key=lambda item: item.patch_id)
        ]

    def _read_scheduled_patch_records(
        self,
        *,
        height: int,
        include_applied: bool,
    ) -> list[ScheduledPatchRecord]:
        if self.raw_driver is None:
            return []

        prefix = f"{self.governance_contract}.scheduled_patches:{height}:"
        scheduled_items = self.raw_driver.items(prefix)
        records: list[ScheduledPatchRecord] = []
        for key, scheduled in scheduled_items.items():
            if not scheduled:
                continue
            patch_id = key[len(prefix) :]
            status = self.raw_driver.get_var(
                self.governance_contract, "patches", [patch_id, "status"]
            )
            if status not in {"approved", "applied"}:
                continue
            if status == "applied" and not include_applied:
                continue
            proposal_id = self.raw_driver.get_var(
                self.governance_contract, "patches", [patch_id, "proposal_id"]
            )
            bundle_hash = self.raw_driver.get_var(
                self.governance_contract, "patches", [patch_id, "bundle_hash"]
            )
            activation_height = self.raw_driver.get_var(
                self.governance_contract,
                "patches",
                [patch_id, "activation_height"],
            )
            summary = (
                self.raw_driver.get_var(self.governance_contract, "patches", [patch_id, "summary"])
                or ""
            )
            uri = (
                self.raw_driver.get_var(self.governance_contract, "patches", [patch_id, "uri"])
                or ""
            )
            emergency = bool(
                self.raw_driver.get_var(
                    self.governance_contract, "patches", [patch_id, "emergency"]
                )
            )
            if not isinstance(proposal_id, int):
                raise ValueError(f"missing proposal_id for governed state patch {patch_id}")
            if not isinstance(bundle_hash, str) or bundle_hash == "":
                raise ValueError(f"missing bundle_hash for governed state patch {patch_id}")
            if activation_height != height:
                raise ValueError(
                    f"governed state patch {patch_id} has inconsistent activation height"
                )
            records.append(
                ScheduledPatchRecord(
                    patch_id=patch_id,
                    proposal_id=proposal_id,
                    bundle_hash=bundle_hash,
                    activation_height=activation_height,
                    governance_contract=self.governance_contract,
                    summary=summary,
                    uri=uri,
                    emergency=emergency,
                    status=status,
                )
            )

        records.sort(key=lambda item: item.patch_id)
        return records

    def get_scheduled_patch_inventory(self, height: int) -> list[dict[str, Any]]:
        self._require_loaded()
        records = self._read_scheduled_patch_records(
            height=height,
            include_applied=True,
        )
        return [
            record.to_dict(local_bundle=self.local_bundles.get(record.patch_id))
            for record in records
        ]

    def _validate_bundle_against_record(
        self,
        bundle: StatePatchBundle,
        record: ScheduledPatchRecord,
    ) -> None:
        if bundle.bundle_hash != record.bundle_hash:
            raise ValueError(
                f"state patch bundle hash mismatch for {record.patch_id}: "
                f"local={bundle.bundle_hash} governed={record.bundle_hash}"
            )
        if bundle.activation_height != record.activation_height:
            raise ValueError(f"state patch activation height mismatch for {record.patch_id}")
        if bundle.governance_contract != record.governance_contract:
            raise ValueError(f"state patch governance contract mismatch for {record.patch_id}")
        if bundle.chain_id is not None and self.chain_id != bundle.chain_id:
            raise ValueError(f"state patch {record.patch_id} targets chain_id {bundle.chain_id!r}")

    def _recorded_changes(
        self,
        bundle: StatePatchBundle,
        record: ScheduledPatchRecord,
        system_receipt: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], ...]:
        """What an applied bundle wrote, proven by the recorded execution hash.

        This release may compile a source differently from the one that applied
        it. The block's system receipt holds what was written then.
        """
        written = {
            entry["key"]: entry["value"] for entry in (system_receipt or {}).get("state", ())
        }

        def recorded(change: dict[str, Any]) -> tuple[str, str]:
            contract_name = change["key"].partition(".")[0]
            return written[change["key"]], written[f"{contract_name}.{XIAN_VM_V1_IR_KEY}"]

        execution_hash = self._patch_field(record.patch_id, "execution_hash")
        for artifacts in (recorded, build_contract_artifacts_from_source):
            try:
                changes = _expanded_changes(bundle.changes, artifacts)
            except (KeyError, ValueError):
                continue
            if _execution_hash(record, changes) == execution_hash:
                return changes
        raise ValueError(
            f"cannot reproduce applied state patch {record.patch_id}: the block has no system "
            "receipt with its code, and this release compiles the source differently. "
            "Use the release that applied it"
        )

    def _build_executions(
        self,
        *,
        height: int,
        include_applied: bool,
        system_receipt: dict[str, Any] | None = None,
    ) -> list[PatchExecution]:
        self._require_loaded()

        records = self._read_scheduled_patch_records(
            height=height,
            include_applied=include_applied,
        )
        executions: list[PatchExecution] = []
        for record in records:
            bundle = self.local_bundles.get(record.patch_id)
            if bundle is None:
                raise FileNotFoundError(
                    f"missing local state patch bundle for approved patch {record.patch_id}"
                )
            self._validate_bundle_against_record(bundle, record)
            applied_changes = bundle.applied_changes
            if applied_changes is None:
                applied_changes = self._recorded_changes(bundle, record, system_receipt)
            executions.append(
                PatchExecution(
                    record=record,
                    bundle=bundle,
                    execution_hash=_execution_hash(record, applied_changes),
                    applied_changes=applied_changes,
                )
            )
        return executions

    def build_applied_patches_for_block(
        self, height: int, system_receipt: dict[str, Any] | None = None
    ) -> tuple[str | None, list[dict[str, Any]]]:
        executions = self._build_executions(
            height=height, include_applied=True, system_receipt=system_receipt
        )
        if not executions:
            return None, []
        aggregate_hash = _hash_text(
            _canonical_json([execution.execution_hash for execution in executions])
        )
        return aggregate_hash, [execution.to_payload_dict() for execution in executions]

    def _apply_single_bundle(self, execution: PatchExecution) -> None:
        logger.info(
            "Applying governed state patch {} from {}",
            execution.record.patch_id,
            execution.bundle.file_path,
        )
        changes = {entry["key"]: entry["value"] for entry in execution.bundle.changes}
        _validate_authority_changes(self.raw_driver.get_var, changes, self.raw_driver.get)
        for change in execution.applied_changes:
            self.raw_driver.set(change["key"], decode_wire_numbers(change["value"]))

    def _refuse_import_failure(self, execution: PatchExecution) -> bool:
        """Reject a patch whose new code no call could run with the current state.

        A deployment after the vote can cause this, so it must not stop the chain.
        """

        def read_ir(contract: str) -> Any:
            return self.raw_driver.get(f"{contract}.{XIAN_VM_V1_IR_KEY}")

        patch_id = execution.record.patch_id
        failure = _import_failure(_patched_code(execution.applied_changes), read_ir)
        if failure is None:
            return False
        logger.error("Governed state patch {} is rejected, not applied: {}", patch_id, failure)
        self.raw_driver.set_var(
            self.governance_contract, "patches", [patch_id, "status"], "rejected"
        )
        return True

    def _mark_patch_applied(
        self,
        execution: PatchExecution,
        *,
        height: int,
        nanos: int,
        block_hash: str | None,
    ) -> None:
        self.raw_driver.set_var(
            self.governance_contract,
            "patches",
            [execution.record.patch_id, "status"],
            "applied",
        )
        self.raw_driver.set_var(
            self.governance_contract,
            "patches",
            [execution.record.patch_id, "applied_block_height"],
            height,
        )
        self.raw_driver.set_var(
            self.governance_contract,
            "patches",
            [execution.record.patch_id, "applied_block_hash"],
            block_hash,
        )
        self.raw_driver.set_var(
            self.governance_contract,
            "patches",
            [execution.record.patch_id, "applied_at_nanos"],
            nanos,
        )
        self.raw_driver.set_var(
            self.governance_contract,
            "patches",
            [execution.record.patch_id, "execution_hash"],
            execution.execution_hash,
        )

    def apply_patches_for_block(
        self,
        height: int,
        nanos: int,
        *,
        block_hash: str | None = None,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        executions = self._build_executions(height=height, include_applied=False)
        if not executions:
            return None, []

        for execution in executions:
            _require_runtime_feature_support(execution.bundle)
        applied = []
        for execution in executions:
            if self._refuse_import_failure(execution):
                continue
            self._apply_single_bundle(execution)
            self._mark_patch_applied(
                execution,
                height=height,
                nanos=nanos,
                block_hash=block_hash,
            )
            applied.append(execution)
        if not applied:
            return None, []

        aggregate_hash = _hash_text(
            _canonical_json([execution.execution_hash for execution in applied])
        )
        logger.info(
            "Applied {} governed state patch bundle(s) for block {}",
            len(applied),
            height,
        )
        return aggregate_hash, [execution.to_payload_dict() for execution in applied]

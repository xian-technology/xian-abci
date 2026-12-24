"""The node's native VM runtime: the startup checks that the installed
vm-core and compiler implement the node's execution and admission rules,
and the VM context of an external call. Transactions run in Rust
(``xian_vm_core.BlockExecutor`` for blocks, ``execute_tx`` for one call)."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from xian.execution_policy import VM_EXECUTION_MODE, VM_HOST_API_REVISION

# The launch protocol. This node release replays chains from genesis, so the
# VM must implement it; every later height's protocol comes from the schedule.
LAUNCH_PROTOCOL = 1


@dataclass(frozen=True, slots=True)
class VmRuntime:
    runtime_info: dict[str, Any] | None = None

    @property
    def mode(self) -> str:
        return VM_EXECUTION_MODE


class ContractPreparationError(ValueError):
    """A contract cannot run in current chain state; the message is canonical."""


@lru_cache(maxsize=1)
def _load_vm_runtime_bindings():
    try:
        import xian_vm_core
    except ImportError as exc:  # pragma: no cover - exercised via unit tests
        raise ValueError(
            "execution engine 'xian_vm_v2' requires the native "
            "'xian-tech-vm-core' package to be installed"
        ) from exc
    return xian_vm_core


def build_vm_runtime() -> VmRuntime:
    bindings = _load_vm_runtime_bindings()
    runtime_info = bindings.runtime_info(VM_EXECUTION_MODE)
    if runtime_info.get("vm_profile") != VM_EXECUTION_MODE:
        raise ValueError(
            "xian_vm_v2 native runtime reported an unexpected vm_profile: "
            f"{runtime_info.get('vm_profile')!r}"
        )
    if LAUNCH_PROTOCOL not in runtime_info.get("supported_protocols", ()):
        raise ValueError(
            f"native runtime does not support protocol {LAUNCH_PROTOCOL}: "
            f"it supports {runtime_info.get('supported_protocols')!r}"
        )

    validate_admission_runtimes(runtime_info)
    _validate_host_api(runtime_info)
    return VmRuntime(runtime_info=runtime_info)


def _validate_host_api(runtime_info: dict) -> None:
    # Wheels with the same execution and admission revisions can expose different host APIs.
    revision = runtime_info.get("host_api_revision")
    if revision != VM_HOST_API_REVISION:
        raise ValueError(
            f"native VM host API revision {revision!r} does not match the node's "
            f"{VM_HOST_API_REVISION!r}. Install the 'xian-tech-vm-core' build "
            "this node release requires before starting the node."
        )


_LOADED = object()


def validate_admission_runtimes(runtime_info: dict, *, compiler=_LOADED) -> None:
    """Check that the standalone compiler admits contracts as the VM does."""
    if compiler is _LOADED:
        import xian_compiler_core as compiler
    revisions = compiler.compiler_version().get("admission_revisions") or {}
    expected = runtime_info.get("compiler_admission_revision")
    if revisions.get(VM_EXECUTION_MODE) != expected:
        raise ValueError(
            "native compiler admission revision does not match the VM: "
            f"{revisions.get(VM_EXECUTION_MODE)!r} != {expected!r}"
        )


def vm_call_context(
    *,
    sender: str,
    contract_name: str,
    function_name: str,
    kwargs: dict[str, Any],
    environment: dict[str, Any],
) -> dict[str, Any]:
    """The VM context of an external call from ``sender`` in ``environment``
    (the executor reads the owner itself). A submission's name is in it when
    it is text, as in a block."""
    name = kwargs.get("name") if contract_name == "submission" else None
    return {
        "signer": sender,
        "caller": sender,
        "this": contract_name,
        "entry": (contract_name, function_name),
        "submission_name": name if isinstance(name, str) else None,
        "now": environment.get("now"),
        "block_num": environment.get("block_num"),
        "block_hash": environment.get("block_hash"),
        "chain_id": environment.get("chain_id"),
        "__input_hash": environment.get("__input_hash"),
    }

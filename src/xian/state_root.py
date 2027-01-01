from __future__ import annotations

from base64 import b64encode
from collections.abc import Iterable
from typing import Any

from contracting import constants as contracting_constants
from contracting.runtime_features import RUNTIME_FEATURE_STATE_PREFIX
from contracting.storage.lmdb_environment import validate_storage_key
from xian_vm_core import StateRootTree, state_root_leaf_hash, stored_value_bytes

from xian.constants import Constants
from xian.evidence_policy import EVIDENCE_POLICY_KEY
from xian.execution_policy import EXECUTION_POLICY_KEY
from xian.fee_policy import CHI_MINIMUMS_KEY, FEE_POLICY_KEY

# The fee policy and runtime features change execution results, so they are
# hashed like contract state; other double-underscore keys are node-local.
HASHED_NODE_KEYS = (
    EXECUTION_POLICY_KEY,
    FEE_POLICY_KEY,
    CHI_MINIMUMS_KEY,
    EVIDENCE_POLICY_KEY,
    Constants.MATRICT_POOL_ID_KEY,
)
HASHED_NODE_PREFIXES = (
    f"__n{contracting_constants.INDEX_SEPARATOR}",
    RUNTIME_FEATURE_STATE_PREFIX,
)
EMPTY_STATE_ROOT = StateRootTree().root_hash
# A stored JSON null reads as an absent key.
_ABSENT = (None, b"null")


def is_consensus_state_key(key: str) -> bool:
    return (
        not key.startswith("__") or key in HASHED_NODE_KEYS or key.startswith(HASHED_NODE_PREFIXES)
    )


def stored_bytes(value: Any) -> bytes | None:
    """The bytes ``Driver.set`` stores for ``value`` (written in Rust, as
    ``BlockState.write_value`` writes them); None deletes the key."""
    return stored_value_bytes(value)


def _leaf_hash(key: str, stored: bytes | None) -> bytes | None:
    """The leaf of a hashed ``key`` stored as ``stored``; None when absent."""
    if stored in _ABSENT:
        return None
    if not isinstance(stored, bytes):
        raise TypeError("state root leaves hash stored bytes")
    return state_root_leaf_hash(key, stored)


def _v2_storage(driver):
    storage = driver.committed_storage()
    if storage is None:
        raise ValueError(
            "the state root reads V2 storage; V1 state is verified by its pinned runtime"
        )
    return storage


class StateRootCache:
    """The consensus state root (``xian_vm_core.StateRootTree``, defined in
    vm-core's ``state_root.rs``) and the leaves staged for the current block.

    A leaf commits to a hashed key and the exact bytes LMDB stores for it.
    """

    def __init__(self, items: Iterable[tuple[str, Any]] = ()):
        self._tree = StateRootTree()
        self._staged_old_leaf_hashes: dict[str, bytes | None] = {}
        self.rebuild(items)

    @classmethod
    def from_driver(cls, driver) -> "StateRootCache":
        cache = cls()
        cache.rebuild_from_driver(driver)
        return cache

    @property
    def root_hash(self) -> bytes:
        return self._tree.root_hash

    def inclusion_proof(self, key: str, committed: bytes) -> str:
        proof = self._tree.inclusion_proof(key, committed)
        if proof is None or self._staged_old_leaf_hashes:
            raise ValueError("committed state proof unavailable")
        return b64encode(proof).decode("ascii")

    @property
    def leaf_count(self) -> int:
        return len(self._tree)

    def rebuild(self, items: Iterable[tuple[str, Any]]) -> bytes:
        """Rebuild from ``(key, value)`` items, each value as the driver would store it."""
        self.rollback()
        leaves = []
        for key, value in items:
            if not isinstance(key, str):
                raise TypeError("state root keys must be strings")
            leaf = _leaf_hash(key, stored_bytes(value)) if is_consensus_state_key(key) else None
            if leaf is not None:
                leaves.append((key, leaf))
        self._tree = StateRootTree.from_leaves(leaves)
        return self.root_hash

    def rebuild_from_driver(self, driver) -> bytes:
        """Rebuild from the driver's committed bytes (read in Rust) and its pending bytes."""
        environment, _ = _v2_storage(driver)
        self.rollback()
        self._tree = StateRootTree.from_storage(
            environment, list(HASHED_NODE_KEYS), list(HASHED_NODE_PREFIXES)
        )
        for key, stored in driver.pending_stored_items():
            if is_consensus_state_key(key):
                self._set_leaf_hash(key, _leaf_hash(key, stored))
        return self.root_hash

    def prepare_driver(self, driver) -> bytes:
        """Stage the driver's exact pending bytes without copying the block into Python."""
        _, overlay = _v2_storage(driver)
        if self._staged_old_leaf_hashes:
            self.rollback()
        return self._tree.prepare_overlay(overlay, HASHED_NODE_KEYS, HASHED_NODE_PREFIXES)

    def prepare(self, writes: Iterable[tuple[str, bytes | None]]) -> bytes:
        """Stage a block's pending writes as ``(key, stored bytes)`` (None deletes),
        the bytes Commit will store (``Driver.pending_stored_items``); any order."""
        self.rollback()
        writes = list(writes)
        # Commit persists every pending key, hashed or node-local. A key LMDB
        # cannot store is refused here, before the block has a state root.
        for key, _ in writes:
            if not isinstance(key, str):
                raise TypeError("state root keys must be strings")
            validate_storage_key(key)
        for key, stored in writes:
            if not is_consensus_state_key(key):
                continue
            new_leaf_hash = _leaf_hash(key, stored)
            old_leaf_hash = self._tree.leaf_hash(key)
            if old_leaf_hash == new_leaf_hash:
                continue
            self._staged_old_leaf_hashes[key] = old_leaf_hash
            self._set_leaf_hash(key, new_leaf_hash)
        return self.root_hash

    def commit(self) -> None:
        self._tree.commit()
        self._staged_old_leaf_hashes.clear()

    def rollback(self) -> None:
        self._tree.rollback()
        if not self._staged_old_leaf_hashes:
            return
        for key, old_leaf_hash in reversed(list(self._staged_old_leaf_hashes.items())):
            self._set_leaf_hash(key, old_leaf_hash)
        self._staged_old_leaf_hashes.clear()

    def _set_leaf_hash(self, key: str, leaf_hash: bytes | None) -> None:
        if leaf_hash is None:
            self._tree.remove(key)
        else:
            self._tree.set_leaf(key, leaf_hash)


def merkle_root_from_items(items: Iterable[tuple[str, Any]]) -> bytes:
    return StateRootCache(items).root_hash


def compute_driver_state_root(driver) -> bytes:
    return StateRootCache.from_driver(driver).root_hash


def exported_nonce_items(exported_state: dict[str, Any]) -> list[tuple[str, Any]]:
    """The stored nonce entries of an export or genesis: each ``nonces`` key
    is the stored key without its ``__n.`` prefix (``xian-export-state``)."""
    nonce_prefix = f"__n{contracting_constants.INDEX_SEPARATOR}"
    return [
        (f"{nonce_prefix}{nonce['key']}", nonce["value"])
        for nonce in exported_state.get("nonces", [])
    ]


def exported_state_items(
    exported_state: dict[str, Any],
) -> list[tuple[str, Any]]:
    items: list[tuple[str, Any]] = [
        (entry["key"], entry["value"]) for entry in exported_state.get("genesis", [])
    ]
    return items + exported_nonce_items(exported_state)


def compute_exported_state_root(exported_state: dict[str, Any]) -> bytes:
    return merkle_root_from_items(exported_state_items(exported_state))

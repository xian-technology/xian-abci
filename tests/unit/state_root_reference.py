"""Reference state root (``xian-state-root-v4``) in plain Python, as a test oracle.

A leaf commits to a hashed key and the exact bytes LMDB stores for it (the V2
stored encoding the Python and Rust encoders write byte-identically). Each key
has a 256-bit path, a hash of the key; bit ``d`` of the path (most significant
bit first) chooses the side at depth ``d``. The root follows the definition:
an empty set hashes to EMPTY, one entry to its leaf hash, more entries to the
node hash of the subsets on either side. A stored JSON ``null`` reads as an
absent key. The node's root must equal this one.
"""

from __future__ import annotations

import hashlib

from contracting import constants as contracting_constants
from contracting.runtime_features import RUNTIME_FEATURE_STATE_PREFIX
from xian_runtime_types.encoding import encode

from xian.constants import Constants
from xian.evidence_policy import EVIDENCE_POLICY_KEY
from xian.execution_policy import EXECUTION_POLICY_KEY
from xian.fee_policy import CHI_MINIMUMS_KEY, FEE_POLICY_KEY

VERSION = "xian-state-root-v4"
EMPTY = hashlib.sha256(f"{VERSION}:empty".encode()).digest()
LEAF = f"{VERSION}:leaf:".encode()
NODE = f"{VERSION}:node:".encode()
PATH = f"{VERSION}:path:".encode()
ABSENT = (None, b"null")


def is_hashed(key: str) -> bool:
    return (
        key == EVIDENCE_POLICY_KEY
        or key == EXECUTION_POLICY_KEY
        or not key.startswith("__")
        or key.startswith(f"__n{contracting_constants.INDEX_SEPARATOR}")
        or key in (FEE_POLICY_KEY, CHI_MINIMUMS_KEY, Constants.MATRICT_POOL_ID_KEY)
        or key.startswith(RUNTIME_FEATURE_STATE_PREFIX)
    )


def _framed(payload: bytes) -> bytes:
    return len(payload).to_bytes(8, "big") + payload


def stored(value) -> bytes:
    return encode(value).encode()


def leaf_hash(key: str, stored_bytes: bytes) -> bytes:
    return hashlib.sha256(LEAF + _framed(key.encode()) + _framed(stored_bytes)).digest()


def path(key: str) -> bytes:
    return hashlib.sha256(PATH + key.encode()).digest()


def _bit(key_path: bytes, depth: int) -> int:
    return key_path[depth // 8] >> (7 - depth % 8) & 1


def subtree_hash(entries: list[tuple[bytes, bytes]], depth: int = 0) -> bytes:
    """The hash of ``(path, leaf)`` entries whose paths share ``depth`` bits."""
    if not entries:
        return EMPTY
    if len(entries) == 1:
        return entries[0][1]
    sides = ([], [])
    for entry in entries:
        sides[_bit(entry[0], depth)].append(entry)
    return hashlib.sha256(
        NODE + subtree_hash(sides[0], depth + 1) + subtree_hash(sides[1], depth + 1)
    ).digest()


def root_of_stored(entries) -> tuple[bytes, int]:
    """(root, leaf count) of ``(key, stored bytes or None)`` entries."""
    leaves = {
        key: leaf_hash(key, raw) for key, raw in entries if raw not in ABSENT and is_hashed(key)
    }
    return subtree_hash([(path(key), leaf) for key, leaf in leaves.items()]), len(leaves)


def root_of_items(items) -> bytes:
    """Root of ``(key, Python value)`` items, stored with the V2 encoder."""
    entries = [(key, None if value is None else stored(value)) for key, value in items]
    return root_of_stored(entries)[0]


def driver_root(driver) -> tuple[bytes, int]:
    """(root, leaf count) of the driver's committed bytes with its pending bytes on top."""
    environment = driver.committed_storage()[0]
    merged = {key.decode("utf-8"): raw for key, raw in environment.items(b"")}
    merged.update(driver.pending_stored_items())
    return root_of_stored(sorted(merged.items()))

"""Bounded manifest reads for the offline application backup catalog."""

from __future__ import annotations

import json
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from loguru import logger

from xian.checkpoint_validation import canonical_hex
from xian.log_safety import error_fields, safe_text
from xian.services.snapshot_limits import SnapshotLimits
from xian.services.snapshot_publication import MANIFEST_SUFFIX, is_version, sidecar, version_path

CATALOG_ARCHIVE_PATTERN = "*.tar.gz"


def json_bytes(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


@dataclass(frozen=True)
class SnapshotRecord:
    path: Path
    manifest_path: Path
    height: int
    format: int
    chunks: int
    app_hash_hex: str
    snapshot_hash_hex: str
    chunk_size: int
    metadata_bytes: bytes
    created_at: str


def _integer(payload: dict, key: str, minimum: int = 1) -> int:
    value = payload.get(key)
    if type(value) is not int or value < minimum:
        raise ValueError(f"invalid manifest {key}")
    return value


def _validate_metadata(record: SnapshotRecord, chain_id: str) -> None:
    metadata = json.loads(record.metadata_bytes)
    if not isinstance(metadata, dict):
        raise ValueError("invalid manifest metadata")
    expected = {
        "chain_id": chain_id,
        "height": record.height,
        "app_hash": record.app_hash_hex,
        "snapshot_format_version": record.format,
        "archive_sha256": record.snapshot_hash_hex,
        "chunk_size": record.chunk_size,
    }
    for field, value in expected.items():
        if json_bytes(metadata.get(field)) != json_bytes(value):
            raise ValueError(f"snapshot manifest {field} mismatch")
    canonical_hex(metadata.get("exported_state_sha256"), "manifest exported state checksum")
    if metadata.get("consensus_block_id") is not None:
        canonical_hex(metadata["consensus_block_id"], "manifest block ID")
    # Earlier manifests predate the protocol and consensus block ID fields.
    if "protocol" in metadata:
        _integer(metadata, "protocol")
    if not isinstance(metadata.get("execution_schedule", metadata.get("execution_policy")), dict):
        raise ValueError("invalid manifest execution schedule")


def _parse(payload: object, path: Path, manifest: Path, chain_id: str) -> SnapshotRecord:
    if not isinstance(payload, dict) or payload.get("archive_name") != path.name:
        raise ValueError("manifest must name its adjacent archive")
    created = payload.get("created_at")
    if not isinstance(created, str) or datetime.fromisoformat(created).tzinfo is None:
        raise ValueError("invalid manifest timestamp")
    record = SnapshotRecord(
        path=path,
        manifest_path=manifest,
        height=_integer(payload, "height", 0),
        format=_integer(payload, "format"),
        chunks=_integer(payload, "chunks"),
        app_hash_hex=canonical_hex(payload.get("app_hash_hex"), "manifest app hash"),
        snapshot_hash_hex=canonical_hex(payload.get("snapshot_hash_hex"), "manifest checksum"),
        chunk_size=_integer(payload, "chunk_size"),
        metadata_bytes=json_bytes(payload.get("metadata")),
        created_at=created,
    )
    _validate_metadata(record, chain_id)
    return record


def read_record(
    path: Path, version: Path, chain_id: str, limits: SnapshotLimits
) -> SnapshotRecord | None:
    manifest = sidecar(version)
    try:
        mode = manifest.lstat().st_mode
    except FileNotFoundError as exc:
        if is_version(version):
            raise ValueError("snapshot manifest missing") from exc
        return None  # Standalone archive without a sidecar.
    if not stat.S_ISREG(mode):
        raise ValueError("snapshot manifest is not a regular file")
    data = limits.read_bytes(manifest, maximum=limits.max_metadata_bytes, label="manifest")
    try:
        record = _parse(json.loads(data), path, manifest, chain_id)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"invalid snapshot manifest: {exc}") from exc
    if not version.is_file(follow_symlinks=False):
        raise ValueError("snapshot manifest has no matching archive")
    size = version.stat().st_size
    if (size + record.chunk_size - 1) // record.chunk_size != record.chunks:
        raise ValueError("snapshot manifest chunk count mismatch")
    return record


def list_records(directory: Path, chain_id: str, limits: SnapshotLimits) -> list[SnapshotRecord]:
    paths = {path for path in directory.glob(CATALOG_ARCHIVE_PATTERN) if path.is_symlink()}
    for manifest in directory.glob(CATALOG_ARCHIVE_PATTERN + MANIFEST_SUFFIX):
        paths.add(manifest.with_name(manifest.name.removesuffix(MANIFEST_SUFFIX)))
    records = []
    for path in sorted(paths, reverse=True):
        try:
            record = read_record(path, version_path(path), chain_id, limits)
        except (OSError, ValueError) as exc:
            logger.bind(**error_fields(exc)).warning(
                "Skipping invalid snapshot manifest for {}", safe_text(path.name, 255)
            )
            continue
        if record is not None:
            records.append(record)
    return sorted(records, key=lambda record: (record.height, record.created_at), reverse=True)

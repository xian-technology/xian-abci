"""Offline application snapshot archive and catalog management."""

from __future__ import annotations

import hashlib
import json
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from loguru import logger
from xian_vm_core import schedule_protocol_at

from xian.execution_policy import genesis_schedule_text
from xian.log_safety import error_fields
from xian.services.snapshot_limits import SnapshotArchiveReader, SnapshotLimits
from xian.state_export import (
    _commit_prepared_state,
    export_state,
    load_exported_state,
    prepare_state_import,
)

SNAPSHOT_FORMAT_VERSION = 2
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024
SNAPSHOT_METADATA_FILENAME = "metadata.json"
SNAPSHOT_STATE_FILENAME = "exported_state.json"
SNAPSHOT_ARCHIVE_FILES = frozenset({SNAPSHOT_METADATA_FILENAME, SNAPSHOT_STATE_FILENAME})
CATALOG_ARCHIVE_PATTERN = "*.tar.gz"
MANIFEST_SUFFIX = ".manifest.json"


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _safe_extract_snapshot(
    archive: tarfile.TarFile, destination: Path, *, limits: SnapshotLimits | None = None
) -> None:
    limits = limits or SnapshotLimits()
    names = set()
    for member in archive:
        _validate_snapshot_member(member, names)
        limits.validate_member_size(member.name, member.size)
        names.add(member.name)
    if names != SNAPSHOT_ARCHIVE_FILES:
        raise ValueError("snapshot archive must contain metadata.json and exported_state.json")
    limits.require_disk_space(destination, sum(member.size for member in archive.getmembers()))
    if isinstance(archive.fileobj, SnapshotArchiveReader):
        archive.fileobj.allow_payload_reads()
    archive.extractall(path=destination, filter="data")


def _validate_snapshot_member(member: tarfile.TarInfo, names: set[str]) -> None:
    if member.name not in SNAPSHOT_ARCHIVE_FILES or not member.isfile() or member.name in names:
        raise ValueError(f"unexpected, duplicate or non-file snapshot member: {member.name}")


def _validate_expected_checkpoint(
    exported_state: dict[str, Any],
    *,
    height: int | None,
    app_hash_hex: str | None,
    block_id_hex: str | None,
) -> None:
    if height is not None and (type(height) is not int or int(exported_state["number"]) != height):
        raise ValueError("snapshot height does not match expected checkpoint")
    if app_hash_hex is not None and exported_state["hash"] != app_hash_hex:
        raise ValueError("snapshot app hash does not match expected checkpoint")
    if block_id_hex is not None and exported_state.get("consensus_block_id") != block_id_hex:
        raise ValueError("snapshot block ID does not match expected checkpoint")


def _snapshot_schedule(exported_state: dict) -> dict:
    """The execution schedule object of an exported state."""
    return json.loads(genesis_schedule_text(exported_state))


def _snapshot_protocol(exported_state: dict) -> int:
    """The protocol the snapshot's height ran under."""
    return schedule_protocol_at(
        genesis_schedule_text(exported_state), int(exported_state["number"])
    )


def _checkpoint_metadata(exported_state: dict, chain_id: str) -> dict:
    return {
        "snapshot_format_version": SNAPSHOT_FORMAT_VERSION,
        "execution_schedule": _snapshot_schedule(exported_state),
        "chain_id": chain_id,
        "height": int(exported_state["number"]),
        "app_hash": exported_state["hash"],
        "consensus_block_id": exported_state.get("consensus_block_id"),
    }


def _validate_archive_metadata(metadata: object, exported_state: dict, chain_id: str) -> None:
    if not isinstance(metadata, dict):
        raise ValueError("snapshot metadata must be an object")
    for field, expected in _checkpoint_metadata(exported_state, chain_id).items():
        # Compare JSON types too, including nested schedule fields (true != 1).
        if _json_bytes(metadata.get(field)) != _json_bytes(expected):
            raise ValueError(f"snapshot {field} metadata mismatch")


def default_snapshot_output_path(
    *,
    output_dir: Path,
    height: int,
    app_hash: str,
    now: datetime | None = None,
) -> Path:
    resolved_now = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    short_hash = app_hash[:12] if app_hash else "empty"
    return output_dir / (f"xian-state-snapshot-h{height}-{short_hash}-{resolved_now}.tar.gz")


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


class StateSnapshotManager:
    def __init__(
        self,
        *,
        storage_home: Path,
        chain_id: str,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        limits: SnapshotLimits | None = None,
        reference_genesis: dict | None = None,
    ) -> None:
        if type(chunk_size) is not int or chunk_size <= 0:
            raise ValueError("chunk_size must be a positive integer")
        self.storage_home = Path(storage_home)
        self.chain_id = chain_id
        self.reference_genesis = reference_genesis
        self.chunk_size = chunk_size
        self.limits = limits or SnapshotLimits()
        self.snapshot_dir = self.storage_home / "snapshots"
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_config(
        cls, *, storage_home: Path, chain_id: str, config: dict, reference_genesis=None
    ):
        return cls(
            storage_home=storage_home,
            chain_id=chain_id,
            reference_genesis=reference_genesis,
            limits=SnapshotLimits.from_config(config),
        )

    def _manifest_path(self, archive_path: Path) -> Path:
        return archive_path.parent / f"{archive_path.name}{MANIFEST_SUFFIX}"

    def _cleanup_existing_height(
        self, *, height: int, format_version: int, keep_path: Path
    ) -> None:
        # A standalone export cannot replace a record in the local catalog.
        if keep_path.parent.resolve() != self.snapshot_dir.resolve() or not keep_path.match(
            CATALOG_ARCHIVE_PATTERN
        ):
            return
        for record in self.list_snapshot_records():
            if record.height != height or record.format != format_version:
                continue
            if record.path.resolve() == keep_path.resolve():
                continue
            logger.info(
                "Removing previous snapshot for height={} format={}: {}",
                height,
                format_version,
                record.path,
            )
            record.path.unlink(missing_ok=True)
            record.manifest_path.unlink(missing_ok=True)

    def _build_manifest_metadata(
        self,
        *,
        exported_state_sha256: str,
        archive_sha256: str,
        exported_state: dict,
    ) -> bytes:
        return _json_bytes(
            {
                **_checkpoint_metadata(exported_state, self.chain_id),
                "protocol": _snapshot_protocol(exported_state),
                "chunk_size": self.chunk_size,
                "archive_sha256": archive_sha256,
                "exported_state_sha256": exported_state_sha256,
            }
        )

    def _publish_snapshot(
        self,
        *,
        staged_archive: Path,
        archive_path: Path,
        height: int,
        app_hash_hex: str,
        archive_sha256: str,
        exported_state_sha256: str,
        exported_state: dict,
    ) -> SnapshotRecord:
        archive_size = staged_archive.stat().st_size
        chunks = (archive_size + self.chunk_size - 1) // self.chunk_size
        metadata_bytes = self._build_manifest_metadata(
            exported_state_sha256=exported_state_sha256,
            archive_sha256=archive_sha256,
            exported_state=exported_state,
        )
        created_at = datetime.now(UTC).isoformat()
        manifest_payload = {
            "archive_name": archive_path.name,
            "height": height,
            "format": SNAPSHOT_FORMAT_VERSION,
            "chunks": chunks,
            "app_hash_hex": app_hash_hex,
            "snapshot_hash_hex": archive_sha256,
            "chunk_size": self.chunk_size,
            "metadata": json.loads(metadata_bytes.decode("utf-8")),
            "created_at": created_at,
        }
        manifest_path = self._manifest_path(archive_path)
        # Both callers stage beside the destination. Check the exact catalog
        # bytes before replacing an archive or committing imported state.
        staged_manifest = self._manifest_path(staged_archive)
        manifest = (json.dumps(manifest_payload, sort_keys=True, indent=2) + "\n").encode()
        self.limits.check_size(len(manifest), self.limits.max_metadata_bytes, "manifest")
        staged_manifest.write_bytes(manifest)
        # A forced export may replace an existing pair. Keep the old bytes
        # in staging without copying a potentially large archive.
        previous = staged_archive.with_name(staged_archive.name + ".previous")
        if archive_path.exists():
            try:
                previous.hardlink_to(archive_path)
            except OSError:
                # External backup volumes may lack hard links. Apply the same
                # size and free-space bounds as for an incoming archive.
                self.limits.stage_archive(archive_path, previous)
        staged_archive.replace(archive_path)
        try:
            staged_manifest.replace(manifest_path)
        except OSError:
            if previous.exists():
                previous.replace(archive_path)
            else:
                archive_path.unlink()
            raise
        return SnapshotRecord(
            path=archive_path,
            manifest_path=manifest_path,
            height=height,
            format=SNAPSHOT_FORMAT_VERSION,
            chunks=chunks,
            app_hash_hex=app_hash_hex,
            snapshot_hash_hex=archive_sha256,
            chunk_size=self.chunk_size,
            metadata_bytes=metadata_bytes,
            created_at=created_at,
        )

    def list_snapshot_records(self) -> list[SnapshotRecord]:
        records: list[SnapshotRecord] = []
        for manifest_path in sorted(
            self.snapshot_dir.glob(CATALOG_ARCHIVE_PATTERN + MANIFEST_SUFFIX),
            reverse=True,
        ):
            payload = json.loads(
                self.limits.read_bytes(
                    manifest_path, maximum=self.limits.max_metadata_bytes, label="manifest"
                )
            )
            archive_path = manifest_path.with_name(manifest_path.name.removesuffix(MANIFEST_SUFFIX))
            if payload.get("archive_name") != archive_path.name or not archive_path.is_file():
                logger.warning(
                    "Ignoring snapshot manifest without a matching archive: {}",
                    manifest_path,
                )
                continue
            records.append(
                SnapshotRecord(
                    path=archive_path,
                    manifest_path=manifest_path,
                    height=int(payload["height"]),
                    format=int(payload["format"]),
                    chunks=int(payload["chunks"]),
                    app_hash_hex=str(payload["app_hash_hex"]),
                    snapshot_hash_hex=str(payload["snapshot_hash_hex"]),
                    chunk_size=int(payload["chunk_size"]),
                    metadata_bytes=_json_bytes(payload["metadata"]),
                    created_at=str(payload["created_at"]),
                )
            )
        records.sort(key=lambda record: (record.height, record.created_at), reverse=True)
        return records

    def export_snapshot(
        self,
        *,
        output_path: Path | None = None,
        force: bool = False,
        founder_private_key: str | None = None,
    ) -> dict[str, Any]:
        with TemporaryDirectory(dir=self.snapshot_dir) as temp_dir:
            temp_root = Path(temp_dir)
            exported_state_path = export_state(
                output_dir=temp_root,
                founder_private_key=founder_private_key,
                storage_home=self.storage_home,
                output_filename=SNAPSHOT_STATE_FILENAME,
            )
            self.limits.check_size(
                exported_state_path.stat().st_size, self.limits.max_state_bytes, "exported state"
            )
            exported_state = load_exported_state(exported_state_path)
            height = int(exported_state["number"])
            app_hash_hex = str(exported_state["hash"])
            exported_state_sha256 = _sha256_file(exported_state_path)
            archive_path = (
                Path(output_path).expanduser().resolve()
                if output_path is not None
                else default_snapshot_output_path(
                    output_dir=self.snapshot_dir,
                    height=height,
                    app_hash=app_hash_hex,
                )
            )
            if archive_path.exists() and not force:
                raise FileExistsError(f"snapshot already exists: {archive_path}")

            metadata_path = temp_root / SNAPSHOT_METADATA_FILENAME
            metadata_path.write_bytes(
                _json_bytes(
                    {
                        **_checkpoint_metadata(exported_state, self.chain_id),
                        "created_at": datetime.now(UTC).isoformat(),
                    }
                )
            )

            self.limits.validate_member_size(
                SNAPSHOT_METADATA_FILENAME, metadata_path.stat().st_size
            )
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=archive_path.parent) as archive_dir:
                staged_archive = Path(archive_dir) / archive_path.name
                with tarfile.open(staged_archive, "w:gz") as archive:
                    archive.add(metadata_path, arcname=SNAPSHOT_METADATA_FILENAME)
                    archive.add(exported_state_path, arcname=SNAPSHOT_STATE_FILENAME)
                self.limits.check_size(
                    staged_archive.stat().st_size, self.limits.max_archive_bytes, "archive"
                )
                record = self._publish_snapshot(
                    staged_archive=staged_archive,
                    archive_path=archive_path,
                    height=height,
                    app_hash_hex=app_hash_hex,
                    archive_sha256=_sha256_file(staged_archive),
                    exported_state_sha256=exported_state_sha256,
                    exported_state=exported_state,
                )
        self._cleanup_existing_height(
            height=height, format_version=SNAPSHOT_FORMAT_VERSION, keep_path=record.path
        )
        return {
            "output_path": str(record.path),
            "height": record.height,
            "app_hash": record.app_hash_hex,
            "format": record.format,
            "chunks": record.chunks,
            "protocol": _snapshot_protocol(exported_state),
        }

    def import_snapshot_archive(
        self,
        snapshot_path: Path,
        *,
        expected_height: int | None = None,
        expected_app_hash_hex: str | None = None,
        expected_block_id_hex: str | None = None,
    ) -> dict[str, Any]:
        if not snapshot_path.exists():
            raise FileNotFoundError(f"snapshot not found: {snapshot_path}")
        self.limits.check_size(
            snapshot_path.stat().st_size, self.limits.max_archive_bytes, "archive"
        )
        with TemporaryDirectory(dir=self.snapshot_dir) as temp_dir:
            temp_root = Path(temp_dir)
            staged_archive = temp_root / "snapshot.tar.gz"
            self.limits.stage_archive(snapshot_path, staged_archive)
            unpacked_archive = temp_root / "snapshot.tar"
            self.limits.unpack_archive(staged_archive, unpacked_archive)
            extract_dir = temp_root / "extracted"
            extract_dir.mkdir(parents=True, exist_ok=True)
            with unpacked_archive.open("rb") as file:
                with tarfile.open(
                    fileobj=SnapshotArchiveReader(file, self.limits), mode="r:"
                ) as archive:
                    _safe_extract_snapshot(archive, extract_dir, limits=self.limits)
            metadata = json.loads(
                self.limits.read_bytes(
                    extract_dir / SNAPSHOT_METADATA_FILENAME,
                    maximum=self.limits.max_metadata_bytes,
                    label="metadata",
                )
            )
            exported_state = load_exported_state(extract_dir / SNAPSHOT_STATE_FILENAME)
            exported_state_sha256 = _sha256_file(extract_dir / SNAPSHOT_STATE_FILENAME)
            _validate_archive_metadata(metadata, exported_state, self.chain_id)
            _validate_expected_checkpoint(
                exported_state,
                height=expected_height,
                app_hash_hex=expected_app_hash_hex,
                block_id_hex=expected_block_id_hex,
            )
            prepared = prepare_state_import(
                exported_state, reference_genesis=self.reference_genesis
            )
            state_root_hex = prepared.state_root.hex()
            if state_root_hex != str(exported_state["hash"]):
                raise ValueError("snapshot state root mismatch")
            imported_height = prepared.height
            imported_app_hash = state_root_hex
            archive_sha256 = _sha256_file(staged_archive)
            # Content identity avoids replacing a previous archive before its
            # replacement manifest and application state have been persisted.
            stored_snapshot_path = self.snapshot_dir / (
                f"xian-state-snapshot-h{imported_height}-{archive_sha256}.tar.gz"
            )
            self._publish_snapshot(
                staged_archive=staged_archive,
                archive_path=stored_snapshot_path,
                height=imported_height,
                app_hash_hex=imported_app_hash,
                archive_sha256=archive_sha256,
                exported_state_sha256=exported_state_sha256,
                exported_state=exported_state,
            )

        # Artifact publication and staging cleanup finish before the durable
        # state replacement. A valid catalog entry is safe if the commit fails.
        result = _commit_prepared_state(prepared, self.storage_home)
        try:
            self._cleanup_existing_height(
                height=imported_height,
                format_version=SNAPSHOT_FORMAT_VERSION,
                keep_path=stored_snapshot_path,
            )
        except Exception as exc:
            logger.bind(**error_fields(exc)).warning(
                "Failed to clean up previous snapshots after state import"
            )
        return {
            "snapshot_path": str(snapshot_path),
            "stored_snapshot_path": str(stored_snapshot_path),
            "height": imported_height,
            "app_hash": imported_app_hash,
            "protocol": _snapshot_protocol(exported_state),
            **result,
        }

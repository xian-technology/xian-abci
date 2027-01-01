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

from xian.checkpoint_validation import canonical_hex
from xian.execution_policy import genesis_schedule_text
from xian.log_safety import error_fields
from xian.services.snapshot_catalog import (
    CATALOG_ARCHIVE_PATTERN,
    SnapshotRecord,
    list_records,
    read_record,
)
from xian.services.snapshot_catalog import (
    json_bytes as _json_bytes,
)
from xian.services.snapshot_limits import SnapshotArchiveReader, SnapshotLimits
from xian.services.snapshot_publication import (
    ensure_directory,
    publication_lock,
    publish,
    sidecar,
    sync_reference,
    version_path,
)
from xian.state_export import (
    PreparedStateImport,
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
class _VerifiedSnapshot:
    prepared: PreparedStateImport
    exported_state: dict
    archive_sha256: str
    state_sha256: str

    def summary(self, path: Path) -> dict:
        return {
            "snapshot_path": str(path),
            "height": self.prepared.height,
            "app_hash": self.prepared.state_root.hex(),
            "protocol": _snapshot_protocol(self.exported_state),
            "archive_sha256": self.archive_sha256,
            "exported_state_sha256": self.state_sha256,
        }


def _check_manifest(
    record: SnapshotRecord, exported: dict, chain_id: str, state_sha256: str
) -> None:
    metadata = json.loads(record.metadata_bytes)
    if metadata["exported_state_sha256"] != state_sha256:
        raise ValueError("snapshot manifest exported state checksum mismatch")
    try:
        _validate_archive_metadata(metadata, exported, chain_id)
    except ValueError as exc:
        raise ValueError(f"snapshot manifest mismatch: {exc}") from exc
    if "protocol" in metadata and _json_bytes(metadata["protocol"]) != _json_bytes(
        _snapshot_protocol(exported)
    ):
        raise ValueError("snapshot manifest protocol mismatch")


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
        ensure_directory(self.snapshot_dir)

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
        return sidecar(version_path(archive_path))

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
            # Retire only old managed references. Keep their immutable pairs
            # and never delete a standalone archive based on a manifest.
            if record.path.name == keep_path.name or not record.path.is_symlink():
                continue
            logger.info(
                "Retiring previous snapshot reference for height={} format={}: {}",
                height,
                format_version,
                record.path,
            )
            record.path.unlink(missing_ok=True)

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
        force: bool,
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
        manifest = (json.dumps(manifest_payload, sort_keys=True, indent=2) + "\n").encode()
        self.limits.check_size(len(manifest), self.limits.max_metadata_bytes, "manifest")
        manifest_path = publish(
            staged_archive, archive_path, manifest, force=force, limits=self.limits
        )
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
        return list_records(self.snapshot_dir, self.chain_id, self.limits)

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
                Path(output_path).expanduser().absolute()
                if output_path is not None
                else default_snapshot_output_path(
                    output_dir=self.snapshot_dir,
                    height=height,
                    app_hash=app_hash_hex,
                )
            )
            if archive_path.exists(follow_symlinks=False) and not force:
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
            ensure_directory(archive_path.parent)
            with TemporaryDirectory(dir=archive_path.parent) as archive_dir:
                staged_archive = Path(archive_dir) / archive_path.name
                with tarfile.open(staged_archive, "w:gz") as archive:
                    archive.add(metadata_path, arcname=SNAPSHOT_METADATA_FILENAME)
                    archive.add(exported_state_path, arcname=SNAPSHOT_STATE_FILENAME)
                self.limits.check_size(
                    staged_archive.stat().st_size, self.limits.max_archive_bytes, "archive"
                )
                archive_sha256 = _sha256_file(staged_archive)
                with publication_lock(archive_path.parent):
                    record = self._publish_snapshot(
                        staged_archive=staged_archive,
                        archive_path=archive_path,
                        height=height,
                        app_hash_hex=app_hash_hex,
                        archive_sha256=archive_sha256,
                        exported_state_sha256=exported_state_sha256,
                        exported_state=exported_state,
                        force=force,
                    )
                    self._cleanup_existing_height(
                        height=height, format_version=SNAPSHOT_FORMAT_VERSION, keep_path=record.path
                    )
        return {
            "output_path": str(record.path),
            "version_path": str(record.manifest_path.with_name(record.path.name)),
            "manifest_path": str(record.manifest_path),
            "archive_sha256": record.snapshot_hash_hex,
            "height": record.height,
            "app_hash": record.app_hash_hex,
            "format": record.format,
            "chunks": record.chunks,
            "protocol": _snapshot_protocol(exported_state),
        }

    def _extract(self, staged_archive: Path) -> tuple[dict, str]:
        root = staged_archive.parent
        unpacked = root / "snapshot.tar"
        self.limits.unpack_archive(staged_archive, unpacked)
        extracted = root / "extracted"
        extracted.mkdir()
        with unpacked.open("rb") as file:
            with tarfile.open(
                fileobj=SnapshotArchiveReader(file, self.limits), mode="r:"
            ) as archive:
                _safe_extract_snapshot(archive, extracted, limits=self.limits)
        metadata = json.loads(
            self.limits.read_bytes(
                extracted / SNAPSHOT_METADATA_FILENAME,
                maximum=self.limits.max_metadata_bytes,
                label="metadata",
            )
        )
        state_path = extracted / SNAPSHOT_STATE_FILENAME
        exported = load_exported_state(state_path)
        _validate_archive_metadata(metadata, exported, self.chain_id)
        return exported, _sha256_file(state_path)

    def _stage(
        self, snapshot_path: Path, staged: Path, expected_sha256: str | None
    ) -> tuple[SnapshotRecord | None, str]:
        # Pin the reference once so even a concurrent switch cannot pair
        # one version's archive with another version's checksums.
        version = version_path(snapshot_path)
        if not version.is_file(follow_symlinks=False):
            raise FileNotFoundError(f"snapshot not found: {snapshot_path}")
        self.limits.check_size(version.stat().st_size, self.limits.max_archive_bytes, "archive")
        record = read_record(snapshot_path, version, self.chain_id, self.limits)
        self.limits.stage_archive(version, staged)
        digest = _sha256_file(staged)
        if expected_sha256 is not None and digest != canonical_hex(
            expected_sha256, "expected SHA-256"
        ):
            raise ValueError("snapshot does not match expected SHA-256")
        if record and record.snapshot_hash_hex != digest:
            raise ValueError("snapshot archive checksum mismatch")
        if record is None and expected_sha256 is None:
            logger.warning(
                "Standalone snapshot has no manifest or trusted SHA-256. "
                "Checking archive contents and state root."
            )
        return record, digest

    def _verify(
        self,
        snapshot_path: Path,
        staged: Path,
        expected_sha256: str | None,
        *,
        height: int | None = None,
        app_hash_hex: str | None = None,
        block_id_hex: str | None = None,
    ) -> _VerifiedSnapshot:
        record, digest = self._stage(snapshot_path, staged, expected_sha256)
        exported, state_sha256 = self._extract(staged)
        if record:
            _check_manifest(record, exported, self.chain_id, state_sha256)
        _validate_expected_checkpoint(
            exported, height=height, app_hash_hex=app_hash_hex, block_id_hex=block_id_hex
        )
        prepared = prepare_state_import(exported, reference_genesis=self.reference_genesis)
        if prepared.state_root.hex() != exported["hash"]:
            raise ValueError("snapshot state root mismatch")
        return _VerifiedSnapshot(prepared, exported, digest, state_sha256)

    def verify_snapshot_archive(
        self, snapshot_path: Path, *, expected_sha256: str | None = None
    ) -> dict[str, Any]:
        """Run the same archive and application checks as import without installing anything."""
        with TemporaryDirectory(dir=self.snapshot_dir) as temp:
            checked = self._verify(snapshot_path, Path(temp) / "snapshot.tar.gz", expected_sha256)
            return checked.summary(snapshot_path)

    def _can_reuse(self, path: Path, checked: _VerifiedSnapshot) -> bool:
        # A retry may find an earlier install of these exact bytes. Verify
        # both files before reusing them, including after a failed state commit.
        if not path.is_symlink():
            return False
        version = version_path(path)
        try:
            record = read_record(path, version, self.chain_id, self.limits)
            if (
                record is None
                or record.chunk_size != self.chunk_size
                or record.snapshot_hash_hex != checked.archive_sha256
            ):
                return False
            _check_manifest(record, checked.exported_state, self.chain_id, checked.state_sha256)
            self.limits.check_size(version.stat().st_size, self.limits.max_archive_bytes, "archive")
            return _sha256_file(version) == checked.archive_sha256
        except (FileNotFoundError, ValueError):
            return False

    def import_snapshot_archive(
        self,
        snapshot_path: Path,
        *,
        expected_height: int | None = None,
        expected_app_hash_hex: str | None = None,
        expected_block_id_hex: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        with publication_lock(self.snapshot_dir):
            with TemporaryDirectory(dir=self.snapshot_dir) as temp:
                staged = Path(temp) / "snapshot.tar.gz"
                checked = self._verify(
                    snapshot_path,
                    staged,
                    expected_sha256,
                    height=expected_height,
                    app_hash_hex=expected_app_hash_hex,
                    block_id_hex=expected_block_id_hex,
                )
                prepared = checked.prepared
                stored = self.snapshot_dir / (
                    f"xian-state-snapshot-h{prepared.height}-{checked.archive_sha256}.tar.gz"
                )
                if self._can_reuse(stored, checked):
                    # An interrupted import may have switched the reference
                    # but failed its last directory sync.
                    sync_reference(stored)
                else:
                    self._publish_snapshot(
                        staged_archive=staged,
                        archive_path=stored,
                        height=prepared.height,
                        app_hash_hex=prepared.state_root.hex(),
                        archive_sha256=checked.archive_sha256,
                        exported_state_sha256=checked.state_sha256,
                        exported_state=checked.exported_state,
                        force=True,
                    )
            # Publication and staging cleanup precede the atomic LMDB transaction.
            # A complete backup is safe if the state commit fails.
            result = _commit_prepared_state(prepared, self.storage_home)
            try:
                self._cleanup_existing_height(
                    height=prepared.height, format_version=SNAPSHOT_FORMAT_VERSION, keep_path=stored
                )
            except Exception as exc:
                logger.bind(**error_fields(exc)).warning(
                    "Failed to clean up previous snapshots after state import"
                )
        return {**checked.summary(snapshot_path), "stored_snapshot_path": str(stored), **result}

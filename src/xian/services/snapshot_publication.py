"""Publish an offline backup through one atomic, archive-readable reference."""

from __future__ import annotations

import errno
import fcntl
import os
import re
import shutil
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from xian.services.snapshot_limits import SnapshotLimits

MANIFEST_SUFFIX = ".manifest.json"
_VERSION = re.compile(r"\.xian-snapshot-[0-9a-f]{32}")


def _require_volume_support(operation, *args) -> None:
    try:
        operation(*args)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
            raise
        raise OSError(
            "snapshot publication requires atomic rename, file and directory fsync and "
            "directory locking. Export on a local POSIX filesystem and copy the version's "
            f"archive and manifest together: {exc}"
        ) from exc


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        _require_volume_support(os.fsync, fd)
    finally:
        os.close(fd)


def ensure_directory(directory: Path) -> None:
    if not directory.exists():
        ensure_directory(directory.parent)
        directory.mkdir(exist_ok=True)
        _sync(directory.parent)


@contextmanager
def publication_lock(directory: Path):
    """Serialize local writers, including catalog cleanup, without a lock file."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _require_volume_support(fcntl.flock, fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def version_path(archive: Path) -> Path:
    """Pin one archive/manifest pair without following arbitrary links."""
    if not archive.is_symlink():
        return archive
    target = archive.readlink()
    if (
        len(target.parts) != 2
        or not _VERSION.fullmatch(target.parent.name)
        or target.name != archive.name
    ):
        raise ValueError("invalid snapshot reference")
    path = archive.parent / target
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("invalid nested snapshot reference")
    return path


def is_version(archive: Path) -> bool:
    return bool(_VERSION.fullmatch(archive.parent.resolve().name))


def sidecar(path: Path) -> Path:
    return path.with_name(path.name + MANIFEST_SUFFIX)


def _new_version(archive: Path) -> Path:
    directory = archive.parent / f".xian-snapshot-{uuid4().hex}"
    directory.mkdir(mode=0o700)
    return directory / archive.name


def _save_pair(staged: Path, manifest: bytes, version: Path) -> None:
    _require_volume_support(staged.replace, version)
    pending = sidecar(staged)
    pending.write_bytes(manifest)
    _require_volume_support(pending.replace, sidecar(version))
    _sync_pair(version)


def _sync_pair(version: Path) -> None:
    _sync(version)
    _sync(sidecar(version))
    _sync(version.parent)
    _sync(version.parent.parent)


def _retain_legacy_pair(archive: Path, limits: SnapshotLimits) -> os.stat_result | None:
    """On the first forced upgrade, retain the previous ordinary file pair."""
    manifest = sidecar(archive)
    if not manifest.is_file(follow_symlinks=False):
        return None
    original = manifest.lstat()
    data = limits.read_bytes(manifest, maximum=limits.max_metadata_bytes, label="manifest")
    previous = _new_version(archive)
    try:
        try:
            previous.hardlink_to(archive)
        except OSError:
            limits.stage_archive(archive, previous)
        sidecar(previous).write_bytes(data)
        _sync_pair(previous)
        return original
    except Exception:
        shutil.rmtree(previous.parent)
        raise


def _switch(archive: Path, version: Path, force: bool) -> None:
    # Creation without --force is itself atomic and refuses late arrivals.
    link = archive.with_name(f".xian-current-{uuid4().hex}") if force else archive
    try:
        link.symlink_to(version.relative_to(archive.parent))
    except FileExistsError:
        raise
    except OSError as exc:
        raise OSError(
            "snapshot publication requires symbolic links. Export on a local POSIX "
            f"filesystem and copy the version's archive and manifest together: {exc}"
        ) from exc
    if force:
        try:
            _require_volume_support(link.replace, archive)
        except OSError:
            link.unlink(missing_ok=True)
            raise


def publish(
    staged: Path, archive: Path, manifest: bytes, *, force: bool, limits: SnapshotLimits
) -> Path:
    if is_version(archive):
        raise ValueError("cannot replace an immutable snapshot version")
    existing = version_path(archive)
    legacy_manifest = None
    if force and existing == archive and archive.is_file(follow_symlinks=False):
        legacy_manifest = _retain_legacy_pair(archive, limits)
    version = _new_version(archive)
    try:
        _save_pair(staged, manifest, version)
        _switch(archive, version, force)
    except Exception:
        shutil.rmtree(version.parent)
        raise
    # From here onward the new pair may be in use, even if this sync fails.
    sync_reference(archive)
    if legacy_manifest is not None:
        # Retire the obsolete regular-file sidecar only after its complete
        # previous pair and the replacement reference are both durable.
        stale = sidecar(archive)
        current = stale.lstat()
        if (
            os.path.samestat(current, legacy_manifest)
            and current.st_mtime_ns == legacy_manifest.st_mtime_ns
        ):
            stale.unlink()
            sync_reference(archive)
    return sidecar(version)


def sync_reference(archive: Path) -> None:
    _sync(archive.parent)

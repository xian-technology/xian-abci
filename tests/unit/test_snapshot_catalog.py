"""Public behavior of the offline, application-only backup catalog."""

import hashlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from contracting.storage.driver import Driver
from loguru import logger
from schedule_support import genesis_schedule

from xian.evidence_policy import EVIDENCE_POLICY_KEY, EvidencePolicy
from xian.execution_policy import EXECUTION_POLICY_KEY
from xian.services.state_snapshot import StateSnapshotManager
from xian.state_root import compute_driver_state_root
from xian.utils.block import stage_latest_block


def commit(home, height):
    with Driver(vm_profile="xian_vm_v2", storage_home=home) as driver:
        driver.set(EXECUTION_POLICY_KEY, genesis_schedule())
        driver.set(EVIDENCE_POLICY_KEY, EvidencePolicy.seed(7, nanos=0).to_state())
        driver.set("demo.value", height)
        stage_latest_block(
            driver, block_hash=compute_driver_state_root(driver), height=height, nanos=0
        )
        driver.commit()


@pytest.fixture
def backup(tmp_path):
    source = StateSnapshotManager(storage_home=tmp_path / "source", chain_id="local")
    commit(source.storage_home, 42)
    output = source.snapshot_dir / "backup.tar.gz"
    source.export_snapshot(output_path=output)
    return source, output


def test_forced_replacement_keeps_the_complete_previous_generation(backup):
    manager, output = backup
    previous = output.resolve()
    prior_manifest = manager.list_snapshot_records()[0].manifest_path
    original = previous.read_bytes(), prior_manifest.read_bytes()
    commit(manager.storage_home, 43)
    result = manager.export_snapshot(output_path=output, force=True)
    assert Path(result["output_path"]) == output
    assert output.resolve() == Path(result["version_path"])
    assert previous != output.resolve()
    assert (previous.read_bytes(), prior_manifest.read_bytes()) == original
    assert manager.verify_snapshot_archive(previous)["height"] == 42
    assert manager.verify_snapshot_archive(output)["height"] == 43
    with pytest.raises(ValueError, match="immutable"):
        manager.export_snapshot(output_path=previous, force=True)
    assert previous.read_bytes() == original[0]


def test_catalog_skips_invalid_records_without_reading_archive_bytes(backup):
    manager, output = backup
    (valid,) = manager.list_snapshot_records()
    payload = json.loads(valid.manifest_path.read_bytes())
    wrong_chain = dict(payload["metadata"], chain_id="other")
    bad = [b"{", b"[]", b"{}", b"\xff", b" " * 65537, b"[" * 1500 + b"]" * 1500]
    for updates in (
        {"height": True},
        {"chunks": -1},
        {"chunk_size": 0},
        {"snapshot_hash_hex": "zz" * 32},
        {"app_hash_hex": "ff" * 32},
        {"format": []},
        {"metadata": []},
        {"created_at": "yesterday"},
        {"metadata": wrong_chain},
        {"metadata": dict(payload["metadata"], chunk_size=1)},
        {"chunks": 2},
        {"created_at": "2027-01-01"},
        {"metadata": dict(payload["metadata"], protocol=True)},
        {"metadata": dict(payload["metadata"], execution_schedule=[])},
        {"metadata": dict(payload["metadata"], consensus_block_id=42)},
    ):
        name = f"invalid{len(bad)}.tar.gz"
        bad.append(json.dumps(dict(payload, archive_name=name, **updates)).encode())
    for i, contents in enumerate(bad):
        archive = output.with_name(f"invalid{i}.tar.gz")
        archive.write_bytes(output.read_bytes())
        manager._manifest_path(archive).write_bytes(contents)
    orphan = output.with_name("orphan.tar.gz")
    manager._manifest_path(orphan).write_text(json.dumps(dict(payload, archive_name=orphan.name)))
    warnings = []
    sink = logger.add(warnings.append, level="WARNING")
    try:
        # A same-size damaged archive is still listable. Hashing is explicit.
        media = output.resolve()
        media.write_bytes(b"!" * media.stat().st_size)
        with patch("xian.services.state_snapshot._sha256_file", side_effect=AssertionError):
            assert manager.list_snapshot_records() == [valid]
        assert any("orphan.tar.gz" in str(w) for w in warnings)
        assert all(any(f"invalid{i}.tar.gz" in str(w) for w in warnings) for i in range(len(bad)))
    finally:
        logger.remove(sink)


@pytest.mark.parametrize(
    "damage", ["archive", "state_hash", "metadata", "protocol", "missing", "malformed"]
)
def test_verify_and_restore_reject_damage_before_publishing_or_touching_lmdb(
    backup, tmp_path, damage
):
    source, output = backup
    manifest = source.list_snapshot_records()[0].manifest_path
    if damage == "archive":
        # A valid gzip stream followed by zeroes remains decompressible.
        with output.open("ab") as archive:
            archive.write(b"\0")
    elif damage == "missing":
        manifest.unlink()
    elif damage == "malformed":
        manifest.write_text("[]")
    else:
        payload = json.loads(manifest.read_text())
        if damage == "state_hash":
            payload["metadata"]["exported_state_sha256"] = "ee" * 32
        elif damage == "protocol":
            payload["metadata"]["protocol"] = 9999
        else:
            payload["metadata"]["consensus_block_id"] = "aa" * 32
        manifest.write_text(json.dumps(payload))
    target = StateSnapshotManager(storage_home=tmp_path / "target", chain_id="local")
    for action in (target.verify_snapshot_archive, target.import_snapshot_archive):
        with pytest.raises(ValueError, match="manifest|checksum"):
            action(output)
    assert not list(target.snapshot_dir.iterdir())
    assert not (target.storage_home / "lmdb").exists()


def test_detached_archive_and_legacy_pair_are_readable_with_or_without_a_pin(backup, tmp_path):
    source, output = backup
    (current,) = source.list_snapshot_records()
    target = StateSnapshotManager(storage_home=tmp_path / "target", chain_id="local")
    legacy = target.snapshot_dir / "legacy.tar.gz"
    legacy.write_bytes(output.read_bytes())
    digest = hashlib.sha256(legacy.read_bytes()).hexdigest()
    for paired in (False, True):
        if paired:
            payload = json.loads(current.manifest_path.read_bytes())
            payload["archive_name"] = legacy.name
            payload["metadata"].pop("consensus_block_id", None)
            target._manifest_path(legacy).write_text(json.dumps(payload))
            assert legacy in [record.path for record in target.list_snapshot_records()]
        assert target.verify_snapshot_archive(legacy)["archive_sha256"] == digest
        for action in (target.verify_snapshot_archive, target.import_snapshot_archive):
            with pytest.raises(ValueError, match="SHA-256"):
                action(legacy, expected_sha256="ab" * 32)
        assert target.import_snapshot_archive(legacy, expected_sha256=digest)["height"] == 42
    with Driver(vm_profile="xian_vm_v2", storage_home=target.storage_home) as driver:
        assert driver.get("demo.value") == 42


def test_forced_export_never_writes_through_an_unmanaged_link(backup, tmp_path):
    manager, output = backup
    unrelated = tmp_path / "other-file"
    unrelated.write_bytes(b"preserve me")
    link = output.with_name("redirect.tar.gz")
    link.symlink_to(unrelated)
    with pytest.raises(ValueError, match="reference"):
        manager.export_snapshot(output_path=link, force=True)
    assert unrelated.read_bytes() == b"preserve me"
    assert link.is_symlink()
    assert [r.path for r in manager.list_snapshot_records()] == [output]


def test_unsupported_backup_volume_preserves_previous_version(backup):
    manager, output = backup
    original = output.resolve()
    with patch.object(Path, "symlink_to", side_effect=OSError("unsupported")):
        with pytest.raises(OSError, match="symbolic links"):
            manager.export_snapshot(output_path=output, force=True)
    assert output.resolve() == original
    assert manager.verify_snapshot_archive(output)["height"] == 42


# Kill a real exporter after each I/O boundary. No exception handler or
# TemporaryDirectory cleanup can put back the previous files in this test.
_CRASH = """
import os, signal, stat, sys
from pathlib import Path
from xian.services.state_snapshot import StateSnapshotManager

output, home, boundary = sys.argv[1:]
def stop(name):
    if name == boundary:
        os.kill(os.getpid(), signal.SIGKILL)

fsync, replace, symlink = os.fsync, Path.replace, Path.symlink_to
mkdir, write = Path.mkdir, Path.write_bytes
def create(path, *args, **kwargs):
    mkdir(path, *args, **kwargs)
    if path.name.startswith(".xian-snapshot-"):
        stop("mkdir")
def write_bytes(path, data):
    result = write(path, data)
    if path.name.endswith(".manifest.json"):
        stop("write")
    return result
Path.mkdir, Path.write_bytes = create, write_bytes
files = dirs = 0
def sync(fd):
    global files, dirs
    fsync(fd)
    if stat.S_ISDIR(os.fstat(fd).st_mode):
        dirs += 1
        stop("dir" + str(dirs))
    else:
        files += 1
        stop("file" + str(files))

def move(path, target):
    result = replace(path, target)
    if str(target) == output:
        stop("switch")
    elif str(target).endswith(".manifest.json"):
        stop("manifest")
    elif str(target).endswith(".tar.gz"):
        stop("archive")
    return result

def link(path, target):
    symlink(path, target)
    stop("link")

os.fsync, Path.replace, Path.symlink_to = sync, move, link
StateSnapshotManager(storage_home=Path(home), chain_id="local").export_snapshot(
    output_path=Path(output), force=True,
)
"""


@pytest.mark.parametrize(
    "boundary",
    [
        "mkdir",
        "archive",
        "write",
        "manifest",
        "file1",
        "file2",
        "dir1",
        "dir2",
        "link",
        "switch",
        "dir3",
    ],
)
def test_killed_export_publishes_all_or_none(backup, boundary):
    manager, output = backup
    previous = output.resolve()
    commit(manager.storage_home, 43)
    result = subprocess.run(
        [sys.executable, "-c", _CRASH, output, manager.storage_home, boundary],
        timeout=30,
        capture_output=True,
    )
    assert result.returncode == -signal.SIGKILL, result.stderr
    restarted = StateSnapshotManager(storage_home=manager.storage_home, chain_id="local")
    expected = 43 if boundary in ("switch", "dir3") else 42
    (active,) = restarted.list_snapshot_records()
    assert active.snapshot_hash_hex == hashlib.sha256(active.path.read_bytes()).hexdigest()
    assert active.height == expected
    assert restarted.verify_snapshot_archive(output)["height"] == expected
    assert restarted.verify_snapshot_archive(previous)["height"] == 42
    assert restarted.import_snapshot_archive(output)["height"] == expected


def test_failure_at_the_last_directory_sync_keeps_both_generations(backup):
    import stat

    manager, output = backup
    previous = output.resolve()
    commit(manager.storage_home, 43)
    sync = os.fsync

    def fail_after_switch(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and output.resolve() != previous:
            raise OSError("directory flush failed")
        sync(fd)

    with patch("os.fsync", fail_after_switch):
        with pytest.raises(OSError, match="directory flush failed"):
            manager.export_snapshot(output_path=output, force=True)
    assert manager.verify_snapshot_archive(output)["height"] == 43
    assert manager.verify_snapshot_archive(previous)["height"] == 42


def test_replacing_a_legacy_pair_preserves_an_independent_readable_copy(backup, tmp_path):
    manager, output = backup
    legacy = tmp_path / "backup.tar.gz"
    legacy.write_bytes(output.read_bytes())
    original = manager.list_snapshot_records()[0].manifest_path
    manager._manifest_path(legacy).write_bytes(original.read_bytes())
    commit(manager.storage_home, 43)
    with patch.object(Path, "hardlink_to", side_effect=OSError("unsupported")):
        manager.export_snapshot(output_path=legacy, force=True)
    assert manager.verify_snapshot_archive(legacy)["height"] == 43
    assert not legacy.with_name(legacy.name + ".manifest.json").exists()
    versions = list(tmp_path.glob(".xian-snapshot-*/backup.tar.gz"))
    assert sorted(manager.verify_snapshot_archive(p)["height"] for p in versions) == [42, 43]


def test_catalog_rejects_a_link_that_leaves_the_backup_volume(backup, tmp_path):
    manager, output = backup
    parent = manager.snapshot_dir / (".xian-snapshot-" + "0" * 32)
    parent.symlink_to(tmp_path, target_is_directory=True)
    name = "other.tar.gz"
    archive = tmp_path / name
    archive.write_bytes(output.read_bytes())
    payload = json.loads(manager.list_snapshot_records()[0].manifest_path.read_bytes())
    payload["archive_name"] = name
    manifest = manager._manifest_path(archive)
    manifest.write_text(json.dumps(payload))
    link = manager.snapshot_dir / name
    link.symlink_to(Path(parent.name) / name)
    manager.export_snapshot(output_path=manager.snapshot_dir / "replacement.tar.gz")
    assert archive.read_bytes() and manifest.read_bytes()
    assert link.is_symlink()
    assert [r.path.name for r in manager.list_snapshot_records()] == ["replacement.tar.gz"]


def test_a_non_force_export_never_overwrites_a_concurrent_destination(backup, tmp_path):
    manager, _ = backup
    path = tmp_path / "raced.tar.gz"
    publish = manager._publish_snapshot

    def race(**kwargs):
        path.write_bytes(b"other writer")
        return publish(**kwargs)

    with patch.object(manager, "_publish_snapshot", race):
        with pytest.raises(FileExistsError):
            manager.export_snapshot(output_path=path)
    assert path.read_bytes() == b"other writer"


def test_publication_sync_reports_unsupported_volume_without_switching(backup):
    import errno

    manager, output = backup
    previous = output.resolve()
    with patch("os.fsync", side_effect=OSError(errno.EINVAL, "invalid argument")):
        with pytest.raises(OSError, match="local POSIX"):
            manager.export_snapshot(output_path=output, force=True)
    assert output.resolve() == previous
    assert manager.verify_snapshot_archive(output)["height"] == 42


def test_failed_reference_switch_never_deletes_the_previous_pair(backup):
    manager, output = backup
    previous = output.resolve()
    replace = Path.replace

    def fail(path, destination):
        if destination == output:
            raise OSError("forced switch failure")
        return replace(path, destination)

    with patch.object(Path, "replace", fail):
        with pytest.raises(OSError, match="forced switch failure"):
            manager.export_snapshot(output_path=output, force=True)
    assert output.resolve() == previous
    assert not list(output.parent.glob(".xian-current-*"))
    assert manager.verify_snapshot_archive(output)["height"] == 42


def test_missing_input_and_missing_manifest_have_different_errors(backup):
    manager, output = backup
    missing = output.with_name("missing.tar.gz")
    with pytest.raises(FileNotFoundError, match="not found"):
        manager.verify_snapshot_archive(missing)
    manager.list_snapshot_records()[0].manifest_path.unlink()
    with pytest.raises(ValueError, match="manifest"):
        manager.verify_snapshot_archive(output.resolve())


def test_retry_of_identical_restore_reuses_the_verified_immutable_copy(backup, tmp_path):
    _, output = backup
    target = StateSnapshotManager(storage_home=tmp_path / "target", chain_id="local")
    first = Path(target.import_snapshot_archive(output)["stored_snapshot_path"]).resolve()
    second = Path(target.import_snapshot_archive(output)["stored_snapshot_path"]).resolve()
    assert first == second
    assert len(list(target.snapshot_dir.glob(".xian-snapshot-*"))) == 1


def test_unmanaged_or_renamed_relative_links_do_not_become_backup_references(backup):
    manager, output = backup
    for target in (
        Path("ordinary") / output.name,
        Path(output.readlink().parent) / "wrong-name.tar.gz",
        Path("other") / output.readlink(),
    ):
        output.unlink()
        output.symlink_to(target)
        with pytest.raises(ValueError, match="reference"):
            manager.export_snapshot(output_path=output, force=True)


def test_damaged_cached_copy_is_replaced_from_verified_input(backup, tmp_path):
    _, output = backup
    target = StateSnapshotManager(storage_home=tmp_path / "target", chain_id="local")
    cached = Path(target.import_snapshot_archive(output)["stored_snapshot_path"])
    cached.write_bytes(b"X" * cached.stat().st_size)
    target.import_snapshot_archive(output)
    assert cached.read_bytes() == output.read_bytes()
    target.list_snapshot_records()[0].manifest_path.write_text("invalid")
    target.import_snapshot_archive(output)
    assert target.verify_snapshot_archive(cached)["height"] == 42


def test_verify_pins_a_single_generation_if_export_switches_during_copy(backup):
    from xian.services.snapshot_limits import SnapshotLimits

    manager, output = backup
    commit(manager.storage_home, 43)
    stage = SnapshotLimits.stage_archive

    def switch(limits, source, destination):
        manager.export_snapshot(output_path=output, force=True)
        stage(limits, source, destination)

    with patch.object(SnapshotLimits, "stage_archive", switch):
        assert manager.verify_snapshot_archive(output)["height"] == 42
    assert manager.verify_snapshot_archive(output)["height"] == 43


def test_restore_retries_failed_publication_sync_before_committing(backup, tmp_path):
    import stat

    _, output = backup
    target = StateSnapshotManager(storage_home=tmp_path / "target", chain_id="local")
    sync = os.fsync

    def fail_after_switch(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and any(target.snapshot_dir.glob("*.tar.gz")):
            raise OSError("unsynced directory")
        sync(fd)

    with patch("os.fsync", fail_after_switch):
        for _ in range(2):
            with pytest.raises(OSError, match="unsynced directory"):
                target.import_snapshot_archive(output)
            assert not (target.storage_home / "lmdb").exists()
    assert target.import_snapshot_archive(output)["height"] == 42


def test_forced_upgrade_leaves_an_untrusted_manifest_link_and_its_target_alone(backup, tmp_path):
    manager, output = backup
    legacy = tmp_path / "old.tar.gz"
    legacy.write_bytes(output.read_bytes())
    unrelated = tmp_path / "keep"
    unrelated.write_bytes(b"untouched")
    alias = legacy.with_name(legacy.name + ".manifest.json")
    alias.symlink_to(unrelated)
    with pytest.raises(ValueError, match="regular file"):
        manager.verify_snapshot_archive(legacy)
    manager.export_snapshot(output_path=legacy, force=True)
    assert alias.is_symlink()
    assert unrelated.read_bytes() == b"untouched"
    assert manager.verify_snapshot_archive(legacy)["height"] == 42


def test_failed_retention_of_a_legacy_pair_keeps_both_original_files(backup, tmp_path):
    manager, output = backup
    legacy = tmp_path / output.name
    legacy.write_bytes(output.read_bytes())
    manifest = manager._manifest_path(legacy)
    manifest.write_bytes(manager.list_snapshot_records()[0].manifest_path.read_bytes())
    with patch("os.fsync", side_effect=OSError("sync failure")):
        with pytest.raises(OSError, match="sync failure"):
            manager.export_snapshot(output_path=legacy, force=True)
    assert not legacy.is_symlink()
    assert not list(tmp_path.glob(".xian-snapshot-*"))
    assert manager.verify_snapshot_archive(legacy)["height"] == 42

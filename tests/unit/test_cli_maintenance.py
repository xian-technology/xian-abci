from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from xian.cli import bds_snapshot, bds_spool, reindex_bds, state_snapshot
from xian.services.bds.reindex import ReindexPlan


@dataclass(frozen=True)
class _SnapshotRecord:
    path: Path
    height: int
    format: int
    chunks: int
    app_hash_hex: str
    created_at: str


class _StateSnapshotManager:
    def __init__(self) -> None:
        self.export_calls = []
        self.import_calls = []

    def export_snapshot(self, *, output_path=None, force=False):
        self.export_calls.append({"output_path": output_path, "force": force})
        return {
            "output_path": str(output_path),
            "height": 42,
            "chunks": 3,
            "version_path": "version/state.tar.gz",
            "manifest_path": "version/state.tar.gz.manifest.json",
            "archive_sha256": "aa" * 32,
        }

    def import_snapshot_archive(self, snapshot_path: Path, *, expected_sha256):
        assert expected_sha256 is None
        self.import_calls.append(snapshot_path)
        return {
            "snapshot_path": str(snapshot_path),
            "stored_snapshot_path": "/tmp/stored-snapshot.tar.gz",
            "height": 42,
        }

    def list_snapshot_records(self):
        return [
            _SnapshotRecord(
                path=Path("/tmp/snapshot.tar.gz"),
                height=42,
                format=1,
                chunks=3,
                app_hash_hex="ab" * 32,
                created_at="2026-04-23T00:00:00Z",
            )
        ]


def test_state_snapshot_cli_export_import_and_list(monkeypatch, capsys, tmp_path):
    manager = _StateSnapshotManager()
    monkeypatch.setattr(state_snapshot, "_build_manager", lambda home, overrides: manager)

    output_path = tmp_path / "state.tar.gz"
    assert state_snapshot.main(["export", "--output-path", str(output_path), "--force"]) == 0
    assert manager.export_calls == [{"output_path": output_path.resolve(), "force": True}]
    assert "State snapshot exported:" in capsys.readouterr().out

    input_path = tmp_path / "input.tar.gz"
    assert state_snapshot.main(["import", "--input-path", str(input_path)]) == 0
    assert manager.import_calls == [input_path.resolve()]
    assert "State snapshot imported:" in capsys.readouterr().out

    assert state_snapshot.main(["list"]) == 0
    listed = capsys.readouterr().out
    assert '"height": 42' in listed
    assert '"app_hash": "' in listed


def test_bds_snapshot_cli_export_and_import(monkeypatch, capsys, tmp_path):
    calls = []

    async def fake_export(*, constants, output_path, force):
        calls.append(("export", constants.NODE_HOME, output_path, force))
        return {"output_path": "/tmp/bds.tar.gz", "indexed_height": 9}

    async def fake_import(*, constants, input_path, clear_spool, expected_sha256):
        calls.append(("import", constants.NODE_HOME, input_path, clear_spool, expected_sha256))
        return {"snapshot_path": "/tmp/bds.tar.gz", "indexed_height": 9}

    monkeypatch.setattr(bds_snapshot, "_run_export", fake_export)
    monkeypatch.setattr(bds_snapshot, "_run_import", fake_import)

    output_path = tmp_path / "bds.tar.gz"
    home_args = ["--home", str(tmp_path)]
    assert (
        bds_snapshot.main([*home_args, "export", "--output-path", str(output_path), "--force"]) == 0
    )
    assert calls[-1] == ("export", tmp_path, str(output_path), True)
    assert "BDS snapshot exported:" in capsys.readouterr().out

    input_path = tmp_path / "bds-in.tar.gz"
    assert (
        bds_snapshot.main([*home_args, "import", "--input-path", str(input_path), "--clear-spool"])
        == 0
    )
    assert calls[-1] == ("import", tmp_path, str(input_path), True, None)
    assert "BDS snapshot imported:" in capsys.readouterr().out


@pytest.mark.parametrize(("indexed_height", "expected_height"), [(None, 7), (5, 7), (8, 8)])
def test_reindex_bds_cli_reports_resulting_height(
    monkeypatch, capsys, tmp_path, indexed_height, expected_height
):
    calls = []

    async def fake_run_bds_reindex(**kwargs):
        calls.append(kwargs)
        return ReindexPlan(
            indexed_height=indexed_height,
            start_height=3,
            end_height=7,
            latest_height=8,
        )

    monkeypatch.setattr(reindex_bds, "run_bds_reindex", fake_run_bds_reindex)

    assert (
        reindex_bds.main(
            [
                "--home",
                str(tmp_path),
                "--rpc-url",
                "http://node:26657",
                "--start-height",
                "3",
                "--end-height",
                "7",
                "--reset",
            ]
        )
        == 0
    )

    (call,) = calls
    assert call.pop("constants").STORAGE_HOME == tmp_path / "xian"
    assert calls == [
        {
            "rpc_url": "http://node:26657",
            "trusted_archive_rpc_url": None,
            "start_height": 3,
            "end_height": 7,
            "reset": True,
        }
    ]
    assert capsys.readouterr().out == (
        f"BDS reindex complete: indexed_height={expected_height} range=3-7 latest_height=8\n"
    )


def test_reindex_bds_cli_preserves_height_for_an_empty_range(monkeypatch, capsys):
    async def fake_run_bds_reindex(**kwargs):
        return ReindexPlan(latest_height=8, indexed_height=8, start_height=9, end_height=8)

    monkeypatch.setattr(reindex_bds, "run_bds_reindex", fake_run_bds_reindex)

    assert reindex_bds.main([]) == 0
    assert capsys.readouterr().out == (
        "BDS reindex complete: indexed_height=8 range=9-8 latest_height=8\n"
    )


def test_bds_spool_commands_require_offline_acknowledgement():
    with pytest.raises(SystemExit, match="node stopped"):
        bds_spool.main(["compact"])

    with pytest.raises(SystemExit, match="node stopped"):
        bds_spool.main(["drain"])


def test_bds_spool_compact_prints_summary(monkeypatch, capsys, tmp_path):
    async def fake_run_compact(*, constants):
        assert constants.NODE_HOME == tmp_path
        return {
            "compacted": {
                "indexed_height": 7,
                "removed_files": 2,
                "kept_files": 1,
            },
            "status": {"spool_pending_count": 0},
        }

    monkeypatch.setattr(bds_spool, "_run_compact", fake_run_compact)

    assert bds_spool.main(["--home", str(tmp_path), "compact", "--offline"]) == 0

    out = capsys.readouterr().out
    assert "indexed_height=7" in out
    assert "removed_files=2" in out


def test_bds_spool_drain_passes_timeout(monkeypatch, capsys, tmp_path):
    captured = {}

    async def fake_run_drain(*, constants, timeout_seconds):
        assert constants.NODE_HOME == tmp_path
        captured["timeout_seconds"] = timeout_seconds
        return {"timed_out": False, "status": {"spool_pending_count": 3}}

    monkeypatch.setattr(bds_spool, "_run_drain", fake_run_drain)

    assert (
        bds_spool.main(["--home", str(tmp_path), "drain", "--offline", "--timeout-seconds", "5"])
        == 0
    )

    assert captured["timeout_seconds"] == 5.0
    out = capsys.readouterr().out
    assert "timed_out=False" in out
    assert "pending=3" in out


def test_offline_snapshot_uses_the_selected_native_home_without_optional_config(tmp_path, capsys):
    config = tmp_path / "config"
    config.mkdir()
    (config / "genesis.json").write_text('{"chain_id": "local"}')
    assert state_snapshot.main(["--home", str(tmp_path), "list"]) == 0
    assert capsys.readouterr().out.strip() == "[]"


def test_export_state_uses_native_storage_path(tmp_path, monkeypatch):
    from xian.cli import export_state

    calls = []
    monkeypatch.setattr(export_state, "export_state", lambda **kwargs: calls.append(kwargs))
    assert export_state.main(["--home", str(tmp_path)]) == 0
    assert calls[0]["storage_home"] == tmp_path / "xian"

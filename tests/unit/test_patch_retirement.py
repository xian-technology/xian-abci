"""The retirement probe must leave the shipping manifest and lock untouched."""

import json
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).absolute().parents[2]
PATCH = "hax-lib-macros"
MANIFEST = """
[dependencies]
malachitebft-sync = { version = "=0.9.0" }
libcrux-ml-dsa = { version = "=0.0.12", features = ["mldsa65"] }
[patch.crates-io]
libp2p-noise = { path = "transport" }
hax-lib-macros = { path = "patches/hax-lib-macros" }
humantime-serde = { path = "patches/humantime-serde" }
"""


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import check_malachite_patches

    return check_malachite_patches


@pytest.mark.parametrize(
    "patch,parent", [(PATCH, "libcrux-ml-dsa"), ("humantime-serde", "malachitebft-sync")]
)
def test_changes_only_one_patch_and_its_optional_parent_pins(check, patch, parent):
    expected = tomllib.loads(MANIFEST)
    del expected["patch"]["crates-io"][patch]
    for upgrades in (False, True):
        raw = check.candidate_manifest(MANIFEST, patch, upgrades)
        if upgrades:
            expected["dependencies"][parent]["version"] = "*"
        assert tomllib.loads(raw) == expected


def test_unknown_patch_layout_cannot_look_like_a_success(check):
    with pytest.raises(ValueError):
        check.candidate_manifest(MANIFEST.replace("patches/hax-lib-macros", "other"), PATCH, False)
    with pytest.raises(ValueError):
        check.candidate_manifest(MANIFEST.replace("transport", "other"), PATCH, False)


def test_probe_never_changes_checkout_or_builds_unreviewed_packages(check, monkeypatch, tmp_path):
    for folder in ("src", "transport", "patches"):
        (tmp_path / folder).mkdir()
    (tmp_path / "transport/Cargo.toml").touch()
    (tmp_path / "build.rs").touch()
    (tmp_path / "Cargo.toml").write_text(MANIFEST)
    original = b"# shipping lockfile"
    (tmp_path / "Cargo.lock").write_bytes(original)
    directories = []

    def cargo(args, *, cwd, **kwargs):
        assert cwd != tmp_path and tmp_path not in cwd.parents
        if args[:2] == ["cargo", "generate-lockfile"]:
            assert kwargs["check"]
            directories.append(cwd)
            assert not (cwd / "Cargo.lock").exists()
            assert (cwd / "transport/Cargo.toml").is_file()
            (cwd / "Cargo.lock").write_text(
                '[[package]]\nname="libp2p-noise"\nversion="0.47.0"\n'
                '[[package]]\nname="proc-macro-error2"\nversion="2.0.1"\n'
            )
            return subprocess.CompletedProcess(args, 0)
        assert args[:2] == ["cargo", "audit"]
        assert not kwargs["check"]  # Known warnings also return a nonzero exit code.
        return subprocess.CompletedProcess(args, 1, stdout=json.dumps(known_report()))

    monkeypatch.setattr(subprocess, "run", cargo)
    result = check.probe(tmp_path, PATCH, False)
    assert result.startswith("KEEP") and "proc-macro-error2@2.0.1" in result
    assert directories and not directories[0].exists()
    assert (tmp_path / "Cargo.lock").read_bytes() == original
    assert (tmp_path / "Cargo.toml").read_text() == MANIFEST


def test_missing_audit_sections_are_errors(check):
    for report in ({"warnings": {}}, {"vulnerabilities": {"list": []}}):
        with pytest.raises(ValueError):
            check.verdict(subprocess.CompletedProcess([], 0, stdout=json.dumps(report)), PATCH)


def test_transport_must_remain_local_and_unique(check):
    local = {"name": "libp2p-noise", "version": "0.47.0"}
    registry = dict(local, source="registry+https://example.invalid")
    check.check_transport([local])
    for graph in ([], [registry], [local, registry]):
        with pytest.raises(ValueError):
            check.check_transport(graph)


def known_report():
    return {
        "warnings": {
            "unmaintained": [
                {"package": {"name": "proc-macro-error2"}, "advisory": {"id": "RUSTSEC-2026-0173"}}
            ]
        },
        "vulnerabilities": {"list": []},
    }


def test_advisories_and_broken_tools_never_look_clean(check):
    report = known_report()
    result = subprocess.CompletedProcess([], 1, stdout=json.dumps(report))
    assert check.verdict(result, PATCH) == "KEEP"
    assert check.verdict(result, "netlink-packet-core") == "BLOCKED"
    clean = {"warnings": {}, "vulnerabilities": {"list": []}}
    assert (
        check.verdict(subprocess.CompletedProcess([], 0, stdout=json.dumps(clean)), PATCH)
        == "REVIEW"
    )
    clean["vulnerabilities"]["list"].append({"advisory": {"id": "new"}})
    assert (
        check.verdict(subprocess.CompletedProcess([], 1, stdout=json.dumps(clean)), PATCH)
        == "BLOCKED"
    )
    with pytest.raises(ValueError):
        check.verdict(subprocess.CompletedProcess([], 2, stdout=result.stdout), PATCH)
    report["warnings"]["unsound"] = report["warnings"]["unmaintained"]
    assert (
        check.verdict(subprocess.CompletedProcess([], 1, stdout=json.dumps(report)), PATCH)
        == "BLOCKED"
    )
    for output in ("", "{}", '{"warnings": {}, "vulnerabilities":{"list":[]}}'):
        with pytest.raises(ValueError):
            check.verdict(subprocess.CompletedProcess([], 1, stdout=output), PATCH)


def test_run_checks_active_patches_and_surfaces_failures(check, monkeypatch, tmp_path, capsys):
    (tmp_path / "Cargo.toml").write_text(MANIFEST)
    monkeypatch.setattr(check, "NODE", tmp_path)
    trials = []

    def probe(node, patch, upgrades):
        trials.append((patch, upgrades))
        if patch == PATCH:
            return "REVIEW candidate"
        if upgrades:
            raise OSError("no registry")
        return "KEEP original"

    monkeypatch.setattr(check, "probe", probe)
    assert check.main() == 1
    assert trials == [("humantime-serde", False), ("humantime-serde", True), (PATCH, False)]
    result = capsys.readouterr()
    assert "no registry" in result.err and "REVIEW" in result.out
    monkeypatch.setattr(check, "probe", lambda *_: "BLOCKED advisory")
    assert check.main() == 1
    monkeypatch.setattr(check, "probe", lambda *_: "KEEP current")
    assert check.main() == 0

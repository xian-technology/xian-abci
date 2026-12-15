"""Resolve and audit each compatibility patch removal without building new code."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

NODE = Path(__file__).resolve().parents[1] / "malachite-node"
# Keep the separate libp2p-noise security transport in every probe.
PATCHES = {
    "humantime-serde": ("humantime", "malachitebft-", "RUSTSEC-2026-0542"),
    "netlink-packet-core": ("paste", "malachitebft-", "RUSTSEC-2024-0436"),
    "hax-lib-macros": ("proc-macro-error2", "libcrux-ml-dsa", "RUSTSEC-2026-0173"),
}


def relax_parent(text, dependencies, prefix):
    for name, spec in dependencies.items():
        if not name.startswith(prefix) or not isinstance(spec, dict):
            continue
        version = spec["version"]
        if not version.startswith("="):
            continue
        text = re.sub(
            rf'(?m)^({re.escape(name)}\s*=\s*\{{[^\n]*?version\s*=\s*"){re.escape(version)}"',
            r'\g<1>*"',
            text,
        )
        spec["version"] = "*"
    return text


def candidate_manifest(text, patch, upgrades):
    expected = tomllib.loads(text)
    removed = expected["patch"]["crates-io"].pop(patch)
    if removed != {"path": f"patches/{patch}"}:
        raise ValueError(f"unexpected patch source for {patch}")
    if expected["patch"]["crates-io"].get("libp2p-noise") != {"path": "transport"}:
        raise ValueError("unexpected Noise transport path")
    text = re.sub(rf"(?m)^{re.escape(patch)}\s*=.*$", "", text)
    if upgrades:
        text = relax_parent(text, expected["dependencies"], PATCHES[patch][1])
    if tomllib.loads(text) != expected:
        raise ValueError("unexpected manifest layout")
    return text


def check_transport(packages):
    noise = [p for p in packages if p["name"] == "libp2p-noise"]
    if len(noise) != 1 or "source" in noise[0]:
        raise ValueError("candidate would lose or bypass the local Noise transport")


def verdict(result, patch):
    if result.returncode not in (0, 1):
        raise ValueError(f"audit failed with exit code {result.returncode}")
    report = json.loads(result.stdout)
    if not isinstance(report.get("warnings"), dict) or not isinstance(
        report.get("vulnerabilities", {}).get("list"), list
    ):
        raise ValueError("incomplete audit report")
    blocker, _, advisory = PATCHES[patch]
    warnings = {
        (kind, item["package"]["name"], (item.get("advisory") or {}).get("id"))
        for kind, group in report["warnings"].items()
        for item in group
    }
    if report["vulnerabilities"]["list"]:
        return "BLOCKED"
    if warnings == {("unmaintained", blocker, advisory)}:
        return "KEEP"
    if warnings:
        return "BLOCKED"
    if result.returncode:
        raise ValueError("audit did not complete successfully")
    return "REVIEW"


def prepare(node, work, patch, upgrades):
    manifest = candidate_manifest((node / "Cargo.toml").read_text(), patch, upgrades)
    (work / "Cargo.toml").write_text(manifest)
    for folder in ("src", "transport", "patches"):
        shutil.copytree(node / folder, work / folder, ignore=shutil.ignore_patterns("target"))
    shutil.copyfile(node / "build.rs", work / "build.rs")


def probe(node, patch, upgrades):
    with tempfile.TemporaryDirectory(prefix="xian-patches-") as directory:
        work = Path(directory)
        prepare(node, work, patch, upgrades)
        subprocess.run(["cargo", "generate-lockfile", "--quiet"], cwd=work, check=True, timeout=180)
        packages = tomllib.loads((work / "Cargo.lock").read_text())["package"]
        check_transport(packages)
        audit = subprocess.run(
            ["cargo", "audit", "--deny", "warnings", "--json"],
            cwd=work,
            stdout=subprocess.PIPE,
            timeout=180,
            check=False,
        )
        status = verdict(audit, patch)
        relevant = {patch, PATCHES[patch][0], "arc-malachitebft-config", "libcrux-ml-dsa"}
        versions = " ".join(
            f"{p['name']}@{p['version']}" for p in packages if p["name"] in relevant
        )
        return f"{status} {patch} ({'parent upgrade' if upgrades else 'current pins'}) {versions}"


def main():
    active = tomllib.loads((NODE / "Cargo.toml").read_text())["patch"]["crates-io"]
    failed = False
    for patch in PATCHES:
        if patch not in active:
            continue
        for upgrades in (False, True):
            try:
                status = probe(NODE, patch, upgrades)
                print(status)
                failed |= status.startswith("BLOCKED")
                if status.startswith("REVIEW"):
                    break
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                print(f"ERROR {patch} (upgrades={upgrades}) {error}", file=sys.stderr)
                failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

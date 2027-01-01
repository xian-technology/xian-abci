from __future__ import annotations

import json
from argparse import ArgumentParser
from pathlib import Path

from xian.constants import Constants
from xian.services.state_snapshot import StateSnapshotManager
from xian.utils.config import load_genesis_data, load_xian_config


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(
        description="List, export, verify or import offline application state snapshots"
    )
    parser.add_argument("--home", type=Path, help="Xian application home containing config/")
    subparsers = parser.add_subparsers(dest="command", required=True)

    export = subparsers.add_parser("export")
    export.add_argument(
        "--output-path",
        type=str,
        help="Target .tar.gz file for the exported snapshot",
    )
    export.add_argument(
        "--force",
        action="store_true",
        help="Atomically switch the output to a new version",
    )

    verify = subparsers.add_parser("verify", help="Check the archive without installing it")
    import_cmd = subparsers.add_parser(
        "import", help="Restore application state with the node and BDS writers stopped"
    )
    for command in (verify, import_cmd):
        command.add_argument(
            "--input-path", type=Path, required=True, help="Source .tar.gz archive"
        )
        command.add_argument(
            "--expected-sha256", help="Expected archive digest from an independent source"
        )

    list_cmd = subparsers.add_parser("list")
    for command in (export, verify, import_cmd, list_cmd):
        command.add_argument(
            "--max-state-bytes",
            type=int,
            help="Local exported-state size limit in bytes (defaults to xian.toml or 256 MiB)",
        )
        command.add_argument(
            "--max-archive-bytes",
            type=int,
            help="Local compressed archive size limit in bytes (defaults to xian.toml or 256 MiB)",
        )
    return parser


def _build_manager(home: Path | None, overrides: dict) -> StateSnapshotManager:
    constants = Constants(home)
    config = load_xian_config(constants) if constants.XIAN_CONFIG.exists() else {}
    genesis = load_genesis_data(constants)
    return StateSnapshotManager.from_config(
        storage_home=constants.STORAGE_HOME,
        chain_id=genesis["chain_id"],
        reference_genesis=genesis,
        config={**config, **overrides},
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    overrides = {
        "snapshot_" + name: value
        for name in ("max_state_bytes", "max_archive_bytes")
        if (value := getattr(args, name)) is not None
    }
    manager = _build_manager(args.home, overrides)

    if args.command == "export":
        result = manager.export_snapshot(
            output_path=(
                Path(args.output_path).expanduser().absolute() if args.output_path else None
            ),
            force=args.force,
        )
        print(
            "State snapshot exported: "
            f"output_path={result['output_path']} "
            f"height={result['height']} "
            f"chunks={result['chunks']} "
            f"version_path={result['version_path']} "
            f"manifest_path={result['manifest_path']} "
            f"archive_sha256={result['archive_sha256']}"
        )
        return 0

    if args.command in ("verify", "import"):
        path = args.input_path.expanduser().absolute()
        if args.command == "verify":
            result = manager.verify_snapshot_archive(path, expected_sha256=args.expected_sha256)
            print(
                f"State snapshot verified: snapshot_path={result['snapshot_path']} "
                f"height={result['height']} archive_sha256={result['archive_sha256']}"
            )
        else:
            result = manager.import_snapshot_archive(path, expected_sha256=args.expected_sha256)
            print(
                "State snapshot imported: "
                f"snapshot_path={result['snapshot_path']} "
                f"stored_snapshot_path={result['stored_snapshot_path']} "
                f"height={result['height']}"
            )
        return 0

    records = [
        {
            "path": str(record.path),
            "height": record.height,
            "format": record.format,
            "chunks": record.chunks,
            "app_hash": record.app_hash_hex,
            "created_at": record.created_at,
        }
        for record in manager.list_snapshot_records()
    ]
    print(json.dumps(records, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

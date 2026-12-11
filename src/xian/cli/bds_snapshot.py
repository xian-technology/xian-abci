from __future__ import annotations

import asyncio
from argparse import ArgumentParser
from pathlib import Path

from xian.constants import Constants
from xian.services.bds.bds import BDS
from xian.services.bds.reindex import CometBftRpcClient, resolve_rpc_url
from xian.services.bds.runtime import resolve_bds_config
from xian.services.bds.snapshot import (
    default_snapshot_output_path,
    export_bds_snapshot,
    import_bds_snapshot,
)
from xian.utils.cometbft import load_genesis_data


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(description="Export or import BDS snapshots for fast bootstrap")
    parser.add_argument("--home", type=Path, help="Xian application home containing config/")
    subparsers = parser.add_subparsers(dest="command", required=True)

    export = subparsers.add_parser("export")
    export.add_argument(
        "--output-path",
        type=str,
        help="Target .tar.gz file for the exported BDS snapshot",
    )
    export.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing output file",
    )

    import_cmd = subparsers.add_parser("import")
    import_cmd.add_argument(
        "--input-path",
        type=str,
        required=True,
        help="Source .tar.gz snapshot file to import",
    )
    import_cmd.add_argument(
        "--clear-spool",
        action="store_true",
        help="Delete all local spool files after the snapshot is installed",
    )
    import_cmd.add_argument(
        "--expected-sha256",
        help="Verify the archive against a SHA-256 from an independently trusted publisher",
    )
    return parser


async def _run_export(*, constants: Constants, output_path: str | None, force: bool) -> dict:
    bds = BDS(config=resolve_bds_config(constants))
    genesis = load_genesis_data(constants)
    bds.follow_chain_start(genesis)
    try:
        await bds.open_storage()
        await bds.ensure_schema()
        if output_path is None:
            status = await bds.get_status()
            resolved_output = default_snapshot_output_path(
                output_dir=Path.cwd(),
                indexed_height=status["indexed"]["indexed_height"],
            )
        else:
            resolved_output = Path(output_path).expanduser().resolve()
        return await export_bds_snapshot(
            bds=bds,
            output_path=resolved_output,
            force=force,
            genesis=genesis,
        )
    finally:
        await bds.close()


async def _run_import(
    *, constants: Constants, input_path: str, clear_spool: bool, expected_sha256: str | None
) -> dict:
    bds = BDS(config=resolve_bds_config(constants))
    genesis = load_genesis_data(constants)
    bds.follow_chain_start(genesis)
    trusted_block_source = None
    if expected_sha256 is None:
        rpc_url = resolve_rpc_url(constants, configured_rpc_url=bds.config.rpc_url)
        trusted_block_source = CometBftRpcClient(rpc_url)
    try:
        await bds.open_storage()
        return await import_bds_snapshot(
            bds=bds,
            snapshot_path=Path(input_path).expanduser().resolve(),
            clear_spool=clear_spool,
            trusted_block_source=trusted_block_source,
            expected_sha256=expected_sha256,
            genesis=genesis,
        )
    finally:
        if trusted_block_source is not None:
            await trusted_block_source.close()
        await bds.close()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    constants = Constants(args.home)

    if args.command == "export":
        result = asyncio.run(
            _run_export(constants=constants, output_path=args.output_path, force=args.force)
        )
        print(
            "BDS snapshot exported: "
            f"output_path={result['output_path']} "
            f"indexed_height={result['indexed_height']}"
        )
    else:
        result = asyncio.run(
            _run_import(
                constants=constants,
                input_path=args.input_path,
                clear_spool=args.clear_spool,
                expected_sha256=args.expected_sha256,
            )
        )
        print(
            "BDS snapshot imported: "
            f"snapshot_path={result['snapshot_path']} "
            f"indexed_height={result['indexed_height']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

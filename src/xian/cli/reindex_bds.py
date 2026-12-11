from __future__ import annotations

import asyncio
from argparse import ArgumentParser
from pathlib import Path

from xian.constants import Constants
from xian.services.bds.reindex import run_bds_reindex


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(
        description="Backfill or catch up the local BDS index from the node RPC"
    )
    parser.add_argument("--home", type=Path, help="Xian application home containing config/")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument(
        "--rpc-url",
        type=str,
        help="RPC source checked against locally retained history at every height",
    )
    sources.add_argument(
        "--trusted-archive-rpc-url",
        help="Operator-trusted archival RPC for pruned history (requires a matching local checkpoint)",
    )
    parser.add_argument(
        "--start-height",
        type=int,
        help="Assert the next height to index (must equal the next required height)",
    )
    parser.add_argument(
        "--end-height",
        type=int,
        help="Last block height to backfill (defaults to latest local height)",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Reset the BDS database and rebuild from the chain's initial height",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    plan = asyncio.run(
        run_bds_reindex(
            constants=Constants(args.home),
            rpc_url=args.rpc_url,
            trusted_archive_rpc_url=args.trusted_archive_rpc_url,
            start_height=args.start_height,
            end_height=args.end_height,
            reset=args.reset,
        )
    )
    print(
        "BDS reindex complete: "
        f"indexed_height={plan.resulting_indexed_height} "
        f"range={plan.start_height}-{plan.end_height} "
        f"latest_height={plan.latest_height}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

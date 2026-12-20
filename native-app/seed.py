"""Build a height-zero LMDB fixture for offline replay in this source checkout."""

import asyncio
import hashlib
import shutil
from argparse import ArgumentParser
from pathlib import Path
from runpy import run_path

from xian.constants import Constants
from xian.xian_abci import Xian


async def seed(genesis: Path, home: Path) -> Path:
    # Use the same InitChain request as the integration replay corpus.
    requests = Path(__file__).resolve().parents[1] / "tests/node_requests.py"
    init_request = run_path(str(requests))["init_request"]

    home.mkdir(mode=0o700, parents=True)
    constants = Constants(home)
    constants.GENESIS.parent.mkdir()
    shutil.copyfile(genesis, constants.GENESIS)
    try:
        app = await Xian.create(constants=constants)
    except SystemExit as exc:
        # Some startup refusals exit without an explicit failure code.
        raise RuntimeError("Cannot initialize the replay application") from exc
    try:
        await app.init_chain(init_request(app.genesis))
        lmdb = app.client.raw_driver.storage_path.absolute()
    finally:
        await app.close()

    with constants.GENESIS.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    (home / "replay-seed").write_text(digest, encoding="ascii")
    return lmdb


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("genesis", type=Path)
    parser.add_argument("home", type=Path, help="New, disposable replay home")
    args = parser.parse_args()
    print(asyncio.run(seed(args.genesis, args.home)))

"""One private socket per replica restore, using the existing crash replay corpus."""

import asyncio
import hashlib
import os
import subprocess
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from abci_node import AbciNode, local_genesis, node_constants, validator_key
from test_crash_replay import _blocks

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import (
    MisbehaviorType,
    RequestFinalizeBlock,
    RequestInfo,
    RequestProcessProposal,
    ResponseProcessProposal,
)
from abci.utils import read_message, write_message
from xian.constants import Constants
from xian.malachite_application import committed_checkpoint

BINARY = os.environ.get("XIAN_REPLAY_BIN")
pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
NATIVE_ENV = {**os.environ, "PATH": "/nonexistent"}


def init_home(genesis, home):
    subprocess.run([BINARY, "init", genesis, home], env=NATIVE_ENV, check=True)


async def connect_replica(process, path):
    # bind creates the path before listen makes it usable. Match Malachite's
    # startup retries, but never retry a session after it connects.
    async with asyncio.timeout(15):
        while True:
            assert process.returncode is None
            try:
                return await asyncio.open_unix_connection(path)
            except (FileNotFoundError, ConnectionRefusedError):
                await asyncio.sleep(0.01)


@asynccontextmanager
async def replica(home):
    process = await asyncio.create_subprocess_exec(BINARY, home, env=NATIVE_ENV)
    try:
        reader, writer = await connect_replica(process, home / "replay.sock")

        async def exchange(**fields):
            writer.write(write_message(wire.Request(**fields)))
            await writer.drain()
            return await asyncio.wait_for(read_message(reader, wire.Response), 15)

        try:
            hello = wire.Open(version=1, role=wire.ROLE_CONSENSUS)
            assert await exchange(open=hello) == wire.Response(open=hello)
            yield exchange, process
        finally:
            writer.close()
            await writer.wait_closed()
        await asyncio.wait_for(process.wait(), 10)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def replay(node, home):
    request = node.init_request()
    first = await node.app.init_chain(request)
    async with replica(home) as (call, _):
        assert await call(init_chain=request) == wire.Response(init_chain=first)
    async with replica(home) as (call, _):
        expected = await node.app.check_tx(b"offline")
        assert await call(check_tx={"tx": b"offline"}) == wire.Response(check_tx=expected)
    for height, txs in enumerate([*_blocks(), []], 1):
        parent = await node.app.malachite_info(RequestInfo())
        fields = node._block_fields(height, txs)
        proposal = RequestProcessProposal(**fields)
        decided = wire.FinalizeBlock(
            parent=committed_checkpoint(node.app.client.raw_driver),
            block=RequestFinalizeBlock(**fields),
        )
        if height == 1:
            await check_boundaries(home, decided, proposal)
        if height == 3:
            vote = decided.block.misbehavior.add(
                type=MisbehaviorType.DUPLICATE_VOTE,
                height=1,
                total_voting_power=10,
                time=node._block_fields(1, [])["time"],
            )
            vote.validator.address = hashlib.sha256(bytes.fromhex(validator_key())).digest()[:20]
            vote.validator.power = 10
            proposal.misbehavior.add().CopyFrom(vote)
        result = await node.app.process_proposal(proposal)
        assert result.status == ResponseProcessProposal.ACCEPT
        expected = await node.app.finalize_decided_block(decided)
        commit = wire.CommitBlock(
            checkpoint=wire.Checkpoint(height=height, app_hash=expected.app_hash),
            block_id=decided.block.hash,
        )
        point = await node.app.commit_decided_block(commit)
        async with replica(home) as (call, process):
            assert await call(info=RequestInfo()) == wire.Response(info=parent)
            assert await call(process_proposal=proposal) == wire.Response(process_proposal=result)
            assert await call(finalize_block=decided) == wire.Response(finalize_block=expected)
            assert await call(info=RequestInfo()) == wire.Response(info=parent)
            process.kill()
            await process.wait()
        async with replica(home) as (call, process):
            assert await call(info=RequestInfo()) == wire.Response(info=parent)
            assert await call(finalize_block=decided) == wire.Response(finalize_block=expected)
            wrong = wire.CommitBlock(checkpoint=point, block_id=b"x" * 32)
            assert (await call(commit_block=wrong)).error
        assert process.returncode != 0
        async with replica(home) as (call, process):
            assert await call(finalize_block=decided) == wire.Response(finalize_block=expected)
            assert await call(commit_block=commit) == wire.Response(commit_block=point)
            process.kill()
            await process.wait()
        async with replica(home) as (call, process):
            assert await call(commit_block=commit) == wire.Response(commit_block=point)
            info = await node.app.malachite_info(RequestInfo())
            assert await call(info=RequestInfo()) == wire.Response(info=info)
            assert (await call(finalize_block=decided)).error

    # The reference application can reopen the native store, reconstruct the
    # state root and reconcile its derived JSON mirror after a rollback.
    reader = await AbciNode(Constants(home)).start()
    try:
        assert await reader.app.malachite_info(RequestInfo()) == info
    finally:
        await reader.stop()


async def check_boundaries(home, decided, proposal):
    wrong = wire.FinalizeBlock(parent=wire.Checkpoint(app_hash=b"?" * 32), block=decided.block)
    async with replica(home) as (call, _):
        assert (await call(finalize_block=wrong)).error
    async with replica(home) as (call, _):
        for bad in (
            RequestProcessProposal(height=1, hash=proposal.hash),
            RequestProcessProposal(height=1, time=proposal.time),
            RequestProcessProposal(height=2, time=proposal.time, hash=proposal.hash),
            RequestProcessProposal(height=1, time=proposal.time, hash=proposal.hash, txs=[b"?"]),
        ):
            assert (
                await call(process_proposal=bad)
            ).process_proposal.status == ResponseProcessProposal.REJECT


def test_native_replay_and_recovery(tmp_path):
    async def run(home):
        node = await AbciNode(node_constants(tmp_path, local_genesis())).start()
        try:
            init_home(node.constants.GENESIS, home)
            await replay(node, home)
        finally:
            await node.stop()

    # Unix socket paths are short on Darwin.
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        asyncio.run(run(Path(directory) / "replica"))


def test_snapshot_home_pins_genesis_and_waits_for_install(tmp_path):
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        home = Path(directory) / "replica"
        genesis = node_constants(tmp_path, local_genesis()).GENESIS

        def command(*args, succeeds=True):
            result = subprocess.run(
                [BINARY, *args, home], env=NATIVE_ENV, capture_output=True, timeout=5
            )
            assert (result.returncode == 0) == succeeds, result.stderr

        command("init-snapshot", genesis)
        pin = (home / "replay-seed").read_text()
        assert pin == hashlib.sha256(genesis.read_bytes()).hexdigest()
        assert home.stat().st_mode & 0o777 == 0o700
        command("check-home")
        command("serve", succeeds=False)
        command("init", genesis, succeeds=False)
        command("init-snapshot", genesis, succeeds=False)
        assert not (home / "xian/lmdb/data.mdb").exists()
        assert not (home / "replay.sock").exists()
        config = home / "config/genesis.json"
        assert config.read_bytes() == genesis.read_bytes()
        config.write_bytes(genesis.read_bytes() + b"\n")
        command("check-home", succeeds=False)

"""One private admission stream beside the replay consensus session."""

import asyncio
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from abci_node import FOUNDER, AbciNode, local_genesis, node_constants, signed_tx, validator_key
from test_native_replay import BINARY, NATIVE_ENV, connect_replica, init_home

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import RequestFinalizeBlock, RequestInfo
from abci.utils import read_message, write_message
from xian.malachite_application import committed_checkpoint

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


@asynccontextmanager
async def connection(server, path, *, wait_for_release=False):
    reader, writer = await connect_replica(server, path)

    async def exchange(**fields):
        writer.write(write_message(wire.Request(**fields)))
        await writer.drain()
        return await asyncio.wait_for(read_message(reader, wire.Response), 5)

    try:
        yield exchange
        if wait_for_release:
            writer.write_eof()
            assert await asyncio.wait_for(reader.read(), 5) == b""
    finally:
        writer.close()
        await writer.wait_closed()


def hello(role):
    return wire.Open(version=1, role=role)


async def check_roles(server, path, consensus, admission):
    for role in [wire.ROLE_CONSENSUS, wire.ROLE_ADMISSION]:
        async with connection(server, path) as extra:
            assert (await extra(open=hello(role))).error
    assert (
        await admission(info={})
    ).error == "operation is unavailable on the admission connection"
    assert (await admission(recheck_batch={})).error
    assert (await consensus(info={})).HasField("info")


async def check_commit(node, consensus, admission):
    request = node.init_request()
    assert await consensus(init_chain=request) == wire.Response(
        init_chain=await node.app.init_chain(request)
    )
    tx = signed_tx(FOUNDER, "currency", "transfer", {"amount": 1, "to": validator_key()}, nonce=0)
    expected = wire.Response(check_tx=await node.app.check_tx(tx))
    assert expected.check_tx.code == 0
    # Both applications name the pair the node's mempool keeps unique.
    assert (expected.check_tx.sender, expected.check_tx.nonce) == (FOUNDER.public_key, 0)
    check, info = await asyncio.gather(admission(check_tx={"tx": tx}), consensus(info={}))
    assert check == expected
    assert info == wire.Response(info=await node.app.malachite_info(RequestInfo()))
    block = wire.FinalizeBlock(
        parent=committed_checkpoint(node.app.client.raw_driver),
        block=RequestFinalizeBlock(**node._block_fields(1, [tx])),
    )
    decided = await node.app.finalize_decided_block(block)
    assert await consensus(finalize_block=block) == wire.Response(finalize_block=decided)
    # Finalize staged this sender's nonce. Both streams still see the parent.
    assert await admission(check_tx={"tx": tx}) == expected
    batch = wire.RecheckBatch(checkpoint=block.parent, transactions=[tx, tx])
    assert (await consensus(recheck_batch=batch)).recheck_batch.codes == [0, 0]
    commit = wire.CommitBlock(
        checkpoint=wire.Checkpoint(height=1, app_hash=decided.app_hash), block_id=block.block.hash
    )
    assert await consensus(commit_block=commit) == wire.Response(
        commit_block=await node.app.commit_decided_block(commit)
    )
    after = wire.Response(check_tx=await node.app.check_tx(tx))
    assert after.check_tx.code != 0
    assert await admission(check_tx={"tx": tx}) == after
    assert (await consensus(recheck_batch=batch)).error
    batch.checkpoint.CopyFrom(commit.checkpoint)
    assert (await consensus(recheck_batch=batch)).recheck_batch.codes == [1, 1]


async def run_pair(node, home):
    init_home(node.constants.GENESIS, home)
    await interrupt_pair(home)
    assert (home / "replay.sock").is_socket()
    path = home / "replay.sock"
    server = await asyncio.create_subprocess_exec(BINARY, "serve", home, env=NATIVE_ENV)
    try:
        async with connection(server, path) as early:
            assert (await early(open=hello(wire.ROLE_ADMISSION))).error
        async with connection(server, path) as consensus:
            primary = hello(wire.ROLE_CONSENSUS)
            assert await consensus(open=primary) == wire.Response(open=primary)
            async with connection(server, path, wait_for_release=True) as admission:
                secondary = hello(wire.ROLE_ADMISSION)
                assert await admission(open=secondary) == wire.Response(open=secondary)
                await check_roles(server, path, consensus, admission)
                await check_commit(node, consensus, admission)
            # Reconnect and deliberately keep the second stream idle at consensus EOF.
            reader, writer = await connect_replica(server, path)
            writer.write(write_message(wire.Request(open=secondary)))
            await writer.drain()
            assert await asyncio.wait_for(read_message(reader, wire.Response), 5) == wire.Response(
                open=secondary
            )
        try:
            assert await asyncio.wait_for(server.wait(), 5) == 0
            assert not path.exists()
            assert await asyncio.wait_for(reader.read(), 5) == b""
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        if server.returncode is None:
            server.kill()
            await server.wait()


def test_admission_follows_consensus_lifetime_and_committed_state(tmp_path):
    async def run():
        node = await AbciNode(node_constants(tmp_path, local_genesis())).start()
        try:
            with tempfile.TemporaryDirectory(dir="/tmp") as directory:
                await run_pair(node, Path(directory) / "native")
        finally:
            await node.stop()

    asyncio.run(run())


async def interrupt_pair(home):
    server = await asyncio.create_subprocess_exec(BINARY, "serve", home, env=NATIVE_ENV)
    try:
        async with connection(server, home / "replay.sock") as consensus:
            primary = hello(wire.ROLE_CONSENSUS)
            assert await consensus(open=primary) == wire.Response(open=primary)
            duplicate = await asyncio.create_subprocess_exec(BINARY, "serve", home, env=NATIVE_ENV)
            try:
                assert await asyncio.wait_for(duplicate.wait(), 5) != 0
            finally:
                if duplicate.returncode is None:
                    duplicate.kill()
                    await duplicate.wait()
            assert (await consensus(info={})).HasField("info")
            server.kill()
            await server.wait()
    finally:
        if server.returncode is None:
            server.kill()
            await server.wait()

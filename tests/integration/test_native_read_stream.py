"""One-shot private application reads alongside both persistent streams."""

import asyncio
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import pytest
from abci_node import AbciNode, local_genesis, node_constants
from test_native_admission_stream import connection, hello
from test_native_replay import BINARY, NATIVE_ENV, connect_replica, init_home

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import RequestInfo, RequestQuery
from abci.malachite_server import MAX_READERS
from abci.utils import read_message, write_message

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


async def read(server, path, **fields):
    reader, writer = await connect_replica(server, path)
    try:
        start = hello(wire.ROLE_READ)
        writer.write(write_message(wire.Request(open=start)))
        await writer.drain()
        assert await asyncio.wait_for(read_message(reader, wire.Response), 5) == wire.Response(
            open=start
        )
        writer.write(write_message(wire.Request(**fields)))
        await writer.drain()
        response = await asyncio.wait_for(read_message(reader, wire.Response), 5)
        assert await asyncio.wait_for(reader.read(), 5) == b""
        return response
    finally:
        writer.close()
        await writer.wait_closed()


@asynccontextmanager
async def serving(home):
    server = await asyncio.create_subprocess_exec(BINARY, "serve", home, env=NATIVE_ENV)
    try:
        yield server, home / "replay.sock"
        assert await asyncio.wait_for(server.wait(), 5) == 0
    finally:
        if server.returncode is None:
            server.kill()
            await server.wait()


@asynccontextmanager
async def stream(server, path, role):
    async with connection(server, path) as exchange:
        start = hello(role)
        assert await exchange(open=start) == wire.Response(open=start)
        yield exchange


async def check_reader_slots(server, path, consensus):
    async with AsyncExitStack() as stack:
        readers = [
            await stack.enter_async_context(stream(server, path, wire.ROLE_READ))
            for _ in range(MAX_READERS)
        ]
        async with connection(server, path) as excess:
            assert (await excess(open=hello(wire.ROLE_READ))).error == "too many Malachite readers"
        info = await consensus(info={})
        assert info.HasField("info")
        assert await readers.pop()(info={}) == info
        assert await read(server, path, info={}) == info


async def compare_roles(server, path, node, consensus, admission):
    request = node.init_request()
    assert await consensus(init_chain=request) == wire.Response(
        init_chain=await node.app.init_chain(request)
    )
    expected = wire.Response(info=await node.app.malachite_info(RequestInfo()))
    ping = RequestQuery(path="/ping")
    get = RequestQuery(path="/get/__chi_minimums")
    tx = b"invalid"
    results = await asyncio.gather(
        read(server, path, query=ping),
        read(server, path, query=get),
        read(server, path, info={}),
        admission(check_tx={"tx": tx}),
        consensus(info={}),
    )
    assert results == [
        wire.Response(query=await node.app.query(ping)),
        wire.Response(query=await node.app.query(get)),
        expected,
        wire.Response(check_tx=await node.app.check_tx(tx)),
        expected,
    ]
    assert (
        await consensus(query=ping)
    ).error == "operation is unavailable on the consensus connection"
    assert (
        await admission(query=ping)
    ).error == "operation is unavailable on the admission connection"
    for operation in ["commit_block", "finalize_block", "init_chain", "check_tx"]:
        response = await read(server, path, **{operation: {}})
        assert response.error == "operation is unavailable on the read connection"
    assert await consensus(info={}) == expected


async def exercise(node, home):
    init_home(node.constants.GENESIS, home)
    async with serving(home) as (server, path):
        # The reader is independent of the order in which the node connects.
        early = await read(server, path, info={})
        async with stream(server, path, wire.ROLE_CONSENSUS) as consensus:
            assert early == await consensus(info={})
            async with stream(server, path, wire.ROLE_ADMISSION) as admission:
                await compare_roles(server, path, node, consensus, admission)
                await check_reader_slots(server, path, consensus)


def test_native_read_streams_are_single_use_and_separate_from_writers(tmp_path):
    async def run():
        node = await AbciNode(node_constants(tmp_path, local_genesis())).start()
        try:
            with tempfile.TemporaryDirectory(dir="/tmp") as directory:
                await exercise(node, Path(directory) / "native")
        finally:
            await node.stop()

    asyncio.run(run())

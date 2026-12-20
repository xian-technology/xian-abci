"""Compare complete query responses and reopen both stores after the session."""

from contextlib import asynccontextmanager

from test_native_accounts import history as stores
from test_native_patches import install, resolve_state_patch_dir
from test_native_read_stream import read, serving, stream

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import RequestFinalizeBlock, RequestQuery
from xian.constants import Constants
from xian.malachite_application import committed_checkpoint


class QueryHistory:
    def __init__(self, base, server, path, call):
        self.node = base.node
        self.home = base.home
        self.server = server
        self.path = path
        self.call = call
        self.height = 1

    async def query(self, path, data=b"", height=0, prove=False):
        request = RequestQuery(path=path, data=data, height=height, prove=prove)
        expected = await self.node.app.query(request)
        actual = await read(self.server, self.path, query=request)
        assert actual == wire.Response(query=expected), (path[:100], actual, expected)
        return actual.query

    async def finalize(self, txs):
        parent = committed_checkpoint(self.node.app.client.raw_driver)
        request = wire.FinalizeBlock(
            parent=parent, block=RequestFinalizeBlock(**self.node._block_fields(self.height, txs))
        )
        expected = await self.node.finalize_block(self.height, txs)
        assert await self.call(finalize_block=request) == wire.Response(finalize_block=expected)
        return expected

    async def commit(self):
        checkpoint = await self.node.commit()
        assert await self.call(commit_block=self.node._commit) == wire.Response(
            commit_block=checkpoint
        )
        self.height += 1

    async def block(self, txs, *, codes=None):
        expected = await self.finalize(txs)
        assert [r.code for r in expected.tx_results] == (codes or [0] * len(txs))
        await self.commit()
        return expected


@asynccontextmanager
async def history(tmp_path, genesis, patches=None):
    async with stores(tmp_path, genesis) as base:
        if patches is not None:
            install(base, patches)
            # Absolute bundle paths are part of the local inventory query.
            directory = resolve_state_patch_dir(Constants(base.home))
            base.node.app.state_patch_manager.load_patches(directory)
        async with (
            serving(base.home) as (server, path),
            stream(server, path, wire.ROLE_CONSENSUS) as call,
        ):
            yield QueryHistory(base, server, path, call)

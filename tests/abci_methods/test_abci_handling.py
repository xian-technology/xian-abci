import logging
import unittest

import pytest

from abci.malachite.v1.types_pb2 import (
    RequestFinalizeBlock,
    RequestInfo,
    RequestPrepareProposal,
    RequestProcessProposal,
    RequestQuery,
    ResponseCheckTx,
    ResponseFinalizeBlock,
    ResponseInfo,
    ResponseInitChain,
    ResponsePrepareProposal,
    ResponseProcessProposal,
    ResponseQuery,
)
from xian.xian_abci import Xian

# Disable any kind of logging
logging.disable(logging.CRITICAL)


@pytest.mark.usefixtures("node_fixture")
class TestXianHandler(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = await Xian.create(constants=self.constants)
        self.addCleanup(self.app.client.close)
        self.addAsyncCleanup(self.app.close)
        self.app.current_block_meta = {"height": 0, "nanos": 0}
        self.app.merkle_root_hash = b""

    async def test_info(self):
        req = RequestInfo(version="16")
        resp = await self.app.info(req)
        self.assertIsInstance(resp, ResponseInfo)

    async def test_init_chain(self):
        from node_requests import init_request

        req = init_request(self.app.genesis)
        resp = await self.app.init_chain(req)
        self.assertIsInstance(resp, ResponseInitChain)
        self.assertEqual(
            resp.app_hash.hex(),
            self.app.genesis["abci_genesis"]["hash"],
        )

    async def test_check_tx(self):
        resp = await self.app.check_tx(b"test_tx_data")
        self.assertIsInstance(resp, ResponseCheckTx)

    async def test_query(self):
        req = RequestQuery(path="/contract_source/currency")
        resp = await self.app.query(req)
        self.assertIsInstance(resp, ResponseQuery)

    async def test_finalize_block(self):
        req = RequestFinalizeBlock()
        resp = await self.app._finalize_block(req)
        self.assertIsInstance(resp, ResponseFinalizeBlock)

    async def test_prepare_proposal(self):
        req = RequestPrepareProposal()
        resp = await self.app.prepare_proposal(req)
        self.assertIsInstance(resp, ResponsePrepareProposal)

    async def test_process_proposal(self):
        req = RequestProcessProposal()
        resp = await self.app._process_proposal(req)
        self.assertIsInstance(resp, ResponseProcessProposal)


if __name__ == "__main__":
    unittest.main()

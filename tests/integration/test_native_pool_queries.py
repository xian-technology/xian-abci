"""Both hosts expose one committed snapshot for every native pool page."""

import asyncio

import pytest
from native_matrict_helpers import approval, mint, pool_genesis
from native_query_helpers import history
from test_matrict_deposit import CHAIN, POOL_ID
from test_native_policy_queries import value
from test_native_replay import BINARY

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


def test_native_pool_ledger_follows_commit(tmp_path):
    async def run():
        genesis, keys = pool_genesis()
        async with history(tmp_path, genesis) as chain:
            status = await value(chain, "/matrict/status")
            assert status["enabled"] and status["pool_id"] == POOL_ID
            assert status["chain_id"] == CHAIN and status["note_count"] == 0
            assert (await value(chain, "/matrict/notes"))["notes"] == []
            block = await chain.finalize([approval(keys), mint(keys)])
            assert [r.code for r in block.tx_results] == [0, 0]
            assert await value(chain, "/matrict/status") == status
            assert (await value(chain, "/matrict/notes"))["notes"] == []
            await chain.commit()
            status = await value(chain, "/matrict/status")
            assert status["note_count"] == 2 and status["serial_count"] == 0
            for kind, count in (("status", 4), ("notes", 4), ("serials", 0)):
                proven = await value(chain, f"/matrict/{kind}/proof=1")
                assert len(proven.pop("proofs")) == count
                assert proven == await value(chain, f"/matrict/{kind}")
            page = await value(chain, "/matrict/notes")
            assert page["app_hash"] == status["app_hash"] and page["next"] == 2
            assert [row["output_index"] for row in page["notes"]] == [0, 1]
            for index in range(2):
                single = await value(chain, f"/matrict/notes/start={index}/limit=1")
                assert single["notes"] == [page["notes"][index]]
                assert single["next"] == index + 1
            assert (await value(chain, "/matrict/notes/start=2"))["notes"] == []
            assert (await value(chain, "/matrict/serials"))["serials"] == []
            for arg in ["start=3", "start=01", "start=+1", "start=１", "start=1/start=0"]:
                assert (await chain.query(f"/matrict/notes/{arg}")).code == 1
            assert page["height"] == 1

    asyncio.run(run())

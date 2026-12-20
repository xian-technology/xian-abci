"""Compare strict private-pool calls on the Python and Rust application hosts."""

import asyncio
import json

import pytest
from native_matrict_helpers import approval, mint, pool_genesis
from native_query_helpers import history as queries
from test_matrict_deposit import RECORD
from test_native_accounts import FOUNDER_ID, history
from test_native_admission import checks
from test_native_proposals import pack
from test_native_replay import BINARY, replica
from test_native_simulation import simulate

from xian.matrict import POOL

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


def test_native_private_deposit_proposal_and_reopen(tmp_path):
    async def run():
        genesis, keys = pool_genesis()
        async with history(tmp_path, genesis) as chain:
            approve, first, repeat = approval(keys), mint(keys), mint(keys, 2)
            await checks(chain, [(approve, 0), (first, 0)])
            async with replica(chain.home) as (call, _):
                chosen = await pack(chain, call, [first, approve], [approve, first])
            interrupted = await chain.interrupted(chosen)
            assert await chain.block(chosen) == interrupted
            await checks(chain, [(first, 1), (repeat, 0)])
            # Fresh authorization allows the call. Execution rejects reused
            # output keys and must roll back both the transfer and the notes.
            block = await chain.block([repeat], codes=[1])
            assert "Output key already used" in json.loads(block.tx_results[0].data)["result"]
            driver = chain.node.app.client.raw_driver
            assert driver.get(f"{POOL}.note_count") == 2
            assert driver.get(f"{POOL}.escrow_atoms") == 100_000_000
            assert driver.get(f"currency.balances:{POOL}") == 1
            assert driver.get(f"currency.approvals:{FOUNDER_ID}:{POOL}") == 999
            await chain.block([])

    asyncio.run(run())


def test_native_private_deposit_estimate_and_rollback(tmp_path):
    async def run():
        genesis, keys = pool_genesis()
        call = dict(sender=FOUNDER_ID, contract=POOL, function="deposit", kwargs={"record": RECORD})
        count = f"/get/{POOL}.note_count"
        async with queries(tmp_path, genesis) as chain:
            denied = await simulate(chain, call)
            assert denied["status"] == 1 and "approved" in denied["result"]
            await chain.block([approval(keys)])
            quote = await simulate(chain, call)
            assert quote["status"] == 0
            cost = quote["chi_used"]
            writes = {row["key"]: row["value"] for row in quote["state"]}
            assert writes[f"{POOL}.note_count"] == 2
            assert (await chain.query(count)).value == b"0"
            short = await chain.block([mint(keys, chi=cost - 1)], codes=[1])
            assert "Out of chi" in json.loads(short.tx_results[0].data)["result"]
            assert (await chain.query(count)).value == b"0"
            block = await chain.finalize([mint(keys, 2, chi=cost)])
            result = block.tx_results[0]
            assert result.code == 0 and json.loads(result.data)["chi_used"] == cost
            assert (await chain.query(count)).value == b"0"
            assert (await simulate(chain, call))["status"] == 0
            await chain.commit()
            assert (await chain.query(count)).value == b"2"
            duplicate = await simulate(chain, call)
            assert duplicate["status"] == 1 and "Output key already used" in duplicate["result"]

    asyncio.run(run())

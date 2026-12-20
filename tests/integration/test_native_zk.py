"""Current validators must preserve the retirement of the historical zk host."""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest
from abci_node import FOUNDER, AbciNode, local_genesis, node_constants, signed_tx
from engine_parity_contracts import DEPLOYED_ZK
from native_matrict_helpers import pool_genesis
from native_query_helpers import history
from node_requests import init_request
from test_crash_replay import COUNTER
from test_native_genesis import native_rows
from test_native_replay import BINARY, init_home, replica
from test_native_simulation import simulate

from xian.state_root import compute_exported_state_root

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
FEATURE = "__runtime_features.zk"
ABSENT = object()


def genesis(value, *, pool=False):
    initial = pool_genesis()[0] if pool else local_genesis()
    state = initial["abci_genesis"]
    rows = state["genesis"]
    entry = next(row for row in rows if row["key"] == FEATURE)
    if value is ABSENT:
        rows.remove(entry)
    else:
        entry["value"] = value
    initial["app_hash"] = state["hash"] = compute_exported_state_root(state).hex()
    return initial


@pytest.mark.parametrize(
    ("value", "pool"), [(True, False), (True, True), (0, False), (None, False)]
)
def test_native_rejects_historical_and_malformed_zk_genesis(tmp_path, value, pool):
    async def run():
        initial = genesis(value, pool=pool)
        constants = node_constants(tmp_path, initial)
        with pytest.raises(ValueError, match="legacy zk-enabled genesis"):
            await AbciNode(constants).start()

        # Native setup copies the file. InitChain owns validation and publication.
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            home = Path(directory) / "native"
            init_home(constants.GENESIS, home)
            async with replica(home) as (call, _):
                reply = await call(init_chain=init_request(initial))
                assert "zk" in reply.error
            assert not native_rows(home)

    asyncio.run(run())


def submission(args, nonce, chi):
    return signed_tx(FOUNDER, "submission", "submit_contract", args, nonce=nonce, chi=chi)


@pytest.mark.parametrize(("value", "expected"), [(False, b"False"), (ABSENT, b"")])
def test_native_zk_retirement_at_simulation_and_deployment(tmp_path, value, expected):
    async def run():
        async with history(tmp_path, genesis(value)) as chain:
            flag = await chain.query(f"/get/{FEATURE}")
            assert flag.value == expected
            for route in ["/shielded_output_tags", "/shielded_wallet_history"]:
                assert (await chain.query(route)).code == 1

            args = {"name": "con_legacy_zk", "code": DEPLOYED_ZK}
            call = dict(
                sender=FOUNDER.public_key,
                contract="submission",
                function="submit_contract",
                kwargs=args,
            )
            quote = await simulate(chain, call)
            assert quote["status"] == 1
            assert "implicit zk host module has been retired" in quote["result"]
            block = await chain.block([submission(args, 0, quote["chi_used"])], codes=[1])
            receipt = json.loads(block.tx_results[0].data)
            assert receipt["result"] == repr(quote["result"])
            assert receipt["chi_used"] == quote["chi_used"]
            assert not (await chain.query("/contract_source/con_legacy_zk")).value

            # A failed deployment consumes the nonce and leaves the name available.
            assert (await chain.query(f"/get_next_nonce/{FOUNDER.public_key}")).value == b"1"
            await chain.block([submission(dict(args, code=COUNTER), 1, 150_000)])
            assert b"def bump(" in (await chain.query("/contract_source/con_legacy_zk")).value

    asyncio.run(run())

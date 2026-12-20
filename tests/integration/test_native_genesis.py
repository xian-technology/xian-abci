"""Fresh stores receive the same private Malachite requests without a Python seed."""

import asyncio
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from abci_node import (
    CHAIN_ID,
    FOUNDER,
    AbciNode,
    local_genesis,
    node_constants,
    signed_tx,
    validator_key,
)
from contracting.storage.lmdb_environment import standalone_environment
from test_native_accounts import History
from test_native_replay import BINARY, init_home, replica

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import RequestInfo, RequestProcessProposal, ResponseProcessProposal
from xian.constants import Constants
from xian.genesis_builder import build_local_network_genesis
from xian.state_root import exported_state_items, merkle_root_from_items

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


@asynccontextmanager
async def fresh(root, genesis):
    node = await AbciNode(node_constants(root, genesis)).start()
    try:
        # Keep the socket path short enough on Darwin.
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            home = Path(directory) / "native"
            init_home(node.constants.GENESIS, home)
            yield node, home
    finally:
        await node.stop()


def native_rows(home):
    lmdb = Constants(home).STORAGE_HOME / "lmdb"
    with standalone_environment(lmdb, readonly=True, lock=False) as env:
        return dict(env.iter_items(b""))


def compare_rows(node, home):
    env, _ = node.app.client.raw_driver.committed_storage()
    expected = dict(env.iter_items(b""))
    assert Constants.LATEST_BLOCK_KEY.encode() in expected
    assert native_rows(home) == expected


def set_rewards(genesis, rewards):
    block = genesis["abci_genesis"]
    block["rewards"] = [{"key": k, "value": v} for k, v in rewards.items()]
    final = dict(exported_state_items(block)) | rewards
    genesis["app_hash"] = block["hash"] = merkle_root_from_items(final.items()).hex()


def multi_validator_genesis():
    members = [validator_key(bytes([i]) * 32) for i in (9, 7, 8)]
    validators = [
        {"account_public_key": key, "validator_public_key_hex": key, "power": power}
        for power, key in enumerate(members, 1)
    ]
    validators[1]["reward_key"] = FOUNDER.public_key
    genesis = build_local_network_genesis(
        chain_id=CHAIN_ID,
        founder_private_key=FOUNDER.private_key,
        validators=validators,
        validator_constructor_overrides={"power_mode": "requested"},
        genesis_time="2026-11-15T00:00:00.123456789Z",
    )
    block = genesis["abci_genesis"]
    block["nonces"] = [{"key": FOUNDER.public_key + ":", "value": 4}]
    block["genesis"].extend(
        [{"key": "con_test.drop", "value": 9}, {"key": "con_test.meta", "value": "old"}]
    )
    set_rewards(genesis, {"con_test.drop": None, "con_test.meta": {"z": [True, "Δ"], "a": 1}})
    return genesis


async def check_info(node, call):
    info = await node.app.malachite_info(RequestInfo())
    assert await call(info=RequestInfo()) == wire.Response(info=info)


async def reject(node, home, req, reason):
    with pytest.raises(ValueError, match=reason):
        await node.app.init_chain(req)
    async with replica(home) as (call, _):
        await check_info(node, call)
        assert (await call(init_chain=req)).error


def test_fresh_init_retries_and_first_commit(tmp_path):
    async def run():
        async with fresh(tmp_path, multi_validator_genesis()) as (node, home):
            wrong = node.init_request()
            wrong.validators[0].power += 1
            await reject(node, home, wrong, "consensus validators")
            assert not native_rows(home)

            wrong = node.init_request()
            wrong.consensus_params.evidence.max_bytes += 1
            await reject(node, home, wrong, "evidence parameters")
            assert not native_rows(home)

            req = node.init_request()
            req.validators.reverse()
            async with replica(home) as (call, process):
                await check_info(node, call)
                early = RequestProcessProposal(**node._block_fields(1, []))
                rejected = await node.app.process_proposal(early)
                assert rejected.status == ResponseProcessProposal.REJECT
                assert await call(process_proposal=early) == wire.Response(
                    process_proposal=rejected
                )
                expected = await node.app.init_chain(req)
                assert len(expected.validators) == 3
                assert await call(init_chain=req) == wire.Response(init_chain=expected)
                await check_info(node, call)
                assert await call(init_chain=req) == wire.Response(init_chain=expected)
                process.kill()
                await process.wait()
            compare_rows(node, home)
            assert node.app.nonce_storage.get_nonce(FOUNDER.public_key) == 4
            driver = node.app.client.raw_driver
            assert (
                driver.value_from_disk(f"validators.reward_keys:{validator_key()}")
                == FOUNDER.public_key
            )

            async with replica(home) as (call, _):
                await check_info(node, call)
                retry = node.init_request()
                assert await node.app.init_chain(retry) == expected
                assert await call(init_chain=retry) == wire.Response(init_chain=expected)
            compare_rows(node, home)

            tx = signed_tx(
                FOUNDER, "currency", "transfer", {"amount": 1, "to": validator_key()}, nonce=5
            )
            result = await History(node, home).block([tx], codes=[0])
            payments = json.loads(result.tx_results[0].data)["rewards"]["validator_reward"]
            assert FOUNDER.public_key in payments
            assert validator_key() not in payments
            await reject(node, home, req, "before the first block")
            compare_rows(node, home)

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["chi rate", "consensus validators", "genesis state root"])
def test_failed_genesis_leaves_no_rows(tmp_path, reason):
    genesis = local_genesis()
    if reason == "chi rate":
        # A valid root must not mask invalid effective settings after rewards.
        set_rewards(genesis, {"chi_cost.S:value": 0})
    elif reason == "consensus validators":
        # Request and declaration agree, but staged application power differs.
        genesis["validators"][0]["power"] = "11"
    else:
        genesis["app_hash"] = genesis["abci_genesis"]["hash"] = "ee" * 32

    async def run():
        async with fresh(tmp_path, genesis) as (node, home):
            request = node.init_request()
            await reject(node, home, request, reason)
            if reason == "consensus validators":
                # Matching staged power cannot override a conflicting file.
                request.validators[0].power = 10
                await reject(node, home, request, "disagree with genesis")
            assert not native_rows(home)
            async with replica(home) as (call, _):
                await check_info(node, call)

    asyncio.run(run())

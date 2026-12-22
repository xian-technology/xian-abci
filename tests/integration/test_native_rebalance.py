"""Epoch rebalances under every rebalance interval governance can set."""

import asyncio

import pytest
from abci_node import CHAIN_ID, FOUNDER, GENESIS_TIME, VALIDATOR_SEED, signed_tx
from native_query_helpers import history
from test_native_replay import BINARY
from xian_accounts import Ed25519Account

from xian.genesis_builder import build_local_network_genesis

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
VALIDATOR = Ed25519Account(VALIDATOR_SEED.hex())


def free_genesis():
    key = VALIDATOR.public_key
    return build_local_network_genesis(
        chain_id=CHAIN_ID,
        founder_private_key=FOUNDER.private_key,
        validators=[{"account_public_key": key, "validator_public_key_hex": key}],
        genesis_time=GENESIS_TIME,
        fee_policy={"tx_fee_mode": "free_metered"},
    )


@pytest.mark.parametrize("interval", [2, 2**63 - 1, 2**63, 2**511])
def test_voted_rebalance_interval_never_stops_the_chain(tmp_path, interval):
    """The vote accepts any positive interval. One longer than the chain can
    get old leaves it in epoch 0; it must not fail every later block."""
    wire = interval if interval < 2**53 else {"__big_int__": str(interval)}
    vote = {
        "type_of_vote": "update_policy",
        "arg": {"rebalance_interval": wire, "selection_mode": "auto_top_n"},
    }

    async def run():
        async with history(tmp_path, free_genesis()) as chain:
            tx = signed_tx(VALIDATOR, "validators", "propose_vote", vote, nonce=0, chi=200_000)
            await chain.block([tx])
            stored = await chain.query("/get/validators.config:rebalance_interval")
            assert int(stored.value) == interval
            for _ in range(3):
                await chain.block([])
            epoch = await chain.query("/get/validators.last_rebalance_epoch")
            assert int(epoch.value) == chain.height // interval

    asyncio.run(run())

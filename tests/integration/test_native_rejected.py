"""Direct FinalizeBlock must return one ordered receipt per decided input.

Proposal rejection still rejects the entire candidate. These tests deliberately
send the same inputs to the separate, already-decided block interface.
"""

import asyncio
import json

import pytest
from abci_methods.test_account_registry import record
from abci_node import CHAIN_ID, FOUNDER, GENESIS_TIME, signed_tx, validator_key
from test_native_accounts import FOUNDER_ID, VALIDATOR_ID, genesis, history, spend, transition
from test_native_replay import BINARY

from abci.malachite.v1.types_pb2 import ResponseProcessProposal
from xian.genesis_builder import build_local_network_genesis

RECIPIENT = validator_key(bytes([8]) * 32)  # Keep transfers separate from validator rewards.
pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


def metered_genesis(mode):
    return build_local_network_genesis(
        chain_id=CHAIN_ID,
        founder_private_key=FOUNDER.private_key,
        validators=[{"account_public_key": VALIDATOR_ID, "validator_public_key_hex": VALIDATOR_ID}],
        genesis_time=GENESIS_TIME,
        fee_policy={"max_tx_chi": 10_000, "max_block_chi": 12_000, "tx_fee_mode": mode},
    )


def transfer(nonce, chi=6000):
    return signed_tx(
        FOUNDER, "currency", "transfer", {"amount": 1, "to": RECIPIENT}, nonce=nonce, chi=chi
    )


async def decided(chain, txs, codes):
    return await chain.block(txs, codes=codes, proposal_status=ResponseProcessProposal.REJECT)


def refused(result, reason):
    assert not result.events
    payload = json.loads(result.data)
    assert payload.keys() == {"error"}
    assert reason in payload["error"]


async def all_invalid(chain):
    driver = chain.node.app.client.raw_driver
    key = "currency.balances:" + FOUNDER_ID
    before = driver.value_from_disk(key)
    bad_signature = transfer(0).replace(b'"amount":1'.hex().encode(), b'"amount":2'.hex().encode())
    raw = [
        b"",
        b"bad",
        b"7b7d",
        bad_signature,
        spend(FOUNDER_ID, record(), 0),
        transfer(0, 249),
        transfer(0, 10_001),
        transfer(1024),
    ]
    result = await decided(chain, raw, [1] * len(raw))
    reasons = [
        "EOF",
        "Odd number",
        "Invalid payload",
        "Bad signature",
        "inactive account registry or incorrect chain",
        "minimum of 250",
        "per-transaction limit",
        "at most 1023",
    ]
    for entry, reason in zip(result.tx_results, reasons, strict=True):
        refused(entry, reason)
    assert chain.node.app.nonce_storage.get_nonce(FOUNDER_ID) is None
    assert driver.value_from_disk(key) == before


@pytest.mark.parametrize("mode", ["paid_metered", "free_metered"])
def test_decided_rejections_do_not_spend_chi_or_advance_nonce(tmp_path, mode):
    async def run():
        async with history(tmp_path, metered_genesis(mode)) as chain:
            await all_invalid(chain)
            # Duplicate nonce and over-cap refusal leave room for the exact fit.
            txs = [transfer(0), transfer(0), transfer(1, 6001), transfer(1)]
            interrupted = await chain.interrupted(txs)
            app = chain.node.app
            driver = app.client.raw_driver
            key = "currency.balances:" + FOUNDER_ID
            before = driver.value_from_disk(key)
            result = await decided(chain, txs, [0, 1, 1, 0])
            assert result == interrupted
            first = result.tx_results
            refused(result.tx_results[1], "greater than 0")
            refused(result.tx_results[2], "per-block limit of 12000")
            assert app.nonce_storage.get_nonce(FOUNDER_ID) == 1
            assert driver.value_from_disk("currency.balances:" + RECIPIENT) == 2

            # An admitted contract failure consumes nonce 2 and its block budget.
            failed = signed_tx(FOUNDER, "con_missing", "run", {}, nonce=2, chi=6000)
            result = await decided(
                chain, [transfer(1), failed, transfer(2), transfer(3)], [1, 1, 1, 0]
            )
            refused(result.tx_results[0], "greater than 1")
            assert json.loads(result.tx_results[1].data)["chi_used"] > 0
            refused(result.tx_results[2], "greater than 2")
            assert app.nonce_storage.get_nonce(FOUNDER_ID) == 3
            assert driver.value_from_disk("currency.balances:" + RECIPIENT) == 3
            spent = before - driver.value_from_disk(key)
            if mode == "free_metered":
                assert spent == 3
            else:
                rate = driver.value_from_disk("chi_cost.S:value")
                charged = [first[0], first[3], result.tx_results[1], result.tx_results[3]]
                assert (spent - 3) * rate == sum(json.loads(r.data)["chi_used"] for r in charged)

    asyncio.run(run())


def test_decided_hybrid_refusals_respect_transition_barrier_and_commit(tmp_path):
    async def run():
        old, new, validator = record(), record(1), record()
        initial = genesis({FOUNDER_ID: old[0].to_dict(), VALIDATOR_ID: validator[0].to_dict()})
        async with history(tmp_path, initial) as chain:
            # An invalid signer must not impose the barrier. A valid rotation
            # blocks both the current and replacement keys until commit.
            stale = spend(FOUNDER_ID, old, 2)
            fresh = spend(FOUNDER_ID, new, 2)
            txs = [
                # This unfunded recovery fails in execution, but its barrier
                # still blocks that sender and leaves the founder unaffected.
                transition(VALIDATOR_ID, 0, "recover", record(1), validator),
                spend(VALIDATOR_ID, validator, 1, to=FOUNDER_ID),
                transfer(0),
                spend(FOUNDER_ID, new, 0),
                spend(FOUNDER_ID, old, 0),
                transition(FOUNDER_ID, 1, "rotate", new, old, signer="active"),
                transition(FOUNDER_ID, 1, "rotate", new, old),
                stale,
                fresh,
            ]
            result = await decided(chain, txs, [1, 1, 1, 1, 0, 1, 0, 1, 1])
            assert "not have enough chi" in json.loads(result.tx_results[0].data)["result"]
            chain.check(VALIDATOR_ID, 0, validator)
            refused(result.tx_results[1], "requires the next committed block")
            refused(result.tx_results[2], "hybrid authorization required")
            refused(result.tx_results[3], "invalid hybrid transaction signature")
            refused(result.tx_results[5], "invalid current recovery authority")
            for entry in result.tx_results[7:]:
                refused(entry, "requires the next committed block")
            chain.check(FOUNDER_ID, 1, new)
            result = await decided(chain, [stale, fresh], [1, 0])
            refused(result.tx_results[0], "invalid hybrid transaction signature")
            chain.check(FOUNDER_ID, 2, new)

    asyncio.run(run())

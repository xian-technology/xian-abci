"""Pack the same signed queue against independent Python and Rust stores."""

import asyncio

import pytest
from abci_methods.test_account_registry import record
from abci_node import FOUNDER
from nacl.signing import SigningKey
from test_native_accounts import (
    FOUNDER_ID,
    VALIDATOR_ID,
    genesis,
    history,
    legacy,
    spend,
    transition,
)
from test_native_rejected import metered_genesis, transfer
from test_native_replay import BINARY, replica

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import RequestPrepareProposal, ResponseProcessProposal

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


async def pack(chain, call, queue, expected, limit=None):
    if limit is None:
        limit = sum(map(len, queue))
    request = RequestPrepareProposal(height=chain.height, txs=queue, max_tx_bytes=limit)
    reference = await chain.node.app.prepare_proposal(request)
    assert list(reference.txs) == expected
    reply = await call(prepare_proposal=request)
    assert reply == wire.Response(prepare_proposal=reference)
    selected = list(reply.prepare_proposal.txs)
    await chain.proposal(call, selected, ResponseProcessProposal.ACCEPT)
    return selected


@pytest.mark.parametrize("mode", ["paid_metered", "free_metered"])
def test_metered_proposal_preserves_priority_and_skips_without_debit(tmp_path, mode):
    async def run():
        async with history(tmp_path, metered_genesis(mode)) as chain:
            first, second = transfer(0), transfer(1)
            exact = len(first) + len(second)
            # Every refused candidate must leave room for the exact fit of
            # 12,000 chi and the two original serialized transactions.
            queue = [
                b"bad",
                transfer(0, 249),
                transfer(0, 10_001),
                transfer(1024),
                first,
                first,
                transfer(1, 6001),
                second,
            ]
            async with replica(chain.home) as (call, _):
                for cap in (-1, 0, len(first) - 1):
                    await pack(chain, call, [first], [], cap)
                await pack(chain, call, [first, second], [first], exact - 1)
                await pack(chain, call, [transfer(0, 10_000), second], [second], len(second))
                await pack(chain, call, [second, first], [second])
                selected = await pack(chain, call, queue, [first, second], exact)
            await chain.block(selected)
            async with replica(chain.home) as (call, _):
                following = transfer(1025)
                await pack(chain, call, [first, second, transfer(1026), following], [following])

    asyncio.run(run())


def test_enrollment_switches_wire_format_only_after_commit(tmp_path):
    async def run():
        old = SigningKey(bytes.fromhex(FOUNDER.private_key))
        enrolled = record()
        enroll = transition(FOUNDER_ID, 0, "enroll", enrolled, old)
        low, high = (spend(FOUNDER_ID, enrolled, n, compact=False) for n in (1, 2))
        queue = [enroll, legacy(1), spend(FOUNDER_ID, enrolled, 1), high, low]
        async with history(tmp_path, genesis()) as chain:
            async with replica(chain.home) as (call, _):
                chosen = await pack(chain, call, queue, [enroll])
            await chain.block(chosen)
            # Version 1 accepts JSON spends in arrival order, never compact spends.
            async with replica(chain.home) as (call, _):
                await pack(chain, call, queue, [high])

    asyncio.run(run())


def test_compact_proposal_orders_adjacent_spends_and_respects_authority(tmp_path):
    async def run():
        old, new, validator = record(), record(1), record()
        initial = genesis({FOUNDER_ID: old[0].to_dict(), VALIDATOR_ID: validator[0].to_dict()})
        async with history(tmp_path, initial) as chain:
            low, high = (spend(FOUNDER_ID, old, nonce) for nonce in (0, 2))
            duplicate = spend(FOUNDER_ID, old, 2, amount=2)
            gap = spend(VALIDATOR_ID, validator, 1024, to=FOUNDER_ID)
            unfunded = spend(VALIDATOR_ID, validator, 0, to=FOUNDER_ID)
            bridge = spend(FOUNDER_ID, old, 1023)
            far = spend(FOUNDER_ID, old, 2047)
            behind = transition(FOUNDER_ID, 1, "rotate", new, old)
            rotate = transition(FOUNDER_ID, 3, "rotate", new, old)
            stale = spend(FOUNDER_ID, old, 4)
            fresh = spend(FOUNDER_ID, new, 4)
            async with replica(chain.home) as (call, _):
                # A different sender closes a run even when its nonce fails.
                # A decode failure never reaches nonce ordering.
                await pack(chain, call, [high, gap, low], [high])
                await pack(chain, call, [high, b"bad", low], [low, high])
                await pack(chain, call, [high, unfunded, low], [high, unfunded])
                # The first jump fails. Only an included spend can bridge the gap.
                await pack(chain, call, [far, bridge, low], [low, bridge])
                await pack(chain, call, [bridge, low, far], [low, bridge, far])
                # A refused rotation closes the run but leaves the old key active.
                await pack(chain, call, [high, behind, low, stale], [high, stale])
                # A transition that cannot fit must not block a later spend.
                await pack(chain, call, [rotate, high], [high], len(high))
                queue = [unfunded, high, duplicate, low, rotate, stale, fresh]
                chosen = await pack(chain, call, queue, [unfunded, low, high, rotate])
            # Proposal selection ignores balances. The unfunded call only fails in execution.
            await chain.block(chosen, codes=[1, 0, 0, 0])
            chain.check(FOUNDER_ID, 3, new)
            async with replica(chain.home) as (call, _):
                selected = await pack(chain, call, queue, [fresh])
            await chain.block(selected)
            chain.check(FOUNDER_ID, 4, new)

    asyncio.run(run())

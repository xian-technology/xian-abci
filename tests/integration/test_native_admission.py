"""Single admissions and checkpoint-bound rechecks on independent application stores."""

import asyncio
from binascii import hexlify
from unittest.mock import patch

import pytest
from abci_methods.test_account_registry import record
from abci_node import CHAIN_ID, FOUNDER, signed_tx
from nacl.signing import SigningKey
from test_native_accounts import (
    FOUNDER_ID,
    VALIDATOR_ID,
    genesis,
    history,
    legacy,
    opening,
    spend,
    transition,
)
from test_native_rejected import metered_genesis, transfer
from test_native_replay import BINARY, replica
from xian_accounts import Ed25519Account, hybrid

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import CheckTxType, RequestCheckTx
from abci.malachite_server import _CONSENSUS_METHODS, MalachiteApplicationServer
from abci.utils import read_message, write_message
from xian.account_registry import COMPACT_PREFIX
from xian.malachite_application import committed_checkpoint
from xian.node_defaults import DEFAULT_MAX_TX_BYTES

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


async def exchange(chain, call, **fields):
    """Compare the original frame, including the length prefix and exact rejection log."""
    server = MalachiteApplicationServer(chain.node.app, None)
    expected = await server._dispatch(wire.Request(**fields), _CONSENSUS_METHODS, "consensus")
    frame = bytearray()

    async def capture(reader, message_class):
        class RecordingReader:
            async def readexactly(self, count):
                raw = await reader.readexactly(count)
                frame.extend(raw)
                return raw

        return await read_message(RecordingReader(), message_class)

    with patch("test_native_replay.read_message", capture):
        actual = await call(**fields)
    assert actual == expected
    assert frame == write_message(expected)
    return actual


async def checks(chain, cases):
    # Reopen at each committed parent. No single CheckTx reserves a nonce
    # or creates a barrier for the next standalone transaction.
    async with replica(chain.home) as (call, _):
        for kind in (CheckTxType.NEW, CheckTxType.RECHECK):
            for tx, code in cases:
                req = RequestCheckTx(tx=tx, type=kind)
                result = await exchange(chain, call, check_tx=req)
                assert result.check_tx.code == code
                assert bool(result.check_tx.log) == bool(code)
        batch = wire.RecheckBatch(
            checkpoint=committed_checkpoint(chain.node.app.client.raw_driver),
            transactions=[tx for tx, _ in cases],
        )
        result = await exchange(chain, call, recheck_batch=batch)
        assert result.recheck_batch.codes == [code for _, code in cases]


def payment(account, to, amount):
    return signed_tx(
        account, "currency", "transfer", {"amount": amount, "to": to}, nonce=0, chi=6000
    )


@pytest.mark.parametrize("mode", ["paid_metered", "free_metered"])
def test_check_tx_checks_fees_but_leaves_transfer_spending_to_execution(tmp_path, mode):
    async def run():
        async with history(tmp_path, metered_genesis(mode)) as chain:
            empty = Ed25519Account("88" * 32)
            unfunded = payment(empty, FOUNDER_ID, 1)
            funding = payment(FOUNDER, empty.public_key, 100_000)
            overdrawn = payment(FOUNDER, empty.public_key, 10**15)
            cases = [
                (funding, 0),
                (funding, 0),
                (overdrawn, 0),
                (unfunded, int(mode == "paid_metered")),
                (transfer(0, 249), 1),
                (transfer(0, 250), 0),
                (transfer(0, 10_000), 0),
                (transfer(0, 10_001), 1),
                (transfer(1023), 0),
                (transfer(1024), 1),
                (b"", 1),
                (b"bad", 1),
                (funding.replace(hexlify(CHAIN_ID.encode()), hexlify(b"other-chain")), 1),
                (funding.replace(hexlify(b"100000"), hexlify(b"200000")), 1),
                (COMPACT_PREFIX, 1),
                (spend(FOUNDER_ID, record(), 0), 1),
            ]
            await checks(chain, cases)
            await chain.block([funding])
            await checks(
                chain, [(funding, 1), (transfer(0, 249), 1), (transfer(1024), 0), (unfunded, 0)]
            )

    asyncio.run(run())


async def batch_boundaries(chain, old):
    parent = committed_checkpoint(chain.node.app.client.raw_driver)
    wrong_height = wire.Checkpoint(height=old.height, app_hash=parent.app_hash)
    wrong_hash = wire.Checkpoint(height=parent.height, app_hash=old.app_hash)
    tx = transfer(1)
    # A rejected request must leave the session usable. An oversized
    # stale batch also pins the precedence of the two error messages.
    async with replica(chain.home) as (call, _):
        for checkpoint, count in [
            (None, 0),
            (wrong_height, 1),
            (wrong_hash, 1),
            (parent, 17),
            (old, 17),
        ]:
            req = wire.RecheckBatch(checkpoint=checkpoint, transactions=[tx] * count)
            result = await exchange(chain, call, recheck_batch=req)
            assert result.error
        for count in (0, 8):
            req = wire.RecheckBatch(checkpoint=parent, transactions=[tx, transfer(0)] * count)
            result = await exchange(chain, call, recheck_batch=req)
            assert result.recheck_batch.codes == [0, 1] * count


def test_recheck_limits_parent_and_raw_size(tmp_path):
    async def run():
        async with history(tmp_path, metered_genesis("paid_metered")) as chain:
            old = committed_checkpoint(chain.node.app.client.raw_driver)
            await chain.block([transfer(0)])
            await batch_boundaries(chain, old)
            at_limit = b"0" * DEFAULT_MAX_TX_BYTES
            await checks(chain, [(at_limit, 1), (at_limit + b"0", 1)])

    asyncio.run(run())


def test_legacy_recheck_after_enrollment(tmp_path):
    async def run():
        keys = record()
        signer = SigningKey(bytes.fromhex(FOUNDER.private_key))
        enrollment = transition(FOUNDER_ID, 0, "enroll", keys, signer)
        classical = legacy(1)
        hybrid = spend(FOUNDER_ID, keys, 1, compact=False)
        compact = spend(FOUNDER_ID, keys, 1)
        async with history(tmp_path, genesis()) as chain:
            await checks(chain, [(enrollment, 0), (classical, 0), (hybrid, 1), (compact, 1)])
            await chain.block([enrollment])
            await checks(chain, [(enrollment, 1), (classical, 1), (hybrid, 0), (compact, 1)])

    asyncio.run(run())


def test_strict_check_and_recheck_after_rotation_and_opening(tmp_path):
    async def run():
        current, replacement, validator = record(), record(1), record()
        initial = genesis({FOUNDER_ID: current[0].to_dict(), VALIDATOR_ID: validator[0].to_dict()})
        rotation = transition(FOUNDER_ID, 0, "rotate", replacement, current)
        old = spend(FOUNDER_ID, current, 1)
        new = spend(FOUNDER_ID, replacement, 1)
        alice = record()
        sender = hybrid.account_address(alice[0])
        first, second = opening(alice, 0), opening(alice, 1)
        ordinary = spend(sender, alice, 1)
        async with history(tmp_path, initial) as chain:
            await checks(
                chain,
                [
                    (legacy(0), 1),
                    (b"bad", 1),
                    (rotation, 0),
                    (old, 0),
                    (new, 1),
                    (transition(sender, 0, "create", alice), 1),
                    (first, 1),
                    (ordinary, 1),
                    (spend(VALIDATOR_ID, validator, 0, to=FOUNDER_ID), 1),
                    (spend(FOUNDER_ID, current, 0, compact=False), 1),
                    (transition(FOUNDER_ID, 0, "rotate", replacement, current, signer="active"), 1),
                ],
            )
            await chain.block([rotation])
            await checks(chain, [(rotation, 1), (old, 1), (new, 0)])
            await chain.block([spend(FOUNDER_ID, replacement, 1, to=sender, amount=1000)])
            await checks(chain, [(first, 0), (second, 0), (ordinary, 1)])
            await chain.block([first])
            await checks(chain, [(first, 1), (second, 0), (ordinary, 0)])
            await chain.block([transition(sender, 2, "rotate", record(1), alice)])
            await checks(chain, [(opening(alice, 3), 1), (spend(sender, alice, 3), 1)])

    asyncio.run(run())

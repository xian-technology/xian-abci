"""Replay signed account histories against independent Python and native stores."""

import asyncio
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from abci_methods.test_account_registry import proof, record
from abci_methods.test_account_registry import wire as account_wire
from abci_node import (
    CHAIN_ID,
    FOUNDER,
    GENESIS_TIME,
    AbciNode,
    node_constants,
    signed_tx,
    validator_key,
)
from nacl.signing import SigningKey
from pqcrypto.sign import ml_dsa_65
from test_native_replay import BINARY, init_home, replica
from xian_accounts import hybrid

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import (
    RequestFinalizeBlock,
    RequestInfo,
    RequestProcessProposal,
    ResponseProcessProposal,
)
from xian.account_registry import RECORD_PREFIX
from xian.constants import Constants
from xian.genesis_builder import build_local_network_genesis
from xian.malachite_application import committed_checkpoint
from xian.utils.encoding import canonical_json_text

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
FOUNDER_ID = FOUNDER.public_key
VALIDATOR_ID = validator_key()


def genesis(records=None):
    validator = {"account_public_key": VALIDATOR_ID, "validator_public_key_hex": VALIDATOR_ID}
    if records:
        validator.update(
            validator_key_type="ml_dsa_65",
            validator_public_key_hex=ml_dsa_65.generate_keypair()[0].hex(),
        )
        policy = {"version": 2, "transition_chi": 4096}
    else:
        policy = {"version": 1, "enrollment_open": True, "transition_chi": 4096}
    return build_local_network_genesis(
        chain_id=CHAIN_ID,
        founder_private_key=FOUNDER.private_key,
        validators=[validator],
        genesis_time=GENESIS_TIME,
        account_policy=policy,
        account_records=records,
    )


def payload(sender, nonce, contract, function, kwargs):
    return dict(
        sender=sender,
        nonce=nonce,
        chain_id=CHAIN_ID,
        chi_supplied=4096,
        contract=contract,
        function=function,
        kwargs=kwargs,
    )


def envelope(call, **auth):
    return account_wire(
        {"payload": call, "metadata": {"tx_format": hybrid.TX_FORMAT, "auth": auth}}
    )


def spend(sender, keys, nonce, *, to=VALIDATOR_ID, amount=1, compact=True):
    call = payload(sender, nonce, "currency", "transfer", {"amount": amount, "to": to})
    message = canonical_json_text(call).encode()
    current, active, _ = keys
    signature = proof(current.active, current.epoch, message, active)
    if compact:
        return hybrid.compact_transaction(message, bytes.fromhex(signature))
    return envelope(call, scheme=hybrid.SCHEME, signature=signature)


def opening(keys, nonce, *, to=VALIDATOR_ID, amount=1, **changes):
    """A transfer that carries the public keys of its sender."""
    current, active, _ = keys
    call = payload(
        hybrid.account_address(current), nonce, "currency", "transfer", {"amount": amount, "to": to}
    )
    message = canonical_json_text(call | changes).encode()
    frame = bytes.fromhex(proof(current.active, 0, message, active, "opening"))
    return hybrid.OPENING_TAG + frame + current.opening_keys() + message


def transition(sender, nonce, operation, keys, current=None, *, signer="recovery"):
    candidate, active, recovery = keys
    call = payload(sender, nonce, "_accounts", operation, {"record": candidate.to_dict()})
    message = canonical_json_text(call).encode()
    first = proof(candidate.active, candidate.epoch, message, active, "new_active")
    second = proof(candidate.recovery, candidate.epoch, message, recovery, "new_recovery")
    if operation == "create":  # The registration of earlier releases, refused everywhere.
        scheme = "xian_account_create_v1"
        return envelope(call, scheme=scheme, signature=first, recovery_proof=second)
    if operation == "enroll":
        scheme = hybrid.ENROLL_SCHEME
        signature = current.sign(hybrid.enrollment_transcript(message)).signature.hex()
    else:
        scheme = hybrid.SCHEME
        previous, old_active, old_recovery = current
        secret = old_recovery if signer == "recovery" else old_active
        signature = proof(getattr(previous, signer), previous.epoch, message, secret, "authority")
    return envelope(
        call, scheme=scheme, signature=signature, active_proof=first, recovery_proof=second
    )


class History:
    def __init__(self, node, home):
        self.node = node
        self.home = home
        self.height = 1

    async def proposal(self, call, txs, status):
        request = RequestProcessProposal(**self.node._block_fields(self.height, txs))
        expected = await self.node.app.process_proposal(request)
        assert expected.status == status
        assert await call(process_proposal=request) == wire.Response(process_proposal=expected)

    async def block(
        self, txs, *, rejected=(), codes=None, proposal_status=ResponseProcessProposal.ACCEPT
    ):
        # Reopen at every height. All proposal checks share the committed parent.
        async with replica(self.home) as (call, _):
            app = self.node.app
            info = await app.malachite_info(RequestInfo())
            assert await call(info=RequestInfo()) == wire.Response(info=info)
            for batch in rejected:
                await self.proposal(call, batch, ResponseProcessProposal.REJECT)
            await self.proposal(call, txs, proposal_status)
            request = wire.FinalizeBlock(
                parent=committed_checkpoint(app.client.raw_driver),
                block=RequestFinalizeBlock(**self.node._block_fields(self.height, txs)),
            )
            expected = await self.node.finalize_block(self.height, txs)
            assert [r.code for r in expected.tx_results] == (codes or [0] * len(txs))
            assert await call(finalize_block=request) == wire.Response(finalize_block=expected)
            assert await call(info=RequestInfo()) == wire.Response(info=info)
            checkpoint = await self.node.commit()
            assert await call(commit_block=self.node._commit) == wire.Response(
                commit_block=checkpoint
            )
        self.height += 1
        return expected

    async def interrupted(self, txs):
        # A dropped finalize must still authorize a retry from the old record.
        async with replica(self.home) as (call, process):
            request = wire.FinalizeBlock(
                parent=committed_checkpoint(self.node.app.client.raw_driver),
                block=RequestFinalizeBlock(**self.node._block_fields(self.height, txs)),
            )
            result = await call(finalize_block=request)
            assert result.HasField("finalize_block")
            process.kill()
            await process.wait()
            return result.finalize_block

    def check(self, sender, nonce, keys):
        assert self.node.app.nonce_storage.get_nonce(sender) == nonce
        assert self.node.app.client.raw_driver.get(RECORD_PREFIX + sender) == keys[0].to_dict()


@asynccontextmanager
async def history(root, initial):
    node = await AbciNode(node_constants(root, initial)).start()
    try:
        # Keep the Unix socket path below the platform limit.
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            home = Path(directory) / "native"
            init_home(node.constants.GENESIS, home)
            req = node.init_request()
            expected = await node.app.init_chain(req)
            async with replica(home) as (call, _):
                assert await call(init_chain=req) == wire.Response(init_chain=expected)
            yield History(node, home)
            reader = await AbciNode(Constants(home)).start()
            try:
                assert await reader.app.malachite_info(
                    RequestInfo()
                ) == await node.app.malachite_info(RequestInfo())
                python = node.app.client.raw_driver.committed_storage()[0]
                native = reader.app.client.raw_driver.committed_storage()[0]
                keys = node.app.client.raw_driver.keys_from_disk()
                assert keys == reader.app.client.raw_driver.keys_from_disk()
                for key in keys:
                    assert native.get(key.encode()) == python.get(key.encode()), key
            finally:
                await reader.stop()
    finally:
        await node.stop()


def legacy(nonce):
    return signed_tx(
        FOUNDER, "currency", "transfer", {"amount": 1, "to": VALIDATOR_ID}, nonce=nonce
    )


def test_native_strict_transitions(tmp_path):
    async def run():
        founder, validator = record(), record()
        initial = genesis({FOUNDER_ID: founder[0].to_dict(), VALIDATOR_ID: validator[0].to_dict()})
        alice, rotated, recovered = record(), record(1), record(2)
        sender = hybrid.account_address(alice[0])
        async with history(tmp_path, initial) as chain:
            pending = transition(VALIDATOR_ID, 0, "recover", record(1), validator)
            await chain.block(
                [pending],
                codes=[1],
                rejected=[[pending, spend(VALIDATOR_ID, validator, 1, to=FOUNDER_ID)]],
            )
            chain.check(VALIDATOR_ID, 0, validator)
            first, second = opening(alice, 0), opening(alice, 1)
            fund = spend(FOUNDER_ID, founder, 0, to=sender, amount=1000)
            legacy_key = SigningKey.generate()
            other = bytes(legacy_key.verify_key).hex()
            # A proposer may include an opening that cannot pay. It uses up the
            # nonce, and the chain does not keep the keys.
            await chain.block(
                [first, fund],
                codes=[1, 0],
                rejected=[
                    [legacy(0)],
                    [spend(FOUNDER_ID, founder, 0, compact=False)],
                    [first, spend(sender, alice, 1)],
                    [transition(sender, 0, "create", alice)],
                    [transition(other, 0, "enroll", alice, legacy_key)],
                ],
            )
            assert chain.node.app.client.raw_driver.get(RECORD_PREFIX + sender) is None
            assert chain.node.app.nonce_storage.get_nonce(sender) == 0
            early = transition(sender, 2, "rotate", rotated, alice)
            both = [second, opening(alice, 2)]
            staged = await chain.interrupted(both)
            assert staged == await chain.block(
                both,
                rejected=[[first], [second, early], [second, spend(sender, alice, 2)]],
            )
            chain.check(sender, 2, alice)
            # Pending openings stay valid beside ordinary spends.
            await chain.block(
                [opening(alice, 3), spend(sender, alice, 4), opening(alice, 5)],
                rejected=[[opening(record(), 3, sender=sender)]],
            )
            chain.check(sender, 5, alice)
            rotate = transition(sender, 7, "rotate", rotated, alice)
            old = spend(sender, alice, 8)
            new = spend(sender, rotated, 8)
            reuse = (
                hybrid.AccountRecord(1, alice[0].active, rotated[0].recovery),
                alice[1],
                rotated[2],
            )
            batch = [spend(sender, alice, 6), rotate]
            staged = await chain.interrupted(batch)
            committed = await chain.block(
                batch,
                rejected=[
                    [rotate, old],
                    [rotate, new],
                    [transition(sender, 7, "rotate", rotated, alice, signer="active")],
                    [transition(sender, 7, "rotate", reuse, alice)],
                    [transition(sender, 7, "rotate", recovered, alice)],
                ],
            )
            assert staged == committed
            chain.check(sender, 7, rotated)
            recover = transition(sender, 9, "recover", recovered, rotated)
            await chain.block(
                [new, recover],
                rejected=[
                    [old],
                    [opening(alice, 8)],
                    [transition(sender, 9, "recover", recovered, alice)],
                ],
            )
            chain.check(sender, 9, recovered)
            await chain.block(
                [spend(sender, recovered, 10)], rejected=[[spend(sender, rotated, 10)]]
            )
            chain.check(sender, 10, recovered)
            # The next compact spend must be within 1024 of the committed nonce.
            await chain.block(
                [spend(sender, recovered, 1034)], rejected=[[spend(sender, recovered, 1035)]]
            )
            chain.check(sender, 1034, recovered)

    asyncio.run(run())


def test_native_legacy_enrollment(tmp_path):
    async def run():
        enrolled, replacement = record(), record(1)
        async with history(tmp_path, genesis()) as chain:
            old = SigningKey(bytes.fromhex(FOUNDER.private_key))
            enroll = transition(FOUNDER_ID, 1, "enroll", enrolled, old)
            newcomer = record()
            create = transition(hybrid.account_address(newcomer[0]), 0, "create", newcomer)
            await chain.block([legacy(0), enroll], rejected=[[enroll, legacy(2)], [create]])
            chain.check(FOUNDER_ID, 1, enrolled)
            transfer = spend(FOUNDER_ID, enrolled, 2, compact=False)
            rotate = transition(FOUNDER_ID, 3, "rotate", replacement, enrolled)
            await chain.block(
                [transfer, rotate], rejected=[[legacy(2)], [spend(FOUNDER_ID, enrolled, 2)]]
            )
            chain.check(FOUNDER_ID, 3, replacement)
            await chain.block(
                [spend(FOUNDER_ID, replacement, 4, compact=False)],
                rejected=[[spend(FOUNDER_ID, enrolled, 4, compact=False)]],
            )

    asyncio.run(run())

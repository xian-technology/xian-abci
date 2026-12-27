"""One-time upgrade of old addresses on a strict chain, on both applications.

The Python application and the native one run every proposal and block here from
separate stores. ``history`` compares each reply, each app hash and, at the end, every key.
"""

import asyncio
from decimal import Decimal

import pytest
from abci_methods.test_account_registry import record
from abci_node import CHAIN_ID, Ed25519Account, signed_tx
from nacl.signing import SigningKey
from test_native_accounts import (
    FOUNDER_ID,
    VALIDATOR_ID,
    envelope,
    genesis,
    history,
    opening,
    payload,
    proof,
    spend,
    transition,
)
from test_native_admission import checks
from test_native_genesis import set_rewards
from test_native_patches import install, refuses
from test_native_replay import BINARY
from xian_accounts import hybrid

from abci.malachite.v1.types_pb2 import ResponseProcessProposal
from xian.account_registry import LEGACY_PREFIX, POLICY_KEY, RECORD_PREFIX
from xian.utils.encoding import canonical_json_text

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")

OPEN = {"version": 2, "transition_chi": 4096, "enrollment_open": True}
CLOSED = OPEN | {"enrollment_open": False}
REJECT = ResponseProcessProposal.REJECT
CHI_RATE = 500
NOT_LISTED = "account is not listed for enrollment"
UNAVAILABLE = "legacy enrollment is unavailable"
HAS_RECORD = "invalid account transition for current authority"
NEEDS_BOTH = "hybrid authorization required"


def old_key(seed):
    return SigningKey(bytes([seed]) * 32)


def address(key):
    return bytes(key.verify_key).hex()


RICH, POOR, LAST, FOREIGN = (old_key(seed) for seed in (21, 22, 23, 24))


def upgradable(founder, validator, *, listed=(RICH, POOR, LAST), policy=OPEN):
    initial = genesis({FOUNDER_ID: founder[0].to_dict(), VALIDATOR_ID: validator[0].to_dict()})
    rows = [row for row in initial["abci_genesis"]["genesis"] if row["key"] != POLICY_KEY]
    rows.append({"key": POLICY_KEY, "value": policy})
    rows += [{"key": LEGACY_PREFIX + address(key), "value": True} for key in listed]
    balances = {RICH: 1000, POOR: 1, LAST: 50}
    rows += [{"key": f"currency.balances:{address(k)}", "value": balances[k]} for k in listed]
    initial["abci_genesis"]["genesis"] = sorted(rows, key=lambda row: row["key"])
    set_rewards(initial, {})
    return initial


def enroll(key, nonce, keys, *, sender=None, **changes):
    """An enrollment signed with an old key, for its own address unless told otherwise."""
    candidate, active, recovery = keys
    sender = sender or address(key)
    call = payload(sender, nonce, "_accounts", "enroll", {"record": candidate.to_dict()}) | changes
    message = canonical_json_text(call).encode()
    return envelope(
        call,
        scheme=hybrid.ENROLL_SCHEME,
        signature=key.sign(hybrid.enrollment_transcript(message)).signature.hex(),
        active_proof=proof(candidate.active, candidate.epoch, message, active, "new_active"),
        recovery_proof=proof(
            candidate.recovery, candidate.epoch, message, recovery, "new_recovery"
        ),
    )


def classical(key, nonce, contract="currency", function="transfer", **kwargs):
    account = Ed25519Account(bytes(key).hex())
    return signed_tx(
        account, contract, function, kwargs or {"amount": 1, "to": FOUNDER_ID}, nonce=nonce
    )


def balance(chain, account):
    return chain.node.app.client.raw_driver.get(f"currency.balances:{account}")


async def decided(chain, attacks):
    """Decide a block of refused transactions: each costs nothing and has the same reason."""
    # The mempool of both applications refuses each of them, new and on a recheck.
    await checks(chain, [(raw, 1) for raw, _ in attacks])
    before = {key: balance(chain, address(key)) for key in (RICH, POOR, LAST, FOREIGN)}
    result = await chain.block(
        [raw for raw, _ in attacks], codes=[1] * len(attacks), proposal_status=REJECT
    )
    for (raw, reason), reply in zip(attacks, result.tx_results, strict=True):
        assert reason in reply.data.decode(), reply
    assert before == {key: balance(chain, address(key)) for key in before}


def test_only_the_holder_of_a_listed_key_upgrades_its_address_once(tmp_path):
    async def run():
        founder, validator, keys, rival = record(), record(), record(), record()
        rich = address(RICH)
        async with history(tmp_path, upgradable(founder, validator)) as chain:
            await chain.block([spend(FOUNDER_ID, founder, 0, to=address(FOREIGN), amount=100)])
            reused = hybrid.PublicKeys(bytes(RICH.verify_key), keys[0].active.ml_dsa_65)
            as_active = hybrid.AccountRecord(0, reused, keys[0].recovery)
            later = hybrid.AccountRecord(1, keys[0].active, keys[0].recovery)
            await decided(
                chain,
                [
                    # The old key moves nothing, whatever the policy says.
                    (classical(RICH, 0), NEEDS_BOTH),
                    (classical(RICH, 0, amount=10, to=address(FOREIGN)), NEEDS_BOTH),
                    (classical(RICH, 0, "currency", "approve", amount=1, to="con_x"), NEEDS_BOTH),
                    (spend(rich, keys, 0), "hybrid account required"),
                    # Somebody else's key, a new address and one that only received funds.
                    (enroll(FOREIGN, 0, rival, sender=rich), "Signature was forged or corrupt"),
                    (enroll(LAST, 0, rival, sender=rich), "Signature was forged or corrupt"),
                    (enroll(FOREIGN, 0, rival), NOT_LISTED),
                    (
                        enroll(FOREIGN, 0, rival, sender=hybrid.account_address(rival[0])),
                        NOT_LISTED,
                    ),
                    # A listed address can't take another way to a record.
                    (transition(rich, 0, "create", keys), "needs no registration"),
                    (opening(keys, 0, sender=rich), "not the address of the carried"),
                    (transition(rich, 0, "rotate", record(1), keys), HAS_RECORD),
                    # Bound to this chain, the price, epoch zero and fresh keys.
                    (enroll(RICH, 0, keys, chain_id="xian-old-1"), "chain"),
                    (enroll(RICH, 0, keys, chi_supplied=4095), "insufficient registry chi budget"),
                    (
                        enroll(RICH, 0, (as_active, (bytes(RICH), keys[1][1]), keys[2])),
                        "must be fresh",
                    ),
                    (enroll(RICH, 0, (later, keys[1], keys[2])), "invalid next key epoch"),
                ],
            )
            first, second = enroll(RICH, 0, keys), enroll(RICH, 1, rival)
            interrupted = await chain.interrupted([first])
            assert interrupted == await chain.block(
                [first],
                rejected=[
                    [first, first],
                    [first, enroll(RICH, 1, keys)],
                    [first, second],
                    [first, spend(rich, keys, 1)],
                    [first, classical(RICH, 1)],
                ],
            )
            chain.check(rich, 0, keys)
            assert balance(chain, rich) == Decimal(1000) - Decimal(4096) / CHI_RATE
            await decided(
                chain,
                [
                    (first, HAS_RECORD),
                    (second, HAS_RECORD),
                    (enroll(RICH, 1, keys), HAS_RECORD),
                    (classical(RICH, 1), NEEDS_BOTH),
                    (spend(rich, rival, 1), "invalid hybrid transaction signature"),
                ],
            )
            await chain.block([spend(rich, keys, 1, to=address(POOR), amount=9)])
            # The upgraded account rotates like every other. Its listing stays without effect.
            replacement = record(1)
            await chain.block([transition(rich, 2, "rotate", replacement, keys)])
            await decided(chain, [(enroll(RICH, 3, rival), HAS_RECORD)])
            assert chain.node.app.client.raw_driver.get(LEGACY_PREFIX + rich) is True

    asyncio.run(run())


def test_an_address_below_the_price_keeps_its_right_to_upgrade(tmp_path):
    async def run():
        founder, validator, keys = record(), record(), record()
        poor = address(POOR)
        async with history(tmp_path, upgradable(founder, validator)) as chain:
            await chain.block([enroll(POOR, 0, keys)], codes=[1])
            assert chain.node.app.client.raw_driver.get(RECORD_PREFIX + poor) is None
            fund = spend(FOUNDER_ID, founder, 0, to=poor, amount=20)
            # The first attempt used up its nonce, so its bytes are worthless.
            await chain.block([fund], rejected=[[enroll(POOR, 0, keys)]])
            await chain.block([enroll(POOR, 1, keys)])
            chain.check(poor, 1, keys)
            await chain.block([spend(poor, keys, 2, to=FOUNDER_ID)])

    asyncio.run(run())


ACTIVATION = 8


def policy_patch(patch_id, policy, height=ACTIVATION):
    return {
        "version": 1,
        "patch_id": patch_id,
        "chain_id": CHAIN_ID,
        "activation_height": height,
        "changes": [{"key": POLICY_KEY, "value": policy}],
    }


def propose(chain, validator, nonce, patch_id):
    bundle = chain.node.app.state_patch_manager.local_bundles[patch_id]
    call = payload(
        VALIDATOR_ID,
        nonce,
        "governance",
        "propose_state_patch",
        {
            "patch_id": patch_id,
            "bundle_hash": bundle.bundle_hash,
            "activation_height": bundle.activation_height,
            "emergency": True,
        },
    ) | {"chi_supplied": 160_000}
    message = canonical_json_text(call).encode()
    signature = proof(validator[0].active, 0, message, validator[1])
    return hybrid.compact_transaction(message, bytes.fromhex(signature))


async def approve(chain, founder, validator, bundles):
    install(chain, bundles)
    await chain.block([spend(FOUNDER_ID, founder, 0, to=VALIDATOR_ID, amount=5000)])
    await chain.block(
        [propose(chain, validator, n, bundle["patch_id"]) for n, bundle in enumerate(bundles)]
    )
    while chain.height < ACTIVATION:
        await chain.block([])


def test_a_vote_closes_the_upgrade_and_nothing_opens_it_again(tmp_path):
    async def run():
        founder, validator, keys = record(), record(), record()
        async with history(tmp_path, upgradable(founder, validator)) as chain:
            await approve(chain, founder, validator, [policy_patch("close-upgrade", CLOSED)])
            driver = chain.node.app.client.raw_driver
            assert driver.get(POLICY_KEY) == OPEN
            # The block of the change still follows the policy of its parent.
            await chain.block([enroll(RICH, 0, keys)])
            assert driver.get(POLICY_KEY) == CLOSED
            chain.check(address(RICH), 0, keys)
            await decided(
                chain,
                [
                    (enroll(LAST, 0, record()), UNAVAILABLE),
                    (enroll(FOREIGN, 0, record()), UNAVAILABLE),
                    (classical(LAST, 0), NEEDS_BOTH),
                    (enroll(RICH, 1, record()), UNAVAILABLE),
                ],
            )
            # The funds stay, others still reach the address, upgraded accounts go on.
            await chain.block([spend(address(RICH), keys, 1, to=address(LAST), amount=5)])
            assert balance(chain, address(LAST)) == 55
            assert driver.get(LEGACY_PREFIX + address(LAST)) is True

    asyncio.run(run())


@pytest.mark.parametrize(
    ("policy", "patches"),
    [
        # The second patch of one block is judged against the first.
        (OPEN, [("a-close", CLOSED), ("b-open", OPEN)]),
        (CLOSED, [("open", OPEN)]),
        ({"version": 2, "transition_chi": 4096}, [("open", OPEN)]),
        (OPEN, [("remove", {"version": 2, "transition_chi": 4096})]),
    ],
)
def test_a_vote_that_would_open_the_upgrade_stops_both_applications(tmp_path, policy, patches):
    async def run():
        founder, validator = record(), record()
        initial = upgradable(
            founder, validator, listed=(RICH,) if policy == OPEN else (), policy=policy
        )
        async with history(tmp_path, initial) as chain:
            bundles = [policy_patch(patch_id, value) for patch_id, value in patches]
            await approve(chain, founder, validator, bundles)
            await refuses(chain, [], ValueError, "enrollment can only be closed")

    asyncio.run(run())

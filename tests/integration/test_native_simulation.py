"""Simulate on independent application stores, then execute real signed transactions."""

import asyncio
import json
from decimal import ROUND_DOWN, Decimal, localcontext

import pytest
from abci_methods.test_account_registry import record
from abci_node import FOUNDER, local_genesis, signed_tx
from nacl.signing import SigningKey
from native_query_helpers import history
from test_native_accounts import FOUNDER_ID, VALIDATOR_ID, genesis, spend, transition
from test_native_patches import genesis as patch_genesis
from test_native_patches import inventory, prepare
from test_native_rejected import RECIPIENT, metered_genesis, transfer
from test_native_replay import BINARY

from xian.simulator import TransactionSimulator
from xian.state_root import compute_exported_state_root

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
ROUTE = "/simulate_tx"
BALANCE = f"currency.balances:{RECIPIENT}"
SOURCE = """@export
def reveal(options: dict):
    return [block_num, now.year, block_hash, list(options.keys()), options]
"""


def payment(amount=1):
    return {
        "sender": FOUNDER_ID,
        "contract": "currency",
        "function": "transfer",
        "kwargs": {"to": RECIPIENT, "amount": amount},
    }


def encode(payload):
    return json.dumps(payload, ensure_ascii=False).encode()


async def simulate(chain, payload):
    raw = encode(payload)
    by_data = await chain.query(ROUTE, raw)
    by_path = await chain.query(f"{ROUTE}/{raw.hex()}")
    assert by_data.code == by_path.code == 0
    assert by_data.info == by_path.info == "dict"
    assert by_data.key == b"" and by_path.key == raw.hex().encode()
    assert by_data.value == by_path.value
    return json.loads(by_data.value)


def assert_fee(quote, mode, rate):
    assert quote["tx_fee_mode"] == mode
    assert quote["chi_rate"] == str(rate)
    assert quote["max_tx_chi"] == 10_000
    with localcontext() as ctx:
        ctx.prec = 100
        cost = Decimal(quote["chi_used"]) / rate if mode == "paid_metered" else Decimal(0)
        fee = cost.quantize(Decimal("1e-30"), rounding=ROUND_DOWN)
        assert quote["estimated_fee"] == format(fee.normalize(), "f")


@pytest.mark.parametrize("mode", ["paid_metered", "free_metered"])
def test_simulation_estimate_funds_real_payment_without_earlier_writes(tmp_path, mode):
    async def run():
        initial = metered_genesis(mode)
        rate = 997  # Repeating fractional fee for a paid transfer.
        state = initial["abci_genesis"]
        for entry in state["genesis"]:
            if entry["key"] == "chi_cost.S:value":
                entry["value"] = rate
        initial["app_hash"] = state["hash"] = compute_exported_state_root(state).hex()
        async with history(tmp_path, initial) as chain:
            payload = dict(payment(), nonce=9)
            prior = await chain.query(f"/get/{BALANCE}")
            quote = await simulate(chain, {"payload": dict(payload, chi_supplied=1)})
            assert_fee(quote, mode, rate)
            assert quote["payload"] == payload
            assert quote["status"] == 0
            assert quote["events"][0]["event"] == "Transfer"
            assert (await chain.query(f"/get/{BALANCE}")) == prior
            block = await chain.finalize([transfer(9, chi=quote["chi_used"])])
            receipt = block.tx_results[0]
            assert receipt.code == 0
            assert json.loads(receipt.data)["chi_used"] == quote["chi_used"]
            assert await simulate(chain, payload) == quote
            await chain.commit()
            assert (await chain.query(f"/get/{BALANCE}")).value == b"1"
            next_quote = await simulate(chain, payment())
            writes = {row["key"]: row["value"] for row in next_quote["state"]}
            assert writes[BALANCE] == {"__fixed__": "2"}
            assert (await chain.query(f"/get/{BALANCE}")).value == b"1"
            failed = await simulate(chain, payment(-1))
            assert_fee(failed, mode, rate)
            assert failed["status"] == 1 and failed["events"] == []
            assert "Cannot send negative balances" in failed["result"]
            assert bool(failed["state"]) == (mode == "paid_metered")

    asyncio.run(run())


def test_simulation_uses_registration_only_after_commit(tmp_path):
    async def run():
        async with history(tmp_path, genesis()) as chain:
            call = payment({"__fixed__": "1.99"})
            legacy = await simulate(chain, call)
            keys = record()
            old = SigningKey(bytes.fromhex(FOUNDER.private_key))
            await chain.finalize([transition(FOUNDER_ID, 0, "enroll", keys, old)])
            assert await simulate(chain, call) == legacy
            await chain.commit()
            enrolled = await simulate(chain, call)
            assert enrolled["status"] == legacy["status"] == 0
            assert enrolled["chi_used"] > legacy["chi_used"]
            await chain.block([spend(FOUNDER_ID, keys, 1, compact=False)])

    asyncio.run(run())


def test_simulation_compact_spend_with_explicit_nonce(tmp_path):
    async def run():
        keys = record()
        initial = genesis({FOUNDER_ID: keys[0].to_dict(), VALIDATOR_ID: record()[0].to_dict()})
        async with history(tmp_path, initial) as chain:
            call = dict(payment(), nonce=1023)
            quote = await simulate(chain, call)
            assert quote["status"] == 0 and quote["payload"] == call
            await chain.block([spend(FOUNDER_ID, keys, 1023, to=RECIPIENT)])
            assert (await simulate(chain, payment()))["state"] != quote["state"]

    asyncio.run(run())


def test_simulation_uses_committed_code_and_fee_schedule(tmp_path):
    async def run():
        patches = inventory(6000)
        patches[0]["changes"].append({"key": "chi_cost.S:value", "value": 700})
        async with history(tmp_path, patch_genesis(), patches=patches) as chain:
            await prepare(chain, patches)
            call = dict(sender=FOUNDER_ID, contract="con_cutover", function="update")
            before = await simulate(chain, call)
            assert before["tx_fee_mode"] == "paid_metered"
            assert before["max_tx_chi"] == 200_000
            assert before["chi_rate"] != "700"
            assert {"key": "con_cutover.current", "value": 11} in before["state"]
            await chain.finalize([])
            assert await simulate(chain, call) == before
            await chain.commit()
            after = await simulate(chain, call)
            assert after["chi_used"] == 5000
            assert after["tx_fee_mode"] == "free_metered"
            assert after["max_tx_chi"] == 6000
            assert after["chi_rate"] == "700"
            assert after["estimated_fee"] == "0"
            assert after["state"] == [{"key": "con_cutover.current", "value": 77}]
            assert not (await chain.query("/get/con_cutover.current")).value

    asyncio.run(run())


def test_simulated_deployment_is_discarded_and_kwargs_follow_signing_order(tmp_path):
    async def run():
        async with history(tmp_path, local_genesis()) as chain:
            args = {"name": "con_sim", "code": SOURCE}
            call = dict(
                sender=FOUNDER_ID, contract="submission", function="submit_contract", kwargs=args
            )
            deploy = await simulate(chain, call)
            assert deploy["status"] == 0 and deploy["events"][0]["event"] == "ContractDeployed"
            options = {"z": "É 🧭", "a": {"__big_int__": str(10**30)}}
            view = dict(
                sender=FOUNDER_ID,
                contract="con_sim",
                function="reveal",
                kwargs={"options": options},
            )
            assert (await simulate(chain, view))["status"] == 1
            tx = signed_tx(FOUNDER, "submission", "submit_contract", args, nonce=0, chi=150_000)
            await chain.block([tx])
            result = (await simulate(chain, view))["result"]
            assert result[:2] == [2, 2026]
            assert result[3:] == [["a", "z"], options]
            await chain.block([])
            later = (await simulate(chain, view))["result"]
            assert later[0] == 3 and later[2] != result[2]

    asyncio.run(run())


def test_simulation_distinguishes_query_and_payload_failures(tmp_path):
    async def run():
        async with history(tmp_path, local_genesis()) as chain:
            raw = encode(payment())
            for path, data in [
                (ROUTE, b""),
                (f"{ROUTE}/{raw.hex()}", raw),
                (f"{ROUTE}/aa/bb", b""),
            ]:
                refused = await chain.query(path, data)
                assert refused.code == 1 and "single simulation payload" in refused.log
            invalid_tag = {"__fixed__": "0.500"}
            for call in (payment(invalid_tag), dict(payment(), kwargs=invalid_tag)):
                assert (await chain.query(ROUTE, encode(call))).code == 1
            for body in [
                b"bad",
                b"[]",
                b"{}",
                b'{"payload":null}',
                b'{"x":-0}',
                b'{"x":2.5}',
                encode(dict(payment(), nonce=True)),
                encode(dict(payment(), nonce=-1)),
                encode(dict(payment(), kwargs=[])),
                encode(dict(payment(), kwargs={"__fixed__": "1.5"})),
                encode(dict(payment(), kwargs={"__time__": [2026, 11, 15]})),
                raw.ljust(131073),
            ]:
                response = await chain.query(ROUTE, body)
                assert response.code == 0
                error = json.loads(response.value)
                assert error["status"] == 1 and error["chi_used"] == 0
                assert error["payload"] is None and error["state"] == []
                assert {"tx_fee_mode", "chi_rate", "estimated_fee", "max_tx_chi"}.isdisjoint(error)
            bad_hex = await chain.query(f"{ROUTE}/not-hex")
            assert json.loads(bad_hex.value)["status"] == 1
            accepted = await chain.query(ROUTE, raw.ljust(131072))
            assert json.loads(accepted.value)["status"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("name", [True, 7, None, ["con_a"], "con_a"])
def test_simulated_submission_reports_any_name(tmp_path, name):
    """A name of another type is an argument like any other: the call runs and
    fails by the contract's rules in both applications."""

    async def run():
        async with history(tmp_path, local_genesis()) as chain:
            call = dict(payment(), contract="submission", function="submit_contract")
            quote = await simulate(chain, dict(call, kwargs={"name": name, "code": "x = 1\n"}))
            assert quote["status"] == 1 and quote["chi_used"] > 0

    asyncio.run(run())


NAMES = "con_nameservice"


NAME_CALLS = [
    ("mint_name", {"name": "second"}),
    ("set_primary_name", {"name": "name0"}),
    ("set_records", {"name": "name0", "records": {"url": "xian.org"}}),
    ("renew_name", {"name": "name0"}),
    ("renew_name", {"name": "name0", "forever": True}),
    ("mint_name", {"name": "third", "forever": True}),
]


@pytest.mark.parametrize(
    ("contract", "setup", "start", "calls"),
    [
        (NAMES, [], lambda turn: ("mint_name", {"name": f"name{turn}"}), NAME_CALLS),
        (
            "validators",
            [("validators", "delegate", {"validator": VALIDATOR_ID, "amount": 500})],
            lambda turn: ("undelegate", {"validator": VALIDATOR_ID, "amount": 1}),
            [("undelegate", {"validator": VALIDATOR_ID, "amount": 2})],
        ),
    ],
    ids=["names", "staking"],
)
def test_quote_after_a_clock_starts_pays_for_the_next_block(
    tmp_path, contract, setup, start, calls
):
    """A purchase or an unbonding starts a clock that the next block sets before
    its transactions. A quote made in between must cover that block's work."""

    async def run():
        async with history(tmp_path, metered_genesis("paid_metered")) as chain:

            async def send(target, function, kwargs, chi=9000):
                nonce = next(nonces)
                tx = signed_tx(FOUNDER, target, function, kwargs, nonce=nonce, chi=chi)
                block = await chain.block([tx])
                return json.loads(block.tx_results[0].data)["chi_used"]

            nonces = iter(range(100))
            await chain.block([])
            await send("currency", "approve", {"to": contract, "amount": 100_000})
            for call in setup:
                await send(*call)
            for turn, (function, kwargs) in enumerate(calls):
                await send(contract, *start(turn))
                call = dict(sender=FOUNDER_ID, contract=contract, function=function, kwargs=kwargs)
                quote = await simulate(chain, call)
                assert quote["status"] == 0, quote
                used = await send(contract, function, kwargs, chi=quote["chi_used"])
                assert used == quote["chi_used"]

    asyncio.run(run())


def test_simulation_leaves_the_clocks_to_the_block(tmp_path):
    async def run():
        async with history(tmp_path, local_genesis()) as chain:
            assert (await simulate(chain, payment()))["status"] == 0
            ready = "/get/time_checkpoints.keeper_ready"
            assert (await chain.query(ready)).value == b"False"
            # Also when the caller's own pending state is what the call reads.
            app = chain.node.app
            local = TransactionSimulator(client=app.client, chain_id=app.chain_id)
            assert local.simulate(payment(), block_meta={"height": 1, "nanos": 1})["status"] == 0
            assert app.client.raw_driver.get("time_checkpoints.keeper_ready") is False
            await chain.block([])
            assert (await chain.query(ready)).value == b"True"

    asyncio.run(run())


CLOCK_JOB = "validator_penalties.time_anchor_jobs:1"


@pytest.mark.parametrize(
    ("records", "reason"),
    [
        ({"time_checkpoints.keeper_ready": "a"}, "time-checkpoint protocol/readiness marker"),
        ({"time_checkpoints.protocol_version": 2}, "time-checkpoint protocol/readiness marker"),
        ({"time_checkpoints.queue_head": -1}, "time-checkpoint queue head"),
        ({"time_checkpoints.queue_head": 1}, "time-checkpoint requested height"),
        ({"validator_penalties.time_anchor_head": 0}, "staking time-anchor queue head"),
        ({"validator_penalties.time_anchor_head": 1}, "staking time-anchor queue job"),
        (
            {"validator_penalties.time_anchor_head": 1, CLOCK_JOB: {"height": "1"}},
            "staking time-anchor queue job",
        ),
    ],
)
def test_simulation_names_a_clock_it_cannot_read(tmp_path, records, reason):
    async def run():
        initial = local_genesis()
        state = initial["abci_genesis"]
        entries = {entry["key"]: entry["value"] for entry in state["genesis"]} | records
        state["genesis"] = [{"key": key, "value": entries[key]} for key in sorted(entries)]
        initial["app_hash"] = state["hash"] = compute_exported_state_root(state).hex()
        async with history(tmp_path, initial) as chain:
            result = (await simulate(chain, payment()))["result"]
            assert result == f"Simulation error: invalid {reason}"

    asyncio.run(run())

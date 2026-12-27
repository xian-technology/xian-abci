"""The mainnet draft with five throwaway validators and three foundation members.

One history goes through the first year of the launch shares. Both applications
answer every request alike, and the balances are checked against the promises.
"""

import asyncio
import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from abci_methods.test_account_registry import proof, record
from abci_node import CHAIN_ID
from google.protobuf.timestamp_pb2 import Timestamp
from native_fuzz import (
    BINARY,
    DAY,
    SECOND,
    Actor,
    History,
    pair_of_applications,
    wide,
)
from node_requests import init_request
from pqcrypto.sign import ml_dsa_65
from xian_accounts import hybrid

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import Misbehavior, RequestFinalizeBlock
from xian.genesis_builder import build_bundle_network_genesis
from xian.utils.encoding import canonical_json_text

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
CONFIGS = Path(__file__).absolute().parents[3] / "xian-configs"
GENESIS_TIME = "2026-11-15T00:00:00Z"
YEAR = 365 * DAY
BONUS = 500_000
SUPPLIED = 20_000
PAYEE = "ee" * 32


def launch_people():
    scripts = str(CONFIGS / "scripts")
    sys.path.insert(0, scripts)
    try:
        spec = importlib.util.spec_from_file_location(
            "launch_people", CONFIGS / "scripts/launch_people.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(scripts)


class Launch(History):
    def __init__(self, root: Path):
        super().__init__(0, root, 0)
        self.operators = [Actor(bytes([20 + i]) * 32) for i in range(5)]
        self.members = [Actor(bytes([40 + i]) * 32) for i in range(4)]  # the last one is spare
        for actor in (*self.operators, *self.members):
            actor.keys, actor.nonce = record(), 0
        for actor in self.operators:
            actor.consensus_key = ml_dsa_65.generate_keypair()[0].hex()
        self.start = int(datetime.fromisoformat(GENESIS_TIME).timestamp()) * SECOND

    def genesis(self) -> dict:
        contracts = shutil.copytree(CONFIGS / "contracts", self.root / "contracts")
        people = {
            "operators": [
                {"account": actor.id, "consensus_key": actor.consensus_key}
                for actor in self.operators
            ],
            "foundation_members": [actor.id for actor in self.members[:3]],
            "nameservice_manager": "con_foundation",
            "dex_owner": "con_foundation",
        }
        everybody = (*self.operators, *self.members)
        launch_people().fill(
            contracts, people, {actor.id: actor.keys[0].to_dict() for actor in everybody}
        )
        path = contracts / "contracts_mainnet.json"
        bundle = json.loads(path.read_text())
        [currency] = [row for row in bundle["contracts"] if row["name"] == "currency"]
        balances = currency["constructor_args"]["initial_balances"]
        balances |= {actor.id: "1000" for actor in everybody}  # they pay for their calls
        balances["dao"] = str(int(balances["dao"]) - 1000 * len(everybody))
        path.write_text(json.dumps(bundle))
        manifest = json.loads((CONFIGS / "networks/mainnet/manifest.json").read_text())
        return build_bundle_network_genesis(
            chain_id=CHAIN_ID,
            network="mainnet",
            genesis_time=GENESIS_TIME,
            runtime_features=manifest["runtime_features"],
            fee_policy=manifest["fee_policy"],
            contracts_dir=contracts,
        )

    async def open(self):
        genesis = self.genesis()
        self.apps = pair_of_applications(self.root, genesis)
        await asyncio.gather(*[app.start() for app in self.apps])
        reply = await self.same("init_chain", init_chain=init_request(genesis))
        self.parent = wire.Checkpoint(height=0, app_hash=reply.init_chain.app_hash)

    async def close(self):
        await asyncio.gather(*[app.finish() for app in self.apps])
        self.compare_rows()

    def call(self, actor, contract, function, **kwargs) -> bytes:
        payload = {
            "chain_id": CHAIN_ID,
            "chi_supplied": SUPPLIED,
            "contract": contract,
            "function": function,
            "kwargs": wide(kwargs),
            "nonce": actor.nonce,
            "sender": actor.id,
        }
        actor.nonce += 1
        message = canonical_json_text(payload).encode()
        keys, secrets, _ = actor.keys
        signature = proof(keys.active, keys.epoch, message, secrets)
        return hybrid.compact_transaction(message, bytes.fromhex(signature))

    async def block(self, *txs, after=SECOND, misbehavior=()):
        """One decided block with these calls. Returns the receipt of each."""
        self.height, self.nanos = self.height + 1, max(self.nanos, self.start) + after
        block = RequestFinalizeBlock(
            txs=txs,
            misbehavior=misbehavior,
            height=self.height,
            time=Timestamp(seconds=self.nanos // SECOND),
            hash=hashlib.sha256(str(self.height).encode()).digest(),
        )
        reply = await self.same(
            "finalize", finalize_block=wire.FinalizeBlock(parent=self.parent, block=block)
        )
        assert reply is not None, self.reason
        result = reply.finalize_block
        self.updates = result.validator_updates
        self.parent = wire.Checkpoint(height=self.height, app_hash=result.app_hash)
        await self.same(
            "commit", commit_block=wire.CommitBlock(checkpoint=self.parent, block_id=block.hash)
        )
        return [json.loads(tx.data) | {"code": tx.code} for tx in result.tx_results]

    async def passes(self, *txs, **options):
        receipts = await self.block(*txs, **options)
        assert [receipt["code"] for receipt in receipts] == [0] * len(txs), receipts
        return receipts

    async def refuses(self, message, tx):
        [receipt] = await self.block(tx)
        assert receipt["code"] != 0 and message in receipt["result"], receipt

    async def value(self, key):
        query = (await self.get(key)).value
        return json.loads(query) if query else None

    async def balance(self, account, variable="currency.balances") -> Decimal:
        reply = await self.get(f"{variable}:{account}")
        return Decimal((reply.value or b"0").decode())

    async def decide(self, kind, arg):
        """A vote of the validators with four of the five."""
        first, *others = self.operators[:4]
        [receipt] = await self.passes(
            self.call(first, "validators", "propose_vote", type_of_vote=kind, arg=arg)
        )
        number = await self.value("validators.total_votes")
        assert receipt["code"] == 0
        await self.passes(
            *[
                self.call(actor, "validators", "vote", proposal_id=number, vote="yes")
                for actor in others
            ]
        )
        return number

    async def ask(self, member, *calls) -> int:
        actions = [
            {"contract": contract, "function": function, "kwargs": kwargs}
            for contract, function, kwargs in calls
        ]
        await self.passes(
            self.call(member, "con_foundation", "propose", title="A proposal", calls=actions)
        )
        return await self.value("con_foundation.proposal_count")

    def vote(self, member, number):
        return self.call(member, "con_foundation", "vote", proposal_id=number, choice="for")

    def execute(self, member, number):
        return self.call(member, "con_foundation", "execute", proposal_id=number)


async def foundation_pays_with_two_votes(chain):
    first, second, lost, spare = chain.members
    number = await chain.ask(first, ("currency", "transfer", {"amount": 1000, "to": PAYEE}))
    await chain.passes(chain.vote(first, number))
    await chain.refuses("cannot be executed now", chain.execute(first, number))
    # The vote and the payment fit in one block.
    await chain.passes(chain.vote(second, number), chain.execute(first, number))
    assert await chain.balance(PAYEE) == 1000
    assert await chain.balance("con_foundation") == 999_000
    await chain.refuses("cannot be executed now", chain.execute(first, number))

    number = await chain.ask(
        first,
        ("con_dao_power", "set_seats", {"account": lost.id, "seats": 0}),
        ("con_dao_power", "set_seats", {"account": spare.id, "seats": 1}),
    )
    await chain.passes(
        chain.vote(first, number), chain.vote(second, number), chain.execute(second, number)
    )
    number = await chain.ask(spare, ("currency", "transfer", {"amount": 1, "to": PAYEE}))
    await chain.refuses("no voting power", chain.vote(lost, number))
    await chain.passes(
        chain.vote(spare, number), chain.vote(first, number), chain.execute(spare, number)
    )
    assert await chain.balance(PAYEE) == 1001


def foundation_shares(receipt) -> list[Decimal]:
    """A fifth of the fee, without the burned half of the chi that the call left over.

    The half is rounded, so the call used one of two numbers of chi.
    """
    used = 2 * receipt["chi_used"] - SUPPLIED
    return [Decimal(chi) / 500 / 5 for chi in (used, used + 1)]


async def fees_and_payouts_reach_the_foundation(chain):
    await chain.decide(
        "reward_change", [{"__fixed__": "0.5"}, 0, {"__fixed__": "0.2"}, {"__fixed__": "0.3"}]
    )
    before = await chain.balance("con_foundation")
    [receipt] = await chain.passes(
        chain.call(chain.members[0], "currency", "transfer", amount=1, to=PAYEE)
    )
    share = await chain.balance("con_foundation") - before
    assert share in foundation_shares(receipt)

    payout = await chain.decide(
        "dao_payout", {"contract_name": "currency", "amount": 5000, "to": "con_foundation"}
    )
    pay = [chain.members[0], "dao", "pay"]
    await chain.refuses("seven days", chain.call(*pay, proposal_id=payout))
    await chain.block(after=7 * DAY)
    before = await chain.balance("con_foundation")
    [receipt] = await chain.passes(chain.call(*pay, proposal_id=payout))
    gained = await chain.balance("con_foundation") - before
    assert gained - 5000 in foundation_shares(receipt)


async def a_removed_validator_loses_the_bonus_and_keeps_the_rest(chain):
    leaver = chain.operators[4]
    await chain.refuses("bonus", chain.call(leaver, "validators", "unbond_self", amount=1))
    await chain.passes(
        chain.call(leaver, "currency", "approve", amount=100, to="validators"),
        chain.call(leaver, "validators", "bond_self", amount=100),
    )
    before = await chain.balance("dao")
    await chain.decide("remove_member", leaver.id)
    gained = await chain.balance("dao") - before
    assert BONUS <= gained < BONUS + 10  # with its share of the fees
    assert len(await chain.value("validators.active_validators")) == 4
    unbond = await chain.value("validators.pending_unbond_counter")
    pending = await chain.value(f"validators.pending_unbonds:{unbond}")
    assert (pending["owner"], pending["amount"]) == (leaver.id, {"__fixed__": "100"})


async def a_double_vote_costs_part_of_the_bonus(chain):
    cheat = chain.operators[3]
    seen = Misbehavior(
        type=1,
        height=chain.height,
        total_voting_power=40,
        time=Timestamp(seconds=chain.nanos // SECOND),
    )
    seen.validator.address = hashlib.sha256(bytes.fromhex(cheat.consensus_key)).digest()[:20]
    seen.validator.power = 10
    await chain.block(misbehavior=[seen])
    for _ in range(5):
        await chain.block()
    for variable in ("validators.bonus_stake", "validators.self_bond"):
        assert await chain.balance(cheat.id, variable) == BONUS * Decimal("0.95")


async def after_a_year_the_bonus_is_ordinary_stake(chain):
    winner = chain.operators[2]
    unbond = [winner, "validators", "unbond_self"]
    await chain.block(after=chain.start + YEAR - 2 * SECOND - chain.nanos)
    await chain.refuses("bonus", chain.call(*unbond, amount=1))
    await chain.passes(chain.call(winner, "validators", "announce_leave"))
    before = await chain.balance("dao")
    await chain.passes(chain.call(winner, "validators", "leave"), after=8 * DAY)
    assert await chain.balance("dao") - before < 10  # only fees
    number = await chain.value("validators.pending_unbond_counter")
    claim = [winner, "validators", "claim_unbond"]
    await chain.refuses("locked", chain.call(*claim, unbond_id=number))
    before = await chain.balance(winner.id)
    await chain.passes(chain.call(*claim, unbond_id=number), after=15 * DAY)
    assert BONUS - 50 < await chain.balance(winner.id) - before < BONUS  # less the fee
    await chain.refuses("already claimed", chain.call(*claim, unbond_id=number))


async def the_first_year(root):
    chain = Launch(root)
    await chain.open()
    try:
        await foundation_pays_with_two_votes(chain)
        await fees_and_payouts_reach_the_foundation(chain)
        await a_removed_validator_loses_the_bonus_and_keeps_the_rest(chain)
        await a_double_vote_costs_part_of_the_bonus(chain)
        await after_a_year_the_bonus_is_ordinary_stake(chain)
        await chain.close()
    finally:
        for app in chain.apps:
            await app.kill()


def test_the_launch_shares_keep_their_promises_in_both_applications():
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="xl-") as root:
        asyncio.run(the_first_year(Path(root)))

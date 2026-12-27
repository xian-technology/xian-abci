"""Random block histories for the Python application and the native replica.

Both applications run as real processes behind their private Unix sockets and
receive the same requests: signed, malformed and refused transactions,
governance and validator votes, state patches, evidence, odd clocks, queries
and kill/restart at every request boundary. ``run(seed)`` raises
``Difference`` at the first reply or stored row that is not identical.

    XIAN_REPLAY_BIN=... python tests/integration/native_fuzz.py FIRST LAST [BLOCKS]
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pickle
import random
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1])]

from abci_methods.test_account_registry import record
from abci_node import CHAIN_ID, FOUNDER, GENESIS_TIME, node_constants
from contracting.storage.driver import Driver
from contracting.storage.lmdb_environment import standalone_environment
from google.protobuf.timestamp_pb2 import Timestamp
from node_requests import init_request
from pqcrypto.sign import ml_dsa_65
from test_native_accounts import envelope, proof, transition
from test_native_replay import BINARY, NATIVE_ENV
from xian_accounts import Ed25519Account, hybrid
from xian_runtime_types.decimal import ContractingDecimal
from xian_runtime_types.encoding import decode

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import (
    Misbehavior,
    RequestCheckTx,
    RequestFinalizeBlock,
    RequestInfo,
    RequestPrepareProposal,
    RequestProcessProposal,
    RequestQuery,
    ResponseProcessProposal,
)
from abci.utils import read_message, write_message
from xian.constants import Constants
from xian.execution_policy import PROTOCOL_STOP_EXIT_CODE, VM_EXECUTION_MODE
from xian.genesis_builder import build_local_network_genesis
from xian.state_export import export_state, import_state, load_exported_state
from xian.state_root import exported_state_items, merkle_root_from_items
from xian.utils.encoding import (
    canonical_json_text,
    encode_transaction_bytes,
    normalize_for_abci_json,
)
from xian.utils.state_patches import StatePatchManager

SECOND = 1_000_000_000
DAY = 86_400 * SECOND
LMDB_ROWS = Path("xian/lmdb")
# Only for repeated runs of unchanged contracts: the key holds the options alone.
GENESIS_CACHE = os.environ.get("XIAN_FUZZ_CACHE")


class Difference(AssertionError):
    pass


class ProtocolStop(Exception):
    """The application needs another release to go on."""


class Application:
    """One application process and its consensus session."""

    def __init__(self, name: str, command: list, home: Path, socket: Path, env: dict):
        self.name, self.command, self.home = name, [str(part) for part in command], home
        self.socket, self.env = socket, env
        self.process = self.reader = self.writer = None
        self.log = open(home.parent / f"{name}.log", "ab")

    async def start(self):
        if self.name == "python":
            self.socket.unlink(missing_ok=True)
        self.process = await asyncio.create_subprocess_exec(
            *self.command, env=self.env, stdout=self.log, stderr=self.log
        )
        self.reader, self.writer = await self._connect()
        await self._open(self.reader, self.writer, wire.ROLE_CONSENSUS)

    async def _connect(self):
        async with asyncio.timeout(60):
            while True:
                if self.process.returncode is not None:
                    if self.process.returncode == PROTOCOL_STOP_EXIT_CODE:
                        raise ProtocolStop
                    raise ConnectionError(f"{self.name} exited {self.process.returncode}")
                try:
                    return await asyncio.open_unix_connection(self.socket)
                except (FileNotFoundError, ConnectionRefusedError):
                    await asyncio.sleep(0.01)

    async def _open(self, reader, writer, role):
        hello = wire.Open(version=1, role=role)
        reply = await self._exchange(reader, writer, open=hello)
        assert reply == wire.Response(open=hello), reply

    @staticmethod
    async def _exchange(reader, writer, **fields):
        writer.write(write_message(wire.Request(**fields)))
        await writer.drain()
        return await asyncio.wait_for(read_message(reader, wire.Response), 60)

    async def call(self, **fields):
        """The reply, or None when the application ends the session instead."""
        try:
            return await self._exchange(self.reader, self.writer, **fields)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None

    async def read(self, **fields):
        reader, writer = await self._connect()
        try:
            await self._open(reader, writer, wire.ROLE_READ)
            return await self._exchange(reader, writer, **fields)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None
        finally:
            writer.close()

    async def kill(self):
        if self.process is not None and self.process.returncode is None:
            self.process.kill()
        if self.process is not None:
            await self.process.wait()
        if self.writer is not None:
            self.writer.close()

    async def finish(self):
        """End the consensus session: the process must exit cleanly."""
        self.writer.close()
        return await asyncio.wait_for(self.process.wait(), 30)

    def rows(self) -> dict[bytes, bytes]:
        path = self.home / LMDB_ROWS
        with standalone_environment(path, readonly=True, lock=False) as env:
            return dict(env.iter_items(b""))


# --- generated contracts ---------------------------------------------------

LOGIC = """
import currency
total = Variable(default_value=0)
notes = Hash(default_value=None)
Seen = LogEvent("Seen", {"who": indexed(str), "what": (int, str, bool, decimal), "n": int})

@construct
def seed(start: int = 0):
    total.set(start)

@export
def note(key: str, value: Any):
    notes[key] = value
    total.set(total.get() + 1)
    return notes[key]

@export
def clock():
    notes["now"] = now
    notes["block"] = [block_num, block_hash, ctx.caller, ctx.signer]
    random.seed()
    notes["dice"] = [random.randint(1, 6), random.getrandbits(70)]
    return [now, now + datetime.timedelta(days=1), block_hash]

@export
def emit(what: Any, n: int):
    Seen({"who": ctx.caller, "what": what, "n": n})
    return what

@export
def odd(tag: str, value: Any):
    notes["odd", tag] = {tag: value}
    notes["odd", "list"] = [{tag: value}, value]
    notes["odd", "text"] = tag + "\\x00\\x01" + str(value)
    Seen({"who": tag + "\\x00", "what": str(value), "n": len(tag)})

@export
def loop(n: int):
    for i in range(n):
        total.set(total.get() + i)

@export
def pull(amount: decimal, to: str):
    currency.transfer_from(amount=amount, to=to, main_account=ctx.caller)
    notes[to] = amount / 3

@export
def fail(key: str, value: Any):
    notes[key] = value
    assert False, f"refused {value}"
"""
BROKEN = (
    "def f(:\n",
    "import os\n",
    "@export\ndef a():\n    return 1.5\n",
    "x = 1\n",
    "",
    "seen = Hash()\nif True:\n    seen = 1\n@export\ndef a():\n    return seen['a']\n",
)
# These compile, and all but the last fail when the module loads.
UNLOADABLE = [
    f"{code}\n@export\ndef note(key: str, value: Any):\n    return value\n"
    for code in (
        "rate = 1 // 0",
        "seen = Hash()\nseen['a'] = 1\nassert seen['a'] == 2, 'fresh ' + ctx.caller",
        "import currency\nassert currency.balance_of(address=ctx.caller) < 0, 'rich'",
        "big = [0] * 10000\nwhile True:\n    big = sorted(big)",
        "def deep(n):\n    return deep(n + 1)\nend = deep(0)",
        "import con_fuzz2",
        "assert ctx.submission_name is not None, 'only its deployment loads this'",
    )
]

VALUES = [
    0,
    1,
    -1,
    7,
    10**9,
    2**53,
    2**63,
    2**64,
    10**30,
    2**511,
    "",
    "a",
    "ü𝄞",
    "0" * 64,
    True,
    False,
    None,
    [],
    {},
    [1, "x", None],
    {"b": 1, "a": [2]},
    {"__fixed__": "0.1"},
    {"__fixed__": "1.000000000000000000000000000001"},
    {"__fixed__": "-3.5"},
    {"__time__": [2026, 11, 15, 0, 0, 0, 0]},
    {"__bytes__": "00ff"},
]

TAGS = ["__fixed__", "__big_int__", "__time__", "__bytes__", "__set__", "k", "", "\x01", "\x00"]


def wide(value):
    """Integers outside the safe JSON range cross as ``__big_int__`` tags."""
    if type(value) is int and abs(value) > 2**53 - 1:
        return {"__big_int__": str(value)}
    if isinstance(value, list):
        return [wide(item) for item in value]
    if isinstance(value, dict):
        return {key: wide(item) for key, item in value.items()}
    return value


OPEN_POLICY = {"enrollment_open": True, "transition_chi": 4096}
STRICT_POLICY = {"version": 2, "transition_chi": 4096}


class Actor:
    compact = 0.5  # the share of compact spends once it has keys

    def __init__(self, seed: bytes):
        self.account = Ed25519Account(seed.hex())
        self.id = self.account.public_key
        self.keys = None  # hybrid keys once enrolled
        self.consensus_key = self.id

    def sign(self, payload: dict, rng) -> bytes:
        message = canonical_json_text(payload)
        if self.keys is None:
            tx = {"metadata": {"signature": self.account.sign_msg(message)}, "payload": payload}
            return encode_transaction_bytes(canonical_json_text(tx))
        current, active, _ = self.keys
        signature = proof(current.active, current.epoch, message.encode(), active)
        if rng.random() < self.compact:
            return hybrid.compact_transaction(message.encode(), bytes.fromhex(signature))
        return envelope(payload, scheme=hybrid.SCHEME, signature=signature)


class Newcomer(Actor):
    """An account without a record. Most of its transactions carry its keys."""

    def __init__(self, seed: bytes):
        super().__init__(seed)
        self.keys = self.first_keys = record()
        self.id = hybrid.account_address(self.keys[0])

    def sign(self, payload: dict, rng) -> bytes:
        if rng.random() < 0.4:
            return super().sign(payload, rng)
        message = canonical_json_text(payload).encode()
        # The address belongs to the first keys, also after a rotation.
        current, active, _ = self.first_keys
        frame = proof(current.active, 0, message, active, "opening")
        return hybrid.OPENING_TAG + bytes.fromhex(frame) + current.opening_keys() + message


class History:
    def __init__(self, seed: int, root: Path, blocks: int):
        self.seed, self.root, self.blocks = seed, root, blocks
        self.rng = random.Random(seed)
        self.trace = []
        self.height = 0
        self.nanos = 0
        self.refused = self.reason = None
        self.decided = []

    # -- genesis --------------------------------------------------------

    def genesis(self) -> dict:
        rng = self.rng
        self.validators = [Actor(bytes([20 + i]) * 32) for i in range(rng.randint(1, 4))]
        self.founder = Actor(bytes.fromhex(FOUNDER.private_key))
        self.users = [Actor(bytes([60 + i]) * 32) for i in range(4)]
        self.actors = [self.founder, *self.validators, *self.users]
        mode = rng.choice(["manual", "manual", "auto_top_n", "hybrid"])
        power_mode = rng.choice(["equal", "requested", "stake_weighted"])
        if mode == "manual" and power_mode == "stake_weighted":
            power_mode = "requested"
        overrides = {
            "selection_mode": mode,
            "power_mode": power_mode,
            "rebalance_interval": rng.choice([1, 2, 3]),
            "activation_delay_epochs": rng.choice([0, 1]),
            "unbonding_period_days": rng.choice([0, 1, 2]),
            "max_validators": rng.choice([4, 5]),
            "duplicate_vote_slash_bps": rng.choice([1, 333, 500, 10000]),
            "max_new_power_bps": rng.choice([2000, 10000]),
            "max_active_set_churn": rng.choice([0, 1, 4]),
            "manual_override_enabled": rng.random() < 0.8,
        }
        self.accounts = rng.random() < 0.4
        # A separate source, so the other choices of a seed stay as they were.
        self.strict = self.accounts and random.Random(f"strict {self.seed}").random() < 0.5
        policy = STRICT_POLICY if self.strict else {"version": 1, **OPEN_POLICY}
        power = [10 if power_mode == "equal" else rng.choice([1, 3, 10]) for _ in self.validators]
        fees = rng.choice(["paid_metered", "paid_metered", "paid_metered", "free_metered"])
        blocks = rng.choice([1_200_000, 5_000_000, 10_000_000])
        options = {
            "chain_id": CHAIN_ID,
            "founder_private_key": self.founder.account.private_key,
            "validators": [
                {
                    "account_public_key": actor.id,
                    "validator_public_key_hex": actor.id,
                    "power": amount,
                }
                for actor, amount in zip(self.validators, power, strict=True)
            ],
            "validator_constructor_overrides": overrides,
            "registration_fee": 1000,
            "genesis_time": GENESIS_TIME,
            "fee_policy": {"tx_fee_mode": fees, "max_tx_chi": 1_000_000, "max_block_chi": blocks},
            **({"account_policy": policy} if self.accounts else {}),
        }
        if self.strict:
            self.strict_accounts(options)
        self.options = options
        genesis = cached_genesis(options, keep=not self.strict)
        if self.strict:
            self.list_users(genesis)
        # What the consensus node sends does not depend on the odd records.
        self.request = init_request(genesis)
        return self.odd_records(genesis)

    def strict_accounts(self, options: dict):
        """Members and founder have keys, three users are listed and one can never enroll."""
        for actor in (self.founder, *self.validators):
            actor.keys = record()
        self.actors += [Newcomer(bytes([80 + i]) * 32) for i in range(4)]
        for actor in self.actors:
            actor.compact = 0.95  # The other form is refused here.
        for actor, entry in zip(self.validators, options["validators"], strict=True):
            actor.consensus_key = ml_dsa_65.generate_keypair()[0].hex()
            entry["validator_public_key_hex"] = actor.consensus_key
            entry["validator_key_type"] = "ml_dsa_65"
        options["account_records"] = {
            actor.id: actor.keys[0].to_dict() for actor in (self.founder, *self.validators)
        }

    def list_users(self, genesis: dict):
        rows = {row["key"]: row["value"] for row in genesis["abci_genesis"]["genesis"]}
        rows["_accounts.policy"] = STRICT_POLICY | OPEN_POLICY
        rows |= {f"_accounts.legacy:{actor.id}": True for actor in self.users[:3]}
        seal(genesis, rows)

    def odd_records(self, genesis: dict) -> dict:
        """Sometimes start from system records a state patch could leave behind."""
        rng = self.rng
        if rng.random() < 0.65:
            return genesis
        rows = {row["key"]: row["value"] for row in genesis["abci_genesis"]["genesis"]}
        member = self.validators[0].id
        keys = [
            key
            for key in rows
            if key.startswith(("validators.", "governance.", "time_checkpoints.", "rewards."))
            and ".__" not in key
            and not key.startswith("validators.consensus_key")
        ]
        keys += [
            *["validators.last_rebalance_epoch", "time_checkpoints.queue_tail"] * 4,
            *[f"validators.missed_blocks:{member}", "time_checkpoints.job_heights:0"] * 4,
            *["governance.scheduled_patches:9:patch-0", "governance.protocol_changes:4:1"] * 4,
            *["governance.proposals:1:kind", "governance.patches:patch-0:status"] * 4,
            *["validators.config:rebalance_interval", "rewards.S:value"] * 4,
        ]
        odd = [*VALUES, None, "3", "active", ContractingDecimal("1.5"), ContractingDecimal("-2")]
        for key in rng.sample(keys, rng.randint(1, 3)):
            value = rng.choice(odd)
            if isinstance(value, (int, str, list, dict)):
                value = decode(json.dumps(wide(value)), vm_profile=VM_EXECUTION_MODE)
            rows[key] = value
            self.trace.append((0, key, "=", repr(rows[key])[:80]))
        seal(genesis, rows)
        return genesis

    # -- transactions ---------------------------------------------------

    def payload(self, actor, contract, function, kwargs, chi=None, nonce=None):
        rng = self.rng
        if nonce is None:
            nonce = self.nonces.setdefault(actor.id, 0)
            roll = rng.random()
            if roll < 0.03:
                nonce += rng.choice([1, 2, 5])
            elif roll < 0.05:
                nonce = max(0, nonce - 1)
            else:
                self.nonces[actor.id] = nonce + 1
        return {
            "chain_id": CHAIN_ID,
            "chi_supplied": chi or rng.choice([600, 3000, 20_000, 60_000, 60_000, 200_000]),
            "contract": contract,
            "function": function,
            "kwargs": wide(kwargs),
            "nonce": nonce,
            "sender": actor.id,
        }

    def tx(self, actor, contract, function, kwargs, chi=None):
        payload = self.payload(actor, contract, function, kwargs, chi)
        try:
            raw = actor.sign(payload, self.rng)
        except ValueError:
            return None
        self.trace.append((self.height, contract, function, repr(kwargs)[:200]))
        return raw

    def someone(self):
        return self.rng.choice(self.actors)

    def amount(self):
        return self.rng.choice(
            [1, 1, 5, 5, 100, 100, 1000, 0, -1, 10**12, {"__fixed__": "0.3"}, {"__fixed__": "12.5"}]
        )

    def transfer(self):
        to = self.rng.choice([self.someone().id, "dao", "bad:acct", "", "X" * 600, "plain"])
        return self.tx(self.someone(), "currency", "transfer", {"amount": self.amount(), "to": to})

    def allowance(self):
        rng, actor, other = self.rng, self.someone(), self.someone()
        if rng.random() < 0.5:
            to = rng.choice([other.id, "con_fuzz0", "con_fuzz1"])
            return self.tx(actor, "currency", "approve", {"amount": self.amount(), "to": to})
        return self.tx(
            actor,
            "currency",
            "transfer_from",
            {"amount": self.amount(), "to": actor.id, "main_account": other.id},
        )

    def permit(self):
        rng, owner, spender = self.rng, self.someone(), self.someone()
        contract = rng.choice(["currency", *self.tokens])
        amount, nonce = rng.choice([1, 50, 1000]), self.permits.get((contract, owner.id), 0)
        deadline = rng.choice(["2099-01-01 00:00:00", "2020-01-01 00:00:00", "2099-1-1 0:0:0"])
        context = rng.choice(["", "", "x402:order"])
        fields = [CHAIN_ID, contract, owner.id, spender.id, str(amount), deadline]
        fields += [str(nonce), context]
        digest = [hashlib.sha3_256(f"s:{field}".encode()).hexdigest() for field in fields]
        message = "xian-permit-v3:" + ":".join(digest)
        if owner.keys is None:
            signature = owner.account.sign_msg(message)
        else:
            current, active, _ = owner.keys
            signature = proof(
                current.active, current.epoch, message.encode(), active, "contract_proof"
            )
        if rng.random() < 0.1:
            signature = signature[:-2] + "00"
        if deadline.startswith("2099-01") and rng.random() < 0.9:
            self.permits[contract, owner.id] = nonce + 1
        kwargs = {
            "owner": owner.id,
            "spender": spender.id,
            "amount": amount,
            "deadline": deadline,
            "nonce": nonce,
            "signature": signature,
            "context": context,
        }
        return self.tx(spender, contract, "permit", kwargs, 200_000)

    def token(self):
        rng = self.rng
        if not self.tokens or rng.random() < 0.3:
            name = f"con_token{len(self.tokens)}"
            self.tokens.append(name)
            kwargs = {
                "token_contract": name,
                "token_name": rng.choice(["Tok", "Ünï", "Tok", ""]),
                "token_symbol": "TOK",
                "initial_supply": rng.choice([10**6, 7, {"__fixed__": "5.5"}, -1, 10**62]),
                "enable_permits": rng.random() < 0.6,
                "operator_address": rng.choice([None, self.someone().id, "governance", "Bad"]),
            }
            return self.tx(self.someone(), "token_factory", "create_token", kwargs, 900_000)
        name, actor = rng.choice(self.tokens), self.someone()
        function, kwargs = rng.choice(
            [
                ("transfer", {"amount": self.amount(), "to": self.someone().id}),
                ("approve", {"amount": self.amount(), "to": self.someone().id}),
                ("change_operator", {"new_operator": self.someone().id}),
                ("change_metadata", {"key": "token_name", "value": rng.choice(VALUES)}),
                ("balance_of", {"address": actor.id}),
            ]
        )
        return self.tx(actor, name, function, kwargs)

    def deploy(self):
        rng, name = self.rng, f"con_fuzz{self.rng.randint(0, 3)}"
        name = rng.choice([name, name, name, "con_Fuzz", "nope", "con_" + "z" * 300])
        kwargs = {
            "name": name,
            "code": rng.choice([LOGIC, LOGIC, LOGIC, *BROKEN, *UNLOADABLE[:3], *UNLOADABLE]),
        }
        if rng.random() < 0.3:
            kwargs["constructor_args"] = {"start": rng.choice([3, "x", 10**30])}
        if rng.random() < 0.3:
            kwargs["owner"] = rng.choice([self.someone().id, "", " x ", None])
        if rng.random() < 0.2:
            kwargs["developer"] = self.someone().id
        return self.tx(self.someone(), "submission", "submit_contract", kwargs, 900_000)

    def logic(self):
        rng, name = self.rng, f"con_fuzz{self.rng.randint(0, 3)}"
        key = rng.choice(["k", "ü", "a.b", "", "k" * 700, "x:y"])
        function, kwargs = rng.choice(
            [
                ("note", {"key": key, "value": rng.choice(VALUES)}),
                ("fail", {"key": key, "value": rng.choice(VALUES)}),
                ("emit", {"what": rng.choice(VALUES), "n": rng.choice([1, 2**70, "x"])}),
                ("clock", {}),
                ("odd", {"tag": rng.choice(TAGS), "value": rng.choice(VALUES)}),
                ("loop", {"n": rng.choice([3, 50, 5000])}),
                ("pull", {"amount": self.amount(), "to": self.someone().id}),
            ]
        )
        return self.tx(self.someone(), name, function, kwargs)

    def anything(self):
        """Any exported genesis function with plausible or odd arguments."""
        rng = self.rng
        contract, function, parameters = rng.choice(self.exports)
        kwargs = {}
        for name, annotation, optional in parameters:
            if optional and rng.random() < 0.6:
                continue
            kwargs[name] = self.argument(name, annotation)
        if rng.random() < 0.05:
            kwargs["surprise"] = 1
        return self.tx(self.someone(), contract, function, kwargs)

    def argument(self, name, annotation):
        rng = self.rng
        if rng.random() < 0.12:
            return rng.choice(VALUES)
        if annotation == "int":
            return rng.choice([0, 1, 2, 3, 5, 10, 100, -1, 2**63, 10**30])
        if annotation == "decimal":
            return self.amount()
        if annotation == "bool":
            return rng.random() < 0.5
        if annotation == "str":
            return rng.choice([self.someone().id, "manual", "x", "currency", "yes", ""])
        if annotation in ("dict", "list"):
            return rng.choice([{}, [], {"amount": 1}, [1, 2]])
        return rng.choice(VALUES)

    def staking(self):
        rng, actor = self.rng, self.someone()
        target = rng.choice([*self.validators, *self.users]).id
        amount = rng.choice([1, 10, 250, 5000, {"__fixed__": "0.7"}])
        function, kwargs = rng.choice(
            [
                ("register", {"requested_validator_power": rng.choice([1, 10, 50])}),
                ("register", {"commission_bps_value": 500, "moniker": "m"}),
                ("bond_self", {"amount": amount}),
                ("bond_self", {"amount": amount}),
                ("unbond_self", {"amount": amount}),
                ("delegate", {"validator": target, "amount": amount}),
                ("delegate", {"validator": target, "amount": amount}),
                ("undelegate", {"validator": target, "amount": amount}),
                ("claim_rewards", {"validator": target}),
                ("claim_unbond", {"unbond_id": rng.randint(0, 8)}),
                ("announce_leave", {}),
                ("leave", {}),
                ("unregister", {}),
                ("unjail", {}),
                ("rebalance", {}),
                ("update_profile", {"commission_bps_value": rng.choice([0, 10000, 20000])}),
                ("update_registration", {"requested_validator_power": rng.choice([1, 99])}),
            ]
        )
        if function in ("bond_self", "delegate", "register") and rng.random() < 0.9:
            self.extra.append(
                self.tx(actor, "currency", "approve", {"amount": 10**7, "to": "validators"}, 8000)
            )
        return self.tx(actor, "validators", function, kwargs, rng.choice([60_000, 200_000]))

    def policy_change(self):
        rng = self.rng
        choices = {
            "rebalance_interval": [1, 2, 7, 2**31, 2**63 - 1, 2**63, 10**40],
            "unbonding_period_days": [0, 1, 3, 30, 106750, 106751],
            "activation_delay_epochs": [0, 1, 2**63, 10**40],
            "selection_mode": ["manual", "auto_top_n", "hybrid"],
            "power_mode": ["equal", "requested", "stake_weighted"],
            "max_validators": [1, 4, 64],
            "min_self_bond": [0, 1, 5],
            "min_total_bond": [0, 5],
            "max_active_set_churn": [0, 1, 10**30],
            "duplicate_vote_slash_bps": [0, 1, 777, 10000],
            "duplicate_vote_jail": [True, False],
            "slash_destination": ["dao", "burn", "validators"],
            "max_new_power_bps": [0, 10000],
        }
        keys = rng.sample(sorted(choices), rng.randint(1, 3))
        return {key: rng.choice(choices[key]) for key in keys}

    def validator_vote(self):
        rng = self.rng
        target = rng.choice([*self.validators, *self.users]).id
        kind, arg = rng.choice(
            [
                ("update_policy", self.policy_change()),
                ("update_policy", self.policy_change()),
                ("add_member", target),
                ("add_member", target),
                ("remove_member", target),
                ("jail_member", {"member": target}),
                ("unjail_member", target),
                ("slash_member", {"member": target, "slash_bps": rng.choice([1, 3333, 10000])}),
                ("set_member_power", {"member": target, "power": rng.choice([1, 7, 10**12])}),
                ("chi_cost_change", rng.choice([1, 100, 1000, 2**63])),
                ("reward_change", [{"__fixed__": "0.7"}, 0, 0, {"__fixed__": "0.3"}]),
                ("reward_change", [{"__fixed__": "0.25"}] * 4),
                ("change_registration_fee", rng.choice([1, 100, {"__fixed__": "0.5"}])),
                ("dao_payout", {"contract_name": "currency", "amount": 5, "to": target}),
            ]
        )
        voter = rng.choice(self.validators)
        if rng.random() < 0.1:
            action = rng.choice(["pay", "cancel_payout"])
            return self.tx(voter, "dao", action, {"proposal_id": rng.randint(1, 20)})
        return self.tx(
            voter, "validators", "propose_vote", {"type_of_vote": kind, "arg": arg}, 400_000
        )

    def patch_proposal(self, bundle):
        rng = self.rng
        kwargs = {
            "patch_id": bundle.patch_id,
            "bundle_hash": bundle.bundle_hash if rng.random() < 0.97 else "00" * 32,
            "activation_height": bundle.activation_height,
            "emergency": rng.random() < 0.9,
        }
        voter = rng.choice(self.validators)
        return self.tx(voter, "governance", "propose_state_patch", kwargs, 400_000)

    def proposal(self):
        rng, voter = self.rng, self.rng.choice(self.validators)
        roll = rng.random()
        if roll < 0.35 and self.bundles:
            return self.patch_proposal(rng.choice(self.bundles))
        if roll < 0.55:
            from xian_vm_core import protocol_components

            components = {**protocol_components(1), "gas_schedule": "xvm-gas-next"}
            if rng.random() < 0.2:
                components["gas_schedule"] = rng.choice(["Bad name", "x" * 300, "ü"])
            kwargs = {
                "protocol": rng.choice([2, 2, 2, 3, 2**32, 2**64, 2**511]),
                "components": components,
                "activation_height": self.height
                + rng.choice([20, 25, 41, 45, 60, 2**63, 2**64, 2**511]),
                "emergency": rng.random() < 0.8,
            }
            return self.tx(voter, "governance", "propose_protocol_upgrade", kwargs, 400_000)
        if roll < 0.7:
            kwargs = {"protocol": rng.choice([2, 3, 2**511]), "emergency": rng.random() < 0.3}
            return self.tx(voter, "governance", "propose_protocol_cancel", kwargs, 400_000)
        target, function, kwargs = rng.choice(
            [
                ("currency", "change_metadata", {"key": "token_name", "value": rng.choice(VALUES)}),
                ("currency", "transfer", {"amount": 1, "to": voter.id}),
                ("con_fuzz0", "note", {"key": "gov", "value": rng.choice(VALUES)}),
                ("missing", "x", {}),
            ]
        )
        call = {"target_contract": target, "target_function": function, "kwargs": kwargs}
        return self.tx(voter, "governance", "propose_contract_call", call, 400_000)

    def enroll(self):
        actor = self.rng.choice(self.users)
        if not self.accounts or actor.keys is not None:
            return self.transfer()
        from nacl.signing import SigningKey

        keys = record()
        old = SigningKey(bytes.fromhex(actor.account.private_key))
        nonce = self.nonces.setdefault(actor.id, 0)
        self.nonces[actor.id] = nonce + 1
        actor.pending = keys
        self.trace.append((self.height, "_accounts", "enroll", actor.id[:8]))
        return transition(actor.id, nonce, "enroll", keys, old)

    def rotate(self):
        enrolled = [actor for actor in self.actors if actor.keys is not None]
        if not enrolled:
            return self.enroll()
        actor = self.rng.choice(enrolled)
        keys = record(actor.keys[0].epoch + 1)
        nonce = self.nonces.setdefault(actor.id, 0)
        self.nonces[actor.id] = nonce + 1
        actor.pending = keys
        return transition(actor.id, nonce, "recover", keys, actor.keys)

    def malformed(self):
        """Bytes near a valid transaction: a flip, a cut or another spelling."""
        rng = self.rng
        actor = self.someone()
        payload = self.payload(actor, "currency", "transfer", {"amount": 1, "to": "dao"})
        valid = actor.sign(payload, rng)
        roll = rng.randrange(9)
        if roll == 0:
            index = rng.randrange(len(valid))
            return valid[:index] + bytes([rng.randrange(256)]) + valid[index + 1 :]
        if roll == 1:
            return valid[: rng.randrange(len(valid))]
        if roll == 2:
            return valid.upper()
        if roll == 3:
            return bytes(rng.randrange(256) for _ in range(rng.randrange(40)))
        if roll == 4:
            return valid + rng.choice([b"\n", b" ", b"00"])
        document = {"metadata": {"signature": "00" * 64}, "payload": payload}
        if roll == 5:
            changed = {**payload, rng.choice(sorted(payload)): rng.choice(VALUES)}
            try:
                return actor.sign(changed, rng)
            except ValueError:
                document["payload"] = changed
        elif roll == 6:
            document["payload"] = {
                key: value for key, value in payload.items() if key != rng.choice(sorted(payload))
            }
        elif roll == 7:
            document["metadata"] = rng.choice([{}, {"signature": 5}, None, {"a": 1}])
        else:
            return json.dumps(document).encode().hex().encode()
        return json.dumps(document, separators=(",", ":"), sort_keys=True).encode().hex().encode()

    def votes(self) -> list:
        """Validators vote on the newest proposals of both contracts."""
        rng, txs = self.rng, []
        for contract, count in self.proposals.items():
            for proposal in range(max(1, count - 2), count + 1):
                for voter in self.validators:
                    if (contract, proposal, voter.id) in self.voted or rng.random() < 0.3:
                        continue
                    self.voted.add((contract, proposal, voter.id))
                    yes = rng.random() < 0.92
                    kwargs = {"proposal_id": proposal}
                    if contract == "governance":
                        kwargs["support"] = yes
                    else:
                        kwargs["vote"] = "yes" if yes else "no"
                    txs.append(self.tx(voter, contract, "vote", kwargs, 600_000))
        return txs

    def funding(self) -> list:
        """The founder pays everyone and submits what later blocks call. On a
        strict chain the last new account starts without money."""
        paid = self.actors[1:-1] if self.strict else self.actors[1:]
        self.tokens.append("con_token0")
        token = {
            "token_contract": "con_token0",
            "token_name": "Token",
            "token_symbol": "TOK",
            "initial_supply": 10**6,
            "enable_permits": True,
        }
        calls = [
            *[("currency", "transfer", {"amount": 10**6, "to": a.id}) for a in paid],
            ("token_factory", "create_token", token),
            ("submission", "submit_contract", {"name": "con_fuzz0", "code": LOGIC}),
        ]
        return [self.tx(self.founder, *call, 900_000) for call in calls]

    def transactions(self) -> list[bytes]:
        rng = self.rng
        self.extra = []
        kinds = [
            (6, self.transfer),
            (3, self.allowance),
            (3, self.permit),
            (4, self.token),
            (3, self.deploy),
            (6, self.logic),
            (6, self.anything),
            (8, self.staking),
            (3, self.validator_vote),
            (3, self.proposal),
            (2, self.enroll),
            (1, self.rotate),
            (3, self.malformed),
        ]
        weights, makers = zip(*kinds, strict=True)
        txs = self.votes() if self.height > 1 else self.funding()
        if self.height == 2:  # in time for the first activation height
            txs += [self.patch_proposal(item) for item in self.bundles if rng.random() < 0.8]
        for maker in rng.choices(makers, weights, k=rng.choice([0, 1, 3, 6, 10])):
            tx = maker()
            txs += self.extra + [tx]
            self.extra = []
        txs = [tx for tx in txs if tx is not None]
        if txs and rng.random() < 0.1:
            txs.append(rng.choice(txs))
        if self.height > 1 and rng.random() < 0.15:
            rng.shuffle(txs)
        return txs

    # -- state patches --------------------------------------------------

    def patches(self, homes):
        rng = self.rng
        # Patches, evidence and an epoch change often meet in this block.
        self.meeting = rng.randint(8, max(9, self.blocks - 2))
        member = self.validators[0].id
        consensus_key = self.validators[0].consensus_key
        address = hashlib.sha256(bytes.fromhex(consensus_key)).hexdigest()[:40]
        changes = [
            ("validators.config:unbonding_period_days", [0, 1, 45, 106750]),
            ("validators.config:rebalance_interval", [1, 5, 0, -2, "3", " 4 ", "x", True, 2**70]),
            ("validators.config:selection_mode", ["manual", "auto_top_n", None]),
            ("__fee_policy", [
                {"tx_fee_mode": "free_metered", "max_tx_chi": 1_000_000, "max_block_chi": 2_000_000},
                {"tx_fee_mode": "paid_metered", "max_tx_chi": 950_000, "max_block_chi": 5_000_000},
            ]),
            ("chi_cost.S:value", [1, 500, 700]),
            ("currency.balances:" + self.users[0].id, [5, {"__fixed__": "9.25"}, None, "x", True]),
            ("con_fuzz0.__source__", [LOGIC.replace("/ 3", "/ 7")]),
            ("con_new.__source__", [LOGIC]),
            ("con_fuzz1.notes:k", VALUES),
            ("validators.powers:" + self.validators[0].id, [1, 10, {"__fixed__": "2.7"}, "3"]),
            ("validators.active_validators", [[self.validators[0].id], [], "x", None]),
            ("rewards.S:value", [[1, 0, 0, 0], "x"]),
            ("governance.metadata:emergency_patch_delay_blocks", [1]),
            ("foundation.owner", ["", 5, "bad:acct"]),
            ("validators.config:activation_delay_epochs", [0, "x", -1]),
            ("validators.config:power_mode", ["equal", "stake_weighted", 5]),
            ("validators.last_rebalance_epoch", [None, 0, "x", 2**70]),
            ("validators.consensus_keys:" + address, [None, 5, "x", self.users[0].id]),
            ("validators.jailed:" + member, [True, False, "x"]),
            ("validators.total_shares:" + member, [0, "x", 10**60]),
            ("validator_penalties.pending_head", [None, 1, 7, "x"]),
            ("validator_penalties.time_anchor_head", [None]),
            ("time_checkpoints.job_heights:1", [None, 1, 2**62]),
        ]  # fmt: skip
        opened = STRICT_POLICY | OPEN_POLICY
        closed = opened | {"enrollment_open": False}
        documents = []
        for index in range(rng.randint(2, 5)):
            picked = rng.sample(changes, rng.randint(1, 3))
            if self.strict and rng.random() < 0.5:
                policies = [closed, closed, closed, closed, opened, STRICT_POLICY]
                picked = [("_accounts.policy", policies), *picked[: rng.randint(0, 1)]]
            documents.append(
                {
                    "version": 1,
                    "patch_id": f"patch-{index}",
                    "activation_height": rng.choice(
                        [self.meeting, rng.randint(8, max(9, self.blocks - 2))]
                    ),
                    "summary": rng.choice(["", "Größe 🧪"]),
                    "changes": [
                        {"key": key, "value": wide(rng.choice(values)), "comment": "c"}
                        for key, values in picked
                    ],
                }
            )
        for home in homes:
            directory = home / "config/state-patches"
            directory.mkdir(parents=True)
            for index, document in enumerate(documents):
                (directory / f"{index}.json").write_text(json.dumps(document))
        manager = StatePatchManager(None, chain_id=CHAIN_ID)
        manager.load_patches(homes[0] / "config/state-patches")
        self.bundles = list(manager.local_bundles.values())

    # -- blocks ---------------------------------------------------------

    def evidence(self) -> list[Misbehavior]:
        rng = self.rng
        chance = 0.8 if self.height in (self.meeting - 1, self.meeting) else 0.25
        if self.height < 3 or rng.random() >= chance:
            return []
        entries = []
        for _ in range(rng.randint(1, 3)):
            actor = rng.choice([*self.validators, *self.users])
            height = rng.choice([1, self.height - 1, self.height - 2, self.height, 0, -1])
            nanos = self.times.get(height, self.nanos + SECOND)
            entry = Misbehavior(
                type=rng.choice([1, 1, 1, 1, 0, 2]),
                height=height,
                total_voting_power=rng.choice([10, 40, -1, 2**63 - 1]),
                time=Timestamp(seconds=nanos // SECOND, nanos=nanos % SECOND),
            )
            if rng.random() < 0.05:
                entry.ClearField("time")
            address = hashlib.sha256(bytes.fromhex(actor.consensus_key)).digest()[:20]
            entry.validator.address = rng.choice([address] * 8 + [b"", address[:5], b"x" * 20])
            entry.validator.power = 10
            entries.append(entry)
        if rng.random() < 0.3:
            entries.append(entries[0])
        return entries

    def block(self, txs, misbehavior, nanos):
        return {
            "txs": txs,
            "misbehavior": misbehavior,
            "height": self.height,
            "time": Timestamp(seconds=nanos // SECOND, nanos=nanos % SECOND),
            "hash": hashlib.sha256(f"{self.seed}-{self.height}".encode()).digest(),
            "proposer_address": self.rng.choice([b"", b"p" * 20]),
        }

    async def same(self, label, *, read=False, **fields):
        replies = await asyncio.gather(
            *[(app.read if read else app.call)(**fields) for app in self.apps]
        )
        if replies == [None, None] and await self.protocol_stop():
            return None
        if replies[0] != replies[1] or replies[0] is None:
            if all(reply is None or reply.HasField("error") for reply in replies):
                self.reason = [str(reply)[:300] for reply in replies]
                return None  # Both refuse; the reasons are not consensus.
            raise Difference(f"{label} at height {self.height}\n" + describe(replies))
        return replies[0]

    async def noise(self):
        """Reads racing a state change. Any committed height may answer them;
        the later replies and rows show that they changed nothing."""
        actor = self.someone()
        data = canonical_json_text(
            {
                "sender": actor.id,
                "contract": "currency",
                "function": "transfer",
                "kwargs": {"amount": 1, "to": "noise"},
            }
        ).encode()
        queries = [
            RequestQuery(path="/simulate_tx", data=data),
            RequestQuery(path=f"/get/currency.balances:{actor.id}"),
            RequestQuery(path="/keys/validators./limit=50"),
            RequestQuery(path=f"/get_next_nonce/{actor.id}"),
        ]
        reads = [app.read(query=query) for app in self.apps for query in queries]
        for reply in await asyncio.gather(*reads):
            if reply is None or not reply.HasField("query"):
                raise Difference(f"a read failed during height {self.height}: {reply}")

    async def racing(self, label, **fields):
        """``same``, sometimes while other connections read."""
        if self.rng.random() < 0.75:
            return await self.same(label, **fields)
        noise = asyncio.create_task(self.noise())
        try:
            reply = await self.same(label, **fields)
        finally:
            [failed] = await asyncio.gather(noise, return_exceptions=True)
        if reply is not None and failed is not None:
            # A commit that activates a missing protocol ends both processes.
            try:
                stopped = await self.protocol_stop()
            except TimeoutError:
                stopped = False
            if not stopped:
                raise failed
        return reply

    async def protocol_stop(self):
        """Both processes ended because the chain runs a protocol they lack."""
        codes = [await asyncio.wait_for(app.process.wait(), 30) for app in self.apps]
        self.reason = "protocol stop"
        return codes == [PROTOCOL_STOP_EXIT_CODE] * 2

    async def get(self, key):
        reply = await self.same(f"/get/{key}", read=True, query=RequestQuery(path=f"/get/{key}"))
        return reply.query

    async def restart(self):
        for app in self.apps:
            if self.rng.random() < 0.6:
                await app.kill()
                await app.start()

    async def exchange_state(self):
        """Both export the same file, and each goes on from the other's export."""
        for app in self.apps:
            await app.kill()
        files = [
            export_state(output_dir=app.home, storage_home=app.home / "xian") for app in self.apps
        ]
        if files[0].read_bytes() != files[1].read_bytes():
            raise Difference(f"exported states differ at height {self.height}")
        for app, source in zip(self.apps, reversed(files), strict=True):
            before = app.rows()
            import_state(exported_state=load_exported_state(source), storage_home=app.home / "xian")
            # An export names the state, not the consensus block that led to it.
            with Driver(storage_home=app.home / "xian") as driver:
                key = Constants.LATEST_BLOCK_KEY
                marker = driver.value_from_disk(key)
                driver.apply_writes({key: {**marker, "consensus_block_id": self.block_id.hex()}})
                driver.commit()
            after = app.rows()
            if before != after:
                lost = sorted(
                    k for k in before.keys() | after.keys() if before.get(k) != after.get(k)
                )
                raise Difference(
                    f"{app.name} rows change by an import: "
                    f"{[(k, before.get(k), after.get(k)) for k in lost[:5]]}"
                )
        for app in self.apps:
            await app.start()

    async def queries(self):
        rng, actor = self.rng, self.someone()
        paths = [
            f"/get_next_nonce/{actor.id}",
            "/validators_active",
            "/validators_policy",
            "/validators_candidates",
            f"/validators_validator/{actor.id}",
            f"/validators_pending_unbonds/{actor.id}",
            f"/validators_pending_unbonds_page/{actor.id}/limit={rng.choice(['2', '-1', 'x', '٣'])}",
            "/validators_open_votes",
            "/validators_open_votes_page/limit=2",
            f"/validators_vote/{rng.choice(['1', '2', '0', '-1', 'x', '１'])}",
            "/validators_vote_records/1",
            "/evidence_policy",
            "/retention_policy",
            "/protocol_status",
            "/execution_schedule",
            "/state_patch_bundles",
            f"/scheduled_state_patches/{self.height + rng.randint(-2, 3)}",
            "/contracts/limit=5/sort=name/order=asc",
            "/contracts_page/limit=3/after=con_fuzz0",
            f"/keys/{rng.choice(['currency.', 'validators.', '', 'ü', '%63urrency'])}/limit=5",
            f"/contract_info/{rng.choice(['currency', 'con_fuzz0', 'x'])}",
            f"/contract_methods/{rng.choice(['governance', 'con_fuzz0'])}",
            f"/get/con_fuzz0.notes:{rng.choice(['k', 'now', 'dice', 'ü', 'block', 'x:y'])}",
            "/get/currency.balances%3Adao",
            "/get/__latest_block",
            "//get/currency.balances:dao",
            "/",
            "",
            "/nope/x",
            "/matrict",
        ]
        for path in rng.sample(paths, 4):
            if path in ("/state_patch_bundles",) or path.startswith("/scheduled_state"):
                continue  # Each names its own local file path.
            await self.same(path, read=True, query=RequestQuery(path=path))

    async def simulate(self, txs):
        """The same call simulated by both applications (chi, writes, result)."""
        for raw in self.rng.sample(txs, min(2, len(txs))):
            try:
                signed = signed_call(raw)
                payload = {key: signed[key] for key in ("sender", "contract", "function", "kwargs")}
            except (ValueError, KeyError, TypeError):
                continue
            data = json.dumps(payload).encode()
            await self.same(
                "simulate", read=True, query=RequestQuery(path="/simulate_tx", data=data)
            )

    async def exact_supply(self, txs):
        """Supply the first call with exactly the chi its simulation used."""
        try:
            payload = signed_call(txs[0])
            actor = next(actor for actor in self.actors if actor.id == payload["sender"])
        except (IndexError, KeyError, StopIteration, TypeError, ValueError):
            return None
        call = {
            key: payload.get(key) for key in ("sender", "contract", "function", "kwargs", "nonce")
        }
        query = RequestQuery(path="/simulate_tx", data=json.dumps(call).encode())
        reply = (await self.same("estimate", read=True, query=query)).query
        if reply.code != 0 or json.loads(reply.value)["status"] != 0:
            return None
        payload["chi_supplied"] = json.loads(reply.value)["chi_used"]
        try:
            txs[0] = actor.sign(payload, self.rng)
        except ValueError:
            return None  # Another field was made unsignable on purpose.
        return txs[0], payload["chi_supplied"], f"{payload['contract']}.{payload['function']}"

    def compare_supply(self, exact, txs, results):
        if exact is None or not txs or txs[0] != exact[0]:
            return
        used = json.loads(results[0].data).get("chi_used")
        verdict = (
            "exact"
            if (results[0].code, used) == (0, exact[1])
            else (
                f"supplied {exact[1]}, {results[0].code} used {used} at {self.height}: "
                f"{results[0].data[:300]} {self.nanos}"
            )
        )
        self.outcomes[f"estimate {exact[2]}", verdict] += 1

    async def step(self):
        """One height. False when both applications refuse to go on."""
        rng = self.rng
        self.height += 1
        txs = self.transactions()
        exact = await self.exact_supply(txs) if rng.random() < 0.5 else None
        for tx in txs[:6]:
            await self.same("check_tx", check_tx=RequestCheckTx(tx=tx, type=rng.choice([0, 1])))
        await self.simulate(txs)
        step = rng.choice([1, SECOND, SECOND, SECOND, 3 * SECOND + 7, 3600 * SECOND, self.leap])
        nanos = self.nanos + step
        candidates = list(txs)
        prepared = await self.same(
            "prepare_proposal",
            prepare_proposal=RequestPrepareProposal(
                txs=candidates,
                hold=rng.choice([[], [rng.random() < 0.3 for _ in candidates]]),
                max_tx_bytes=rng.choice([8 << 20, 8 << 20, 4000, 0]),
                height=self.height,
            ),
        )
        if prepared is not None and self.height > 1 and rng.random() < 0.55:
            txs = list(prepared.prepare_proposal.txs)
        misbehavior = self.evidence()
        fields = self.block(txs, misbehavior, nanos)
        verdict = await self.same(
            "process_proposal", process_proposal=RequestProcessProposal(**fields)
        )
        if prepared is not None and txs == list(prepared.prepare_proposal.txs):
            if verdict.process_proposal.status != ResponseProcessProposal.ACCEPT:
                raise Difference(f"a prepared proposal is rejected at height {self.height}")
        for bad in rng.sample([0, -1, -SECOND], 1):
            stale = self.block([], [], max(0, self.nanos + bad))
            await self.same("stale proposal", process_proposal=RequestProcessProposal(**stale))
        decided = wire.FinalizeBlock(parent=self.parent, block=RequestFinalizeBlock(**fields))
        result = await self.racing("finalize", finalize_block=decided)
        if result is None:
            self.refused = decided
            return False
        if rng.random() < 0.15:
            await self.queries()
        if rng.random() < 0.12:
            await self.restart_uncommitted(decided, result)
        checkpoint = wire.Checkpoint(height=self.height, app_hash=result.finalize_block.app_hash)
        self.compare_supply(exact, txs, result.finalize_block.tx_results)
        commit = wire.CommitBlock(checkpoint=checkpoint, block_id=fields["hash"])
        committed = await self.racing("commit", commit_block=commit)
        if committed is None:
            self.refused = commit
            return False
        self.parent, self.nanos, self.times[self.height] = checkpoint, nanos, nanos
        self.block_id = commit.block_id
        self.decided.append((decided, result.finalize_block))
        if rng.random() < 0.12:
            await self.restart()
        if rng.random() < 0.05:
            await self.exchange_state()
        if rng.random() < 0.2:
            await self.same("commit again", commit_block=commit)
        await self.same("info", info=RequestInfo())
        await self.observe(txs, result.finalize_block.tx_results)
        if rng.random() < 0.5:
            await self.queries()
        return True

    async def restart_uncommitted(self, decided, result):
        """Lose the finalized block in one or both processes, then decide it again."""
        for app in self.rng.sample(self.apps, self.rng.randint(1, 2)):
            await app.kill()
            await app.start()
            reply = await app.call(finalize_block=decided)
            if reply != result:
                raise Difference(
                    f"{app.name} replays height {self.height} differently\n"
                    + describe([result, reply])
                )

    async def observe(self, txs, results):
        for raw, result in zip(txs, results, strict=True):
            self.outcomes[outcome(raw, result)] += 1
        for actor in self.actors:
            reply = await self.apps[0].read(query=RequestQuery(path=f"/get_next_nonce/{actor.id}"))
            self.nonces[actor.id] = int(reply.query.value or 0)
            pending = getattr(actor, "pending", None)
            if pending is not None:
                stored = await self.get(f"_accounts.records:{actor.id}")
                if stored.info == "dict":
                    epoch = json.loads(stored.value).get("epoch")
                    if epoch == pending[0].epoch:
                        actor.keys = pending
                actor.pending = None
        for contract, key in (("governance", "proposal_count"), ("validators", "total_votes")):
            stored = await self.get(f"{contract}.{key}")
            self.proposals[contract] = int(stored.value) if stored.info == "int" else 0

    async def run(self):
        genesis = self.genesis()
        self.apps = pair_of_applications(self.root, genesis)
        self.patches([app.home for app in self.apps])
        self.exports = genesis_exports(genesis)
        self.nonces, self.permits, self.tokens = {}, {}, []
        self.proposals, self.voted = {}, set()
        self.outcomes = Counter()
        self.times = {}
        self.leap = self.rng.choice([SECOND, SECOND, DAY // 3, DAY, 9 * DAY])
        try:
            request = self.request
            if not await self.both_started(request):
                return
            reply = await self.same("init_chain", init_chain=request)
            if reply is None:
                self.compare_rows()
                return
            await self.same("init_chain again", init_chain=request)
            self.initial_rows = self.apps[0].rows()
            self.nanos = request.time.ToNanoseconds()
            self.parent = wire.Checkpoint(height=0, app_hash=reply.init_chain.app_hash)
            try:
                while self.height < self.blocks and await self.step():
                    pass
            except ProtocolStop:
                self.reason = "protocol stop"
                codes = []
                for app in self.apps:
                    try:
                        await app.kill()
                        await app.start()
                    except ProtocolStop:
                        codes.append(PROTOCOL_STOP_EXIT_CODE)
                if len(codes) != 2:
                    raise Difference("only one application stops for the next protocol") from None
                self.refused = "restart"
            if self.refused is None:
                await asyncio.gather(*[app.finish() for app in self.apps])
            else:
                await self.refuse_again()
            self.compare_rows()
            self.compare_receipts()
        finally:
            for app in self.apps:
                await app.kill()
                app.log.close()

    async def both_started(self, request) -> bool:
        """Python refuses a bad genesis when it starts, native at InitChain."""
        started = await asyncio.gather(*[app.start() for app in self.apps], return_exceptions=True)
        failed = [error for error in started if error is not None]
        if not failed:
            return True
        for app, error in zip(self.apps, started, strict=True):
            reply = None if error else await app.call(init_chain=request)
            if reply is not None and not reply.HasField("error"):
                raise Difference(f"{app.name} accepts the genesis: {failed[0]}") from failed[0]
        self.refused, self.reason = "start", str(failed[0])
        return False

    async def refuse_again(self):
        """A request both refuse leaves both at the parent, also after a restart."""
        for app in self.apps:
            await app.kill()
        if self.reason != "protocol stop":
            for app in self.apps:
                await app.start()
            await self.same("info after a refusal", info=RequestInfo())
            await asyncio.gather(*[app.finish() for app in self.apps])

    def compare_receipts(self):
        """The receipts of the transactions and of the blocks name every change
        of the state, with its last value. The index knows nothing else."""
        reported = {}
        for _, result in self.decided:
            receipts = [json.loads(tx.data) for tx in result.tx_results]
            for event in result.events:
                receipts += [json.loads(item.value) for item in event.attributes]
            for receipt in receipts:
                for write in receipt.get("state", ()):
                    reported[write["key"]] = write["value"]
        before, after = self.initial_rows, self.apps[0].rows()
        for raw in before.keys() | after.keys():
            key = raw.decode()
            if before.get(raw) == after.get(raw) or key.startswith(("__n.", "__latest_block")):
                continue
            stored = normalize_for_abci_json(decode(after.get(raw, b"null").decode()))
            if key not in reported or reported[key] != stored:
                raise Difference(
                    f"no receipt has the last value of {key}: "
                    f"{str(stored)[:300]} != {str(reported.get(key, 'nothing'))[:300]}"
                )

    def compare_rows(self):
        python, native = [app.rows() for app in self.apps]
        keys = [key for key in python.keys() | native.keys() if python.get(key) != native.get(key)]
        if keys:
            lines = [f"{key!r}: {python.get(key)!r} != {native.get(key)!r}" for key in keys[:10]]
            raise Difference("stored rows differ\n" + "\n".join(lines))


def pair_of_applications(root: Path, genesis: dict) -> list[Application]:
    """The Python application and the native replica, each with a home for this genesis."""
    constants = node_constants(root / "p", genesis)
    python, native = constants.NODE_HOME, root / "n"
    config = python / "config/xian.toml"
    config.write_text(config.read_text().replace("metrics_enabled = true", ""))
    subprocess.run([BINARY, "init", constants.GENESIS, native], env=NATIVE_ENV, check=True)
    command = [sys.executable, "-m", "xian.xian_abci", "--malachite-home", python]
    return [
        Application(
            "python",
            [*command, "--socket", root / "p.sock"],
            python,
            root / "p.sock",
            {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        ),
        Application(
            "native", [BINARY, "serve", native], native, native / "replay.sock", NATIVE_ENV
        ),
    ]


def describe(replies) -> str:
    lines = []
    for name, reply in zip(("python", "native"), replies, strict=True):
        lines.append(f"--- {name}: {str(reply)[:3000]}")
    if all(reply is not None and reply.HasField("finalize_block") for reply in replies):
        first, second = (reply.finalize_block for reply in replies)
        for index, pair in enumerate(zip(first.tx_results, second.tx_results, strict=False)):
            if pair[0] != pair[1]:
                lines.append(f"--- tx {index}: {pair[0]!s:.3000}\n!= {pair[1]!s:.3000}")
    return "\n".join(lines)


def signed_call(raw: bytes) -> dict:
    """The payload of any wire form. Anything else raises like the parsers."""
    for tag, keys in ((hybrid.COMPACT_TAG, 0), (hybrid.OPENING_TAG, hybrid.OPENING_KEY_BYTES)):
        if raw.startswith(tag):
            return json.loads(raw[len(tag) + hybrid.AUTH_BYTES + keys :])
    return json.loads(bytes.fromhex(raw.decode()))["payload"]


def outcome(raw: bytes, result) -> tuple[str, str]:
    """The called function and the first words of its result."""
    try:
        if raw.startswith(hybrid.COMPACT_TAG):
            call = "compact"
        elif raw.startswith(hybrid.OPENING_TAG):
            call = "opening"
        else:
            payload = signed_call(raw)
            call = f"{payload['contract']}.{payload['function']}"
    except (ValueError, KeyError, TypeError):
        return "malformed", "refused"
    if result.code == 0:
        return call, "ok"
    data = json.loads(result.data)
    return call, str(data.get("result", data.get("error")))[:90]


def cached_genesis(options: dict, *, keep: bool = True) -> dict:
    if not GENESIS_CACHE or not keep:  # new keys make another genesis each time
        return build_local_network_genesis(**options)
    digest = hashlib.sha256(json.dumps(options, sort_keys=True).encode()).hexdigest()[:24]
    path = Path(GENESIS_CACHE) / f"xian-fuzz-genesis-{digest}.pickle"
    if not path.exists():
        path.write_bytes(pickle.dumps(build_local_network_genesis(**options)))
    return pickle.loads(path.read_bytes())


def seal(genesis: dict, rows: dict):
    """Put these records in the genesis, with the hash they have."""
    block = genesis["abci_genesis"]
    block["genesis"] = [{"key": key, "value": value} for key, value in sorted(rows.items())]
    root = merkle_root_from_items(exported_state_items(block))
    genesis["app_hash"] = block["hash"] = root.hex()


def genesis_exports(genesis: dict) -> list:
    exports = []
    for row in genesis["abci_genesis"]["genesis"]:
        contract, _, variable = row["key"].partition(".")
        if variable != "__xian_ir_v1__":
            continue
        for function in json.loads(row["value"])["functions"]:
            if function.get("visibility") != "export":
                continue
            parameters = [
                (item["name"], item.get("annotation"), item.get("default") is not None)
                for item in function["parameters"]
            ]
            exports.append((contract, function["name"], parameters))
    assert exports
    return exports


async def run(seed: int, blocks: int = 30, *, keep: Path | None = None) -> SimpleNamespace:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="xf-") as directory:
        history = History(seed, Path(directory), blocks)
        started = time.perf_counter()
        try:
            await asyncio.wait_for(history.run(), 600)
        except BaseException as error:
            error.add_note(f"seed {seed}, height {history.height}, last calls:")
            for call in history.trace[-25:]:
                error.add_note(f"  {call}")
            for log in Path(directory).glob("*.log"):
                error.add_note(f"{log.name}: {log.read_text(errors='replace')[-1500:]}")
            raise
        return SimpleNamespace(
            height=history.height,
            outcomes=history.outcomes,
            refused=history.reason,
            odd=[entry[1:] for entry in history.trace if entry[0] == 0],
            seconds=time.perf_counter() - started,
        )


def main(first: int, last: int, blocks: int = 30) -> int:
    failures, outcomes = 0, Counter()
    for seed in range(first, last):
        try:
            done = asyncio.run(run(seed, blocks))
        except Exception as error:  # noqa: BLE001 - report the seed and go on
            failures += 1
            notes = "\n".join(getattr(error, "__notes__", []))
            print(f"seed {seed} FAILED {type(error).__name__}: {error}\n{notes}", flush=True)
        else:
            outcomes += done.outcomes
            passed = sum(n for (_, reason), n in done.outcomes.items() if reason == "ok")
            print(
                f"seed {seed} height {done.height} ok {passed} of {done.outcomes.total()}"
                f"{f' refused {done.refused} {done.odd}' if done.refused else ''} {done.seconds:.1f}s",
                flush=True,
            )
    for (call, reason), count in sorted(outcomes.items()):
        print(f"{count:6} {call}: {reason}")
    return failures


if __name__ == "__main__":
    raise SystemExit(min(1, main(*map(int, sys.argv[1:]))))

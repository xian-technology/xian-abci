"""Validator suites for Xian genesis and the native application protocol."""

import base64
import hashlib
from enum import Enum
from functools import lru_cache

from nacl.bindings import (
    crypto_core_ed25519_add,
    crypto_core_ed25519_is_valid_point,
    crypto_scalarmult_ed25519_noclamp,
)
from nacl.exceptions import RuntimeError as SodiumRuntimeError
from xian_runtime_types.encoding import decode_wire_numbers

from abci.malachite.v1.types_pb2 import PublicKey
from xian.formatting import vk_is_formatted

CONSENSUS_VALIDATORS_KEY = "validators.__consensus__"
SUITE_KEY = "validators.consensus_key_type"
PUBLIC_KEY_PREFIX = "validators.consensus_public_keys:"
ADDRESS_PREFIX = "validators.consensus_keys:"
MAX_MEMBERS = 64  # The validator contract's MAX_VALIDATOR_ACCOUNTS.
MAX_MALACHITE_VALIDATORS = 256  # The native Ed25519 validator set limit.
MAX_TOTAL_VOTING_POWER = (2**63 - 1) // 8
_ED25519_IDENTITY = b"\x01" + bytes(31)
_ED25519_SUBGROUP_ORDER_MINUS_ONE = (2**252 + 27742317777372353535851937790883648492).to_bytes(
    32, "little"
)


@lru_cache(maxsize=MAX_MALACHITE_VALIDATORS)
def is_malachite_ed25519_key(raw: bytes) -> bool:
    """Match the native validator parser's canonical prime-order check."""
    if not crypto_core_ed25519_is_valid_point(raw):
        return False
    # Older libsodium releases can accept mixed-order points above. Check
    # [L-1]P + P explicitly as described in libsodium's point arithmetic guide.
    try:
        inverse = crypto_scalarmult_ed25519_noclamp(_ED25519_SUBGROUP_ORDER_MINUS_ONE, raw)
        return crypto_core_ed25519_add(inverse, raw) == _ED25519_IDENTITY
    except SodiumRuntimeError:
        return False


def consensus_address(raw: bytes) -> bytes:
    return hashlib.sha256(raw).digest()[:20]


class ValidatorSuite(Enum):
    ED25519 = ("ed25519", "ed25519", 32)
    ML_DSA_65 = ("ml_dsa_65", "mldsa65", 1952)

    def __init__(self, key_type, proto_name, size):
        self.key_type = key_type
        self.proto_name = proto_name
        self.size = size

    @classmethod
    def from_name(cls, name):
        for suite in cls:
            if name == suite.key_type:
                return suite
        raise ValueError("unsupported validator key type")

    @classmethod
    def from_genesis(cls, genesis):
        params = genesis.get("consensus_params", {}).get("validator", {})
        names = params.get("pub_key_types", ["ed25519"])
        if not isinstance(names, list) or len(names) != 1:
            raise ValueError("genesis must allow exactly one validator key type")
        return cls.from_name(names[0])

    @classmethod
    def from_json_key(cls, key):
        for suite in cls:
            if isinstance(key, dict) and key.get("type") == suite.key_type:
                return suite
        raise ValueError("unsupported validator public key type")

    def decode_hex(self, value) -> bytes:
        if not isinstance(value, str) or len(value) != 2 * self.size:
            raise ValueError("invalid validator public key length")
        raw = bytes.fromhex(value)
        if value != raw.hex():
            raise ValueError("validator public key must be canonical lowercase hex")
        return raw

    def json_key(self, raw: bytes) -> dict:
        return {"type": self.key_type, "value": base64.b64encode(raw).decode("ascii")}

    def decode_json(self, key: dict) -> bytes:
        if not isinstance(key, dict) or key.get("type") != self.key_type:
            raise ValueError("validator public key type disagrees with genesis")
        raw = base64.b64decode(key.get("value", ""), validate=True)
        if len(raw) != self.size:
            raise ValueError("invalid validator public key length")
        return raw

    def proto_key(self, raw: bytes) -> PublicKey:
        return PublicKey(**{self.proto_name: raw})

    def member_key(self, member, read) -> bytes:
        if not vk_is_formatted(member):
            raise ValueError("invalid validator member")
        if self is ValidatorSuite.ED25519:
            return bytes.fromhex(member)
        raw = self.decode_hex(read(PUBLIC_KEY_PREFIX + member))
        if read(ADDRESS_PREFIX + consensus_address(raw).hex()) != member:
            raise ValueError("validator consensus address does not belong to its member")
        return raw


def state_suite(read) -> ValidatorSuite:
    configured = read(SUITE_KEY)
    return ValidatorSuite.from_name("ed25519" if configured is None else configured)


def validate_persisted_validator_suite(read, suite: ValidatorSuite) -> None:
    if read("validators.active_validators") is not None and state_suite(read) is not suite:
        raise ValueError("persisted validator key type disagrees with genesis")


def validate_genesis_validator_keys(genesis):
    suite = ValidatorSuite.from_genesis(genesis)
    block = genesis["abci_genesis"]
    state = {entry["key"]: entry["value"] for entry in block["genesis"]}
    if any(entry["key"].startswith("validators.") for entry in block.get("rewards", [])):
        raise ValueError("genesis rewards cannot override validator state")
    strict = (state.get("_accounts.policy") or {}).get("version") == 2
    if strict and suite is not ValidatorSuite.ML_DSA_65:
        raise ValueError("strict genesis requires ML-DSA-65 validators")
    if state_suite(state.get) is not suite:
        raise ValueError("Consensus and application genesis validator suites disagree")
    entries = genesis.get("validators", [])
    if suite is ValidatorSuite.ED25519:
        _validate_ed25519_genesis(suite, entries, state)
        return
    expected = _pq_member_powers(suite, state, strict and int(block.get("number", 0)) == 0)
    if _pq_genesis_powers(suite, entries) != expected:
        raise ValueError("ML-DSA genesis validator set must match application members and powers")


def _validate_ed25519_genesis(suite, entries, state):
    for entry in entries:
        if ValidatorSuite.from_json_key(entry["pub_key"]) is not suite:
            raise ValueError("validator public key type disagrees with genesis")
    if CONSENSUS_VALIDATORS_KEY in state:
        # Ed25519 validator public keys are themselves the member identities.
        powers = {suite.decode_json(e["pub_key"]).hex(): int(e["power"]) for e in entries}
        _validate_genesis_baseline(state, powers)


def _validate_genesis_baseline(state, member_powers):
    baseline = state.get(CONSENSUS_VALIDATORS_KEY)
    if baseline is None:
        return
    if (
        not isinstance(baseline, dict)
        or {member: _genesis_power(power) for member, power in baseline.items()} != member_powers
    ):
        raise ValueError("genesis committed validator baseline differs from the initial set")


def _genesis_power(value):
    # Builders supply integers directly. A serialized V2 state tags wide integers.
    power = decode_wire_numbers(value) if isinstance(value, dict) else value
    if type(power) is not int or power <= 0:
        raise ValueError("invalid genesis validator power")
    return power


def _pq_member_powers(suite, state, require_records):
    members = state.get("validators.active_validators")
    if not isinstance(members, list) or not 1 <= len(members) <= MAX_MEMBERS:
        raise ValueError("invalid number of ML-DSA genesis validators")
    powers = {}
    member_powers = {}
    for member in members:
        raw = suite.member_key(member, state.get)
        power = _genesis_power(state.get("validators.powers:" + member, 10))
        if raw in powers:
            raise ValueError("invalid or duplicate ML-DSA genesis member")
        powers[raw] = power
        member_powers[member] = power
    _validate_genesis_baseline(state, member_powers)
    if sum(powers.values()) > MAX_TOTAL_VOTING_POWER:
        raise ValueError("ML-DSA genesis exceeds the voting power limit")
    if require_records:
        from xian.account_registry import RECORD_PREFIX, require_custody

        authorities = set(members)
        authorities.update(
            state.get("validators.reward_keys:" + member) or member for member in members
        )
        require_custody(
            authorities, {k[len(RECORD_PREFIX) :] for k in state if k.startswith(RECORD_PREFIX)}
        )
    return powers


def _pq_genesis_powers(suite, entries):
    powers = {}
    for entry in entries:
        raw = suite.decode_json(entry["pub_key"])
        if raw in powers:
            raise ValueError("duplicate ML-DSA validator key")
        if (
            entry.get("address")
            and entry["address"].upper() != consensus_address(raw).hex().upper()
        ):
            raise ValueError("incorrect genesis validator address")
        value = entry["power"]
        if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
            raise ValueError("genesis validator power must be a quoted integer")
        powers[raw] = int(value)
    return powers

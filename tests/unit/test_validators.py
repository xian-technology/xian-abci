import unittest

import pytest
from nacl.signing import SigningKey
from xian_runtime_types.decimal import ContractingDecimal

from xian.validators import ValidatorHandler


class _FakeDriver:
    def __init__(self, current_values, committed_values=None):
        self._current_values = dict(current_values)
        self._committed_values = (
            dict(committed_values) if committed_values is not None else dict(current_values)
        )

    def get(self, key):
        return self._current_values.get(key)

    def value_from_disk(self, key):
        return self._committed_values.get(key)

    def set(self, key, value):
        self._current_values[key] = value

    def commit(self):
        self._committed_values = dict(self._current_values)


class _FakeClient:
    def __init__(self, current_values, committed_values=None):
        self.raw_driver = _FakeDriver(current_values, committed_values)


class _FakeApp:
    def __init__(self, current_values, committed_values=None):
        self.client = _FakeClient(current_values, committed_values)


def test_malachite_validator_transition_retains_previous_set_for_invalid_key():
    current = SigningKey(bytes(32)).verify_key.encode().hex()
    replacement = SigningKey(bytes([1]) * 32).verify_key.encode().hex()
    identity = "01" + "00" * 31
    app = _FakeApp(
        {"validators.active_validators": [replacement, identity]},
        {"validators.__consensus__": {current: 10}},
    )
    app.malachite = True
    handler = ValidatorHandler(app)
    assert handler.build_validator_updates(1) == []
    assert app.client.raw_driver.get("validators.__consensus__") == {current: 10}

    app.client.raw_driver.set("validators.active_validators", [replacement])
    assert update_values(handler.build_validator_updates(2)) == [
        (replacement, 10),
        (current, 0),
    ]


class ValidatorHandlerTests(unittest.TestCase):
    def test_build_validator_updates_adds_new_validator_with_configured_power(self):
        validator = "11" * 32
        stale_validator = "22" * 32
        handler = ValidatorHandler(
            _FakeApp(
                current_values={
                    "validators.active_validators": [validator],
                    f"validators.powers:{validator}": 25,
                },
                committed_values={
                    "validators.active_validators": [stale_validator],
                    f"validators.powers:{stale_validator}": 10,
                },
            )
        )

        updates = handler.build_validator_updates(height=10)

        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[0].power, 25)
        self.assertEqual(updates[1].power, 0)

    def test_build_validator_updates_changes_existing_power(self):
        validator = "11" * 32
        handler = ValidatorHandler(
            _FakeApp(
                current_values={
                    "validators.active_validators": [validator],
                    f"validators.powers:{validator}": 42,
                },
                committed_values={
                    "validators.active_validators": [validator],
                    f"validators.powers:{validator}": 10,
                },
            )
        )

        updates = handler.build_validator_updates(height=10)

        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].power, 42)

    def test_build_validator_updates_falls_back_to_default_power(self):
        validator = "11" * 32
        handler = ValidatorHandler(
            _FakeApp(
                current_values={
                    "validators.active_validators": [validator],
                },
                committed_values={"validators.active_validators": []},
            )
        )

        updates = handler.build_validator_updates(height=10)

        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].power, 10)

    def test_build_validator_updates_removes_validator_missing_from_current_state(self):
        validator = "11" * 32
        survivor = "22" * 32
        handler = ValidatorHandler(
            _FakeApp(
                current_values={"validators.active_validators": [survivor]},
                committed_values={
                    "validators.active_validators": [validator, survivor],
                    f"validators.powers:{validator}": 10,
                },
            )
        )

        updates = handler.build_validator_updates(height=10)

        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].power, 0)


CONSENSUS_KEY = "validators.__consensus__"
VALIDATOR = "ab" * 32
REPLACEMENT = "cd" * 32


def update_values(updates):
    return [(update.pub_key.ed25519.hex(), update.power) for update in updates]


@pytest.mark.parametrize("invalid", ["con_registrar", "11" * 31, "g" * 64, " " * 64, 7, None, []])
def test_malformed_identities_do_not_abort_valid_validator_updates(invalid):
    app = _FakeApp(
        {"validators.active_validators": [VALIDATOR, invalid, REPLACEMENT]},
        {"validators.active_validators": [VALIDATOR]},
    )
    assert update_values(ValidatorHandler(app).build_validator_updates(1)) == [(REPLACEMENT, 10)]


def test_uppercase_identity_is_not_a_validator_and_keeps_the_effective_set():
    # Only canonical lowercase hex names a consensus key. An uppercase
    # spelling is malformed, so the selection is empty and the set is kept.
    app = _FakeApp(
        {
            "validators.active_validators": [REPLACEMENT.upper()],
            "validators.powers:" + REPLACEMENT.upper(): 25,
        },
        {"validators.active_validators": [VALIDATOR]},
    )
    assert ValidatorHandler(app).build_validator_updates(1) == []
    assert app.client.raw_driver.get(CONSENSUS_KEY) == {VALIDATOR: 10}


@pytest.mark.parametrize(
    "aliases", [[VALIDATOR, VALIDATOR.upper()], [VALIDATOR.upper(), VALIDATOR]]
)
def test_uppercase_alias_is_ignored_beside_its_canonical_key(aliases):
    app = _FakeApp(
        {
            "validators.active_validators": aliases,
            "validators.powers:" + VALIDATOR: 10,
            "validators.powers:" + VALIDATOR.upper(): 25,
        },
        {"validators.active_validators": [REPLACEMENT]},
    )
    assert update_values(ValidatorHandler(app).build_validator_updates(1)) == [
        (VALIDATOR, 10),
        (REPLACEMENT, 0),
    ]


@pytest.mark.parametrize("desired", [[], ["con_registrar", 7], "not a validator list", 7])
def test_empty_or_invalid_set_retains_consensus_baseline_across_commit_and_recovery(desired):
    app = _FakeApp(
        {"validators.active_validators": desired},
        {"validators.active_validators": [VALIDATOR]},
    )
    driver = app.client.raw_driver
    assert ValidatorHandler(app).build_validator_updates(1) == []
    assert driver.get(CONSENSUS_KEY) == {VALIDATOR: 10}
    driver.commit()
    # A new handler must not use the now-invalid committed contract list as
    # CometBFT's effective set or forget to remove the retained incumbent.
    driver.set("validators.active_validators", [REPLACEMENT])
    assert update_values(ValidatorHandler(app).build_validator_updates(2)) == [
        (REPLACEMENT, 10),
        (VALIDATOR, 0),
    ]


def test_uncommitted_baseline_does_not_change_repeated_finalize_results():
    app = _FakeApp(
        {"validators.active_validators": [REPLACEMENT]},
        {"validators.active_validators": [VALIDATOR]},
    )
    first = update_values(ValidatorHandler(app).build_validator_updates(1))
    assert first == update_values(ValidatorHandler(app).build_validator_updates(1))
    app.client.raw_driver.commit()
    assert ValidatorHandler(app).build_validator_updates(2) == []


@pytest.mark.parametrize(("power", "expected"), [(0, 10), (-1, 10), (1, 1)])
def test_power_boundary_preserves_default_and_minimum_positive_power(power, expected):
    app = _FakeApp(
        {"validators.active_validators": [VALIDATOR], "validators.powers:" + VALIDATOR: power},
        {"validators.active_validators": []},
    )
    assert update_values(ValidatorHandler(app).build_validator_updates(1)) == [
        (VALIDATOR, expected)
    ]


# CometBFT: MaxTotalVotingPower = MaxInt64 / 8.
MAX_TOTAL_VOTING_POWER = (2**63 - 1) // 8


@pytest.mark.parametrize(
    "powers",
    [
        {VALIDATOR: 2**70},
        {VALIDATOR: 2**63},
        {VALIDATOR: MAX_TOTAL_VOTING_POWER + 1},
        {VALIDATOR: MAX_TOTAL_VOTING_POWER, REPLACEMENT: 1},
        {VALIDATOR: "25"},
        {VALIDATOR: True},
        {VALIDATOR: ContractingDecimal("0.5")},
    ],
    ids=["2^70", "int64-overflow", "over-total", "sum-over-total", "text", "bool", "fraction"],
)
def test_selection_cometbft_cannot_apply_keeps_the_effective_set(powers):
    # FinalizeBlock must never crash or hand CometBFT an unusable set.
    app = _FakeApp(
        {
            "validators.active_validators": list(powers),
            **{f"validators.powers:{key}": power for key, power in powers.items()},
        },
        {"validators.active_validators": [VALIDATOR]},
    )
    assert ValidatorHandler(app).build_validator_updates(1) == []
    assert app.client.raw_driver.get(CONSENSUS_KEY) == {VALIDATOR: 10}


def test_selection_at_the_total_power_limit_is_applied():
    app = _FakeApp(
        {
            "validators.active_validators": [REPLACEMENT],
            f"validators.powers:{REPLACEMENT}": MAX_TOTAL_VOTING_POWER,
        },
        {"validators.active_validators": [VALIDATOR]},
    )
    assert update_values(ValidatorHandler(app).build_validator_updates(1)) == [
        (REPLACEMENT, MAX_TOTAL_VOTING_POWER),
        (VALIDATOR, 0),
    ]


def pq_state(members):
    from hashlib import sha256

    state = {
        "validators.consensus_key_type": "ml_dsa_65",
        "validators.active_validators": list(members),
    }
    for member, key in members.items():
        state[f"validators.consensus_public_keys:{member}"] = key
        address = sha256(bytes.fromhex(key)).hexdigest()[:40]
        state[f"validators.consensus_keys:{address}"] = member
    return state


def test_pq_genesis_and_set_rotation_emit_comet_keys_only():
    old, new = "01" * 1952, "02" * 1952
    current = pq_state({REPLACEMENT: new})
    committed = pq_state({VALIDATOR: old})
    app = _FakeApp(current, committed)
    app.genesis = {"consensus_params": {"validator": {"pub_key_types": ["ml_dsa_65"]}}}
    handler = ValidatorHandler(app)
    (init,) = handler.genesis_validators()
    assert init.pub_key.WhichOneof("sum") == "mldsa65"
    assert init.pub_key.mldsa65.hex() == old
    assert [(v.pub_key.mldsa65.hex(), v.power) for v in handler.build_validator_updates(2)] == [
        (new, 10),
        (old, 0),
    ]


def test_missing_pq_binding_cannot_fall_back_to_member_key():
    incumbent = pq_state({VALIDATOR: "01" * 1952})
    current = {**incumbent, "validators.active_validators": [REPLACEMENT]}
    app = _FakeApp(current, incumbent)
    app.genesis = {"consensus_params": {"validator": {"pub_key_types": ["ml_dsa_65"]}}}
    assert ValidatorHandler(app).build_validator_updates(2) == []
    app.client.raw_driver.commit()
    with pytest.raises(ValueError):
        ValidatorHandler(app).genesis_validators()


def test_pq_evidence_maps_to_member_including_after_exit():
    from hashlib import sha256
    from xian.methods._evidence import (
        _resolve_misbehaving_validator_key,
        active_validator_keys_by_address,
    )

    key = bytes.fromhex("93" * 1952)
    address = sha256(key).digest()[:20]
    app = _FakeApp(pq_state({VALIDATOR: key.hex()}))
    app.genesis = {"consensus_params": {"validator": {"pub_key_types": ["ml_dsa_65"]}}}
    app.validator_handler = ValidatorHandler(app)
    assert active_validator_keys_by_address(app) == {address: VALIDATOR}
    app.client.raw_driver.set("validators.active_validators", [])
    assert _resolve_misbehaving_validator_key(app, address) == VALIDATOR
    assert (
        _resolve_misbehaving_validator_key(app, sha256(bytes.fromhex(VALIDATOR)).digest()[:20])
        is None
    )

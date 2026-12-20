from copy import deepcopy
from hashlib import sha256

import pytest

from xian.genesis_builder import build_validator_genesis_entry_from_public_key
from xian.validator_keys import validate_genesis_validator_keys


def hardened_genesis():
    member = "01" * 32
    key = "03" * 1952
    address = sha256(bytes.fromhex(key)).hexdigest()[:40]
    entries = {
        "validators.consensus_key_type": "ml_dsa_65",
        "validators.active_validators": [member],
        f"validators.consensus_public_keys:{member}": key,
        f"validators.consensus_keys:{address}": member,
        f"validators.powers:{member}": 9,
    }
    return {
        "chain_id": "local-pq",
        "validators": [
            build_validator_genesis_entry_from_public_key(
                public_key_hex=key, power=9, key_type="ml_dsa_65"
            )
        ],
        "abci_genesis": {"genesis": [{"key": k, "value": v} for k, v in entries.items()]},
        "consensus_params": {
            "validator": {"pub_key_types": ["ml_dsa_65"]},
            "block": {"max_bytes": "22020096"},
            "evidence": {"max_bytes": "1048576"},
        },
    }


def test_hardened_genesis_binds_keys_powers_and_suite():
    g = hardened_genesis()
    validate_genesis_validator_keys(g)


@pytest.mark.parametrize(
    "bad",
    [
        "empty",
        "mixed",
        "duplicate",
        "ed-only",
        "wrong-address",
        "wrong-key",
        "wrong-length",
        "wrong-power",
        "missing-policy",
    ],
)
def test_hardened_genesis_refuses_unusable_or_downgraded_set(bad):
    g = hardened_genesis()
    entries, params = g["validators"], g["consensus_params"]
    if bad == "empty":
        entries.clear()
    elif bad == "mixed":
        params["validator"]["pub_key_types"].append("ed25519")
    elif bad == "duplicate":
        entries.append(deepcopy(entries[0]))
    elif bad == "ed-only":
        params["validator"]["pub_key_types"] = ["ed25519"]
    elif bad == "wrong-address":
        entries[0]["address"] = "AB" * 20
    elif bad == "wrong-key":
        entries[0]["pub_key"]["type"] = "ed25519"
    elif bad == "wrong-length":
        entries[0]["pub_key"]["value"] = ""
    elif bad == "wrong-power":
        entries[0]["power"] = "8"
    elif bad == "missing-policy":
        del g["abci_genesis"]["genesis"][0]
    with pytest.raises(ValueError):
        validate_genesis_validator_keys(g)


def test_handwritten_strict_genesis_requires_pq_validator_suite_and_custody():
    g = hardened_genesis()
    state = g["abci_genesis"]["genesis"]
    state.append({"key": "_accounts.policy", "value": {"version": 2, "transition_chi": 1000}})
    with pytest.raises(ValueError, match="custody"):
        validate_genesis_validator_keys(g)
    g["consensus_params"]["validator"]["pub_key_types"] = ["ed25519"]
    with pytest.raises(ValueError, match="strict"):
        validate_genesis_validator_keys(g)


def test_genesis_rewards_cannot_override_validator_bindings():
    g = hardened_genesis()
    g["abci_genesis"]["rewards"] = [{"key": "validators.consensus_key_type", "value": None}]
    with pytest.raises(ValueError, match="override validator state"):
        validate_genesis_validator_keys(g)


def test_hardened_genesis_cannot_install_another_committed_validator_baseline():
    g = hardened_genesis()
    g["abci_genesis"]["genesis"].append(
        {"key": "validators.__consensus__", "value": {"02" * 32: 9}}
    )
    with pytest.raises(ValueError, match="committed validator"):
        validate_genesis_validator_keys(g)


@pytest.mark.parametrize(("key_type", "size"), [("ed25519", 32), ("ml_dsa_65", 1952)])
def test_validator_genesis_uses_the_consensus_suite_identifier(key_type, size):
    from xian.validator_keys import ValidatorSuite

    public = bytes([1]) * size
    entry = build_validator_genesis_entry_from_public_key(
        public_key_hex=public.hex(), key_type=key_type
    )
    assert entry["pub_key"]["type"] == key_type
    assert ValidatorSuite.from_name(key_type).decode_json(entry["pub_key"]) == public


@pytest.mark.parametrize("at_limit", [False, True])
def test_validator_power_and_baseline_survive_genesis_serialization(at_limit):
    from xian_runtime_types.encoding import encode_wire, loads_wire_json
    from xian.validator_keys import MAX_TOTAL_VOTING_POWER

    genesis = hardened_genesis()
    state = genesis["abci_genesis"]["genesis"]
    member = "01" * 32
    power = MAX_TOTAL_VOTING_POWER if at_limit else 1
    genesis["validators"][0]["power"] = str(power)
    next(e for e in state if e["key"] == f"validators.powers:{member}")["value"] = power
    state.append({"key": "validators.__consensus__", "value": {member: power}})
    validate_genesis_validator_keys(genesis)
    validate_genesis_validator_keys(loads_wire_json(encode_wire(genesis, vm_profile="xian_vm_v2")))


@pytest.mark.parametrize("power", [0, True, "9"])
def test_hardened_genesis_requires_positive_integer_member_power(power):
    genesis = hardened_genesis()
    state = genesis["abci_genesis"]["genesis"]
    next(e for e in state if e["key"].startswith("validators.powers:"))["value"] = power
    with pytest.raises(ValueError, match="invalid genesis validator power"):
        validate_genesis_validator_keys(genesis)

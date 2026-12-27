"""Genesis and governance rules for old addresses that may register their first keys."""

import json

import pytest
from nacl.signing import SigningKey
from schedule_support import genesis_schedule
from test_account_state_patches import custody_record, strict_bundle  # noqa: F401

from xian.account_registry import (
    LEGACY_PREFIX,
    POLICY_KEY,
    RECORD_PREFIX,
    RegistryPolicy,
    validate_account_genesis,
    validate_persisted_account_policy,
)
from xian.utils.state_patches import _validate_authority_changes, _validate_patch_key

OPEN = {"version": 2, "transition_chi": 1000, "enrollment_open": True}
CLOSED = OPEN | {"enrollment_open": False}
PLAIN = {"version": 2, "transition_chi": 1000}
V1 = {"version": 1, "transition_chi": 1000, "enrollment_open": True}
OLD = bytes(SigningKey(b"\x05" * 32).verify_key).hex()
IDENTITY = "01" + "00" * 31
# The y coordinate p + 1, a second spelling of the identity point.
NONCANONICAL = "ee" + "ff" * 30 + "7f"
# y = 2 is not on the curve.
OFF_CURVE = "02" + "00" * 31


def state(policy=OPEN, listed=(OLD,), *, balances=(OLD,), number="0", value=True, records=None):
    rows = [
        ("__execution_policy", genesis_schedule()),
        *([(POLICY_KEY, policy)] if policy is not None else []),
        *((LEGACY_PREFIX + key, value) for key in listed),
        *(("currency.balances:" + key, 10) for key in balances),
        *((RECORD_PREFIX + key, record) for key, record in (records or {}).items()),
    ]
    entries = [{"key": key, "value": value} for key, value in rows]
    return {"number": number, "genesis": entries, "rewards": []}


@pytest.mark.parametrize("value", [1, 0, None, "true", [], {}])
def test_enrollment_under_strict_accounts_is_a_plain_boolean(value):
    with pytest.raises(ValueError, match="invalid enrollment policy"):
        RegistryPolicy.parse(PLAIN | {"enrollment_open": value})


def test_policy_distinguishes_a_network_without_enrollment_from_a_closed_one():
    assert RegistryPolicy.parse(PLAIN).enrollment_open is None
    assert RegistryPolicy.parse(OPEN).enrollment_open is True
    assert RegistryPolicy.parse(CLOSED).enrollment_open is False
    for extra in ({"legacy": True}, {"enrollment_open": True, "legacy": True}):
        with pytest.raises(ValueError, match="unexpected or missing fields"):
            RegistryPolicy.parse(PLAIN | extra)


def test_a_listed_address_replaces_the_record_of_a_funded_account():
    assert validate_account_genesis(state()).enrollment_open is True
    with pytest.raises(ValueError, match="lacks account custody records for " + OLD):
        validate_account_genesis(state(listed=()))


@pytest.mark.parametrize("policy", [None, V1, PLAIN, CLOSED])
def test_only_an_open_strict_genesis_lists_old_addresses(policy):
    with pytest.raises(ValueError, match="listed accounts require|invalid genesis account"):
        validate_account_genesis(state(policy))


@pytest.mark.parametrize("policy", [V1, PLAIN])
def test_a_running_chain_without_enrollment_has_no_list(policy):
    with pytest.raises(ValueError, match="listed accounts require a strict policy"):
        validate_account_genesis(state(policy, number="1"))


@pytest.mark.parametrize("key", [IDENTITY, NONCANONICAL, OFF_CURVE])
def test_an_address_nobody_can_upgrade_is_refused_by_name(key):
    with pytest.raises(ValueError, match=f"listed account {key} is not a usable Ed25519 key"):
        validate_account_genesis(state(listed=(OLD, key)))


@pytest.mark.parametrize("key", [OLD.upper(), OLD[:-1], OLD + "0", " " + OLD, "dao", OLD + ":x"])
def test_a_listed_address_is_canonical_hex(key):
    with pytest.raises(ValueError, match="invalid genesis account registry entry"):
        validate_account_genesis(state(listed=(OLD, key)))


@pytest.mark.parametrize("value", [False, 1, None, "true", {}])
def test_a_listing_has_one_value(value):
    with pytest.raises(ValueError, match=f"invalid listing of account {OLD}"):
        validate_account_genesis(state(value=value))


def test_a_new_genesis_never_gives_one_address_a_record_and_a_listing(custody_record):  # noqa: F811
    both = {"records": {OLD: custody_record}}
    with pytest.raises(ValueError, match=f"both a record and a listing for {OLD}"):
        validate_account_genesis(state(**both))
    # A running chain has both for every address that was upgraded.
    validate_account_genesis(state(CLOSED, **both), checkpoint=True)
    validate_account_genesis(state(CLOSED, number="1", **both))


def test_rewards_cannot_list_an_address():
    rewards = [{"key": LEGACY_PREFIX + OLD, "value": True}]
    with pytest.raises(ValueError, match="rewards cannot override"):
        validate_account_genesis(state(listed=()) | {"rewards": rewards})


def patch(current, candidate, **changes):
    """Judge a governed change of the policy against the committed one."""

    def read(contract, variable):
        return current if (contract, variable) == ("_accounts", "policy") else None

    _validate_authority_changes(read, {POLICY_KEY: candidate} | changes, lambda key: None)


def test_governance_can_close_enrollment_and_change_the_price():
    patch(OPEN, CLOSED)
    patch(OPEN, OPEN | {"transition_chi": 2000})
    patch(CLOSED, CLOSED | {"transition_chi": 2000})
    patch(PLAIN, PLAIN | {"transition_chi": 2000})


@pytest.mark.parametrize(
    ("current", "candidate"),
    [
        (CLOSED, OPEN),
        (PLAIN, OPEN),
        (PLAIN, CLOSED),
        (OPEN, PLAIN),
        (CLOSED, PLAIN),
    ],
)
def test_governance_can_never_open_enrollment(current, candidate):
    with pytest.raises(ValueError, match="enrollment can only be closed"):
        patch(current, candidate)


def test_governance_cannot_write_the_list(tmp_path):
    with pytest.raises(ValueError, match="account registry"):
        _validate_patch_key(tmp_path / "list.json", LEGACY_PREFIX + OLD)


def test_a_restart_accepts_only_the_closed_form_of_its_genesis(node_constants):
    from contracting.storage.driver import Driver

    marker = node_constants.LATEST_BLOCK_KEY
    with Driver(vm_profile="xian_vm_v2", storage_home=node_constants.STORAGE_HOME) as driver:

        def restart(genesis, stored):
            driver.set(marker, {"height": 1})
            driver.set(POLICY_KEY, stored)
            driver.commit()
            validate_persisted_account_policy(driver, RegistryPolicy.parse(genesis), marker)

        restart(OPEN, OPEN)
        restart(OPEN, CLOSED)
        for genesis, stored in [(PLAIN, OPEN), (CLOSED, OPEN), (OPEN, PLAIN)]:
            with pytest.raises(ValueError, match="enrollment can only be closed"):
                restart(genesis, stored)


def listed_bundle(strict_bundle, legacy, policy=OPEN, amount="10"):  # noqa: F811
    path, bundle = strict_bundle
    [currency] = [c for c in bundle["contracts"] if c["name"] == "currency"]
    currency["constructor_args"]["initial_balances"][OLD] = amount
    bundle["account_registry"] |= {"policy": policy, "legacy": legacy}
    path.write_text(json.dumps(bundle))
    return path


def build(path):
    from xian.genesis_builder import build_bundle_network_genesis

    return build_bundle_network_genesis(
        network="local",
        chain_id="listed-fixture",
        contracts_dir=path.parent,
        genesis_time="2026-02-01T00:00:00Z",
    )


def test_a_bundle_lists_old_addresses(strict_bundle):  # noqa: F811
    path = listed_bundle(strict_bundle, [OLD])
    genesis = build(path)
    rows = {e["key"]: e["value"] for e in genesis["abci_genesis"]["genesis"]}
    assert rows[LEGACY_PREFIX + OLD] is True
    assert rows[POLICY_KEY] == OPEN
    assert build(path) == genesis


@pytest.mark.parametrize("legacy", [None, {OLD: True}, [OLD, OLD], [1], OLD])
def test_a_bundle_list_has_unique_addresses(strict_bundle, legacy):  # noqa: F811
    with pytest.raises(ValueError, match="legacy must be a list of unique addresses"):
        build(listed_bundle(strict_bundle, legacy))

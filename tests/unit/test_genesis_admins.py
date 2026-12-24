"""Nobody can sign for "sys", the account that deploys the contracts of a genesis block."""

import json

import pytest
from xian_accounts import Ed25519Account

from xian.genesis_builder import build_genesis_block, build_local_network_genesis

FOUNDER_KEY = "0123456789abcdef" * 4
FOUNDER = Ed25519Account(FOUNDER_KEY).public_key
PRESET = "e" * 64
OTHER = "d" * 64

CURRENCY = """
balances = Hash(default_value=0)

@construct
def seed(initial_balances: dict):
    for account in initial_balances:
        balances[account] = initial_balances[account]

@export
def balance_of(address: str):
    return balances[address]
"""
VALIDATORS = """
nodes = Variable()

@construct
def seed(genesis_nodes: list, genesis_registration_fee: int, genesis_powers: dict = None):
    nodes.set(genesis_nodes)

@export
def get_nodes():
    return nodes.get()
"""
FOUNDATION = """
owner = Variable()

@construct
def seed(vk: str):
    owner.set(vk)

@export
def get_owner():
    return owner.get()
"""
CHI_COST = """
S = Hash()

@construct
def seed():
    S["value"] = 500

@export
def cost():
    return S["value"]
"""
PRODUCT = """
admin = Variable()
guardian = Variable()
shares = Hash(default_value=0)

@construct
def seed(admin_account: str = None, guardian_account: str = None, share: bool = False):
    admin.set(admin_account or ctx.caller)
    guardian.set(guardian_account)
    if share:
        shares["pool", ctx.caller] = 1

@export
def get_admin():
    return admin.get()
"""


@pytest.fixture
def bundle(tmp_path):
    def write(**product_args):
        sources = {
            "currency": (CURRENCY, {"initial_balances": {PRESET: 5, "dao": 7}}),
            "chi_cost": (CHI_COST, None),
            "foundation": (FOUNDATION, {"vk": PRESET}),
            "validators": (
                VALIDATORS,
                {"genesis_nodes": [PRESET], "genesis_registration_fee": 1},
            ),
            "con_product": (PRODUCT, product_args or None),
        }
        entries = []
        for name, (source, args) in sources.items():
            (tmp_path / f"{name}.s.py").write_text(source, encoding="utf-8")
            entries.append({"name": name, "owner": None, "constructor_args": args})
        entries[0]["local_founder_account"] = PRESET
        (tmp_path / "contracts_local.json").write_text(
            json.dumps({"extension": ".s.py", "contracts": entries}), encoding="utf-8"
        )
        return tmp_path

    return write


def _state(genesis_block):
    return {entry["key"]: entry["value"] for entry in genesis_block["genesis"]}


def _local_state(contracts_dir):
    genesis = build_local_network_genesis(
        chain_id="xian-local-1",
        founder_private_key=FOUNDER_KEY,
        validators=[{"account_public_key": FOUNDER, "validator_public_key_hex": FOUNDER}],
        contracts_dir=contracts_dir,
        genesis_time="2026-01-01T00:00:00Z",
    )
    return _state(genesis["abci_genesis"])


def test_a_fresh_localnet_gives_every_preset_admin_role_to_its_founder(bundle):
    state = _local_state(bundle(admin_account=PRESET, guardian_account=OTHER))
    assert state["con_product.admin"] == FOUNDER
    assert state["con_product.guardian"] == OTHER
    assert state["foundation.owner"] == FOUNDER
    assert state[f"currency.balances:{FOUNDER}"] == 5
    assert f"currency.balances:{PRESET}" not in state


def test_a_preset_genesis_keeps_the_listed_admin(bundle):
    contracts_dir = bundle(admin_account=PRESET)
    state = _state(
        build_genesis_block(
            founder_private_key=FOUNDER_KEY, network="local", contracts_dir=contracts_dir
        )
    )
    assert state["con_product.admin"] == PRESET


@pytest.mark.parametrize(
    ("product_args", "key"),
    [
        ({}, "con_product.admin"),
        ({"admin_account": OTHER, "share": True}, "con_product.shares:pool:sys"),
    ],
)
def test_a_genesis_that_gives_the_deployer_a_role_is_refused(bundle, product_args, key):
    contracts_dir = bundle(**product_args)
    with pytest.raises(ValueError, match=f"{key}.*nobody can sign"):
        build_genesis_block(
            founder_private_key=FOUNDER_KEY, network="local", contracts_dir=contracts_dir
        )

"""Genesis identity and committed ledger queries for the native XIAN pool."""

from __future__ import annotations

import base64
import hashlib
import re
from decimal import Decimal
from functools import lru_cache

from contracting.artifacts import compile_contract_source
from xian_runtime_types.decimal import ContractingDecimal
from xian_runtime_types.encoding import decode_wire_numbers

from xian.constants import Constants
from xian.utils.block import get_committed_latest_block

POOL = "con_native_shielded_pool"
FLAG = "__runtime_features.matrict"
ID = Constants.MATRICT_POOL_ID_KEY
SUITE = "xian-matrict-n50-v1"
CURRENCY_HASH = "7c049087f3f5e7c53875a6a65ac3ca87e34124854aaad3462c8ada7b908d6fcd"
SOURCE_HASH = "f92ab974221bff95d152f559791b0854d307bc82a6a157f994e7368e127f5bc0"


@lru_cache(maxsize=2)
def _compiled_ir(name, source):
    return compile_contract_source(module_name=name, source=source, vm_profile="xian_vm_v2")[
        "vm_ir_json"
    ]


def validate_genesis(state, accounts, *, checkpoint=False):
    entries = {}

    def protected(key):
        return isinstance(key, str) and (
            key
            in {
                FLAG,
                ID,
                "__runtime_features.zk",
                "__fee_policy",
                "currency.__source__",
                "currency.__xian_ir_v1__",
                "validators.consensus_key_type",
                "currency.balances:" + POOL,
            }
            or key.startswith((POOL + ".", "currency.approvals:" + POOL + ":"))
        )

    for item in state.get("genesis", ()):
        k = item.get("key")
        if protected(k):
            if k in entries:
                raise ValueError("duplicate genesis entry for native XIAN pool")
            entries[k] = item.get("value")
    if any(protected(row.get("key")) for row in state.get("rewards", ())):
        raise ValueError("genesis rewards cannot override native pool policy or state")
    enabled = entries.get(FLAG, False)
    if type(enabled) is not bool:
        raise ValueError("native XIAN pool capability must be a boolean")
    if not enabled:
        if ID in entries or any(k.startswith(POOL + ".") for k in entries):
            raise ValueError(
                "disabled native XIAN pool cannot contain capabilities or ledger entries"
            )
        return None
    pool_id = entries.get(ID)
    if (
        not isinstance(pool_id, str)
        or not re.fullmatch("[0-9a-f]{64}", pool_id)
        or pool_id == "0" * 64
    ):
        raise ValueError("invalid native XIAN genesis pool ID")
    if (
        getattr(accounts, "version", None) != 2
        or entries.get("validators.consensus_key_type") != "ml_dsa_65"
    ):
        raise ValueError("native XIAN pool requires strict accounts and ML-DSA validators")
    if (
        entries.get("__runtime_features.zk", False) is not False
        or entries.get("__fee_policy", {}).get("tx_fee_mode") != "paid_metered"
    ):
        raise ValueError("native XIAN pool requires disabled historical zk and paid metering")
    for name, expected in ((POOL, SOURCE_HASH), ("currency", CURRENCY_HASH)):
        source = entries.get(name + ".__source__")
        if not isinstance(source, str) or hashlib.sha256(source.encode()).hexdigest() != expected:
            raise ValueError(f"unrecognized {name} source in native XIAN pool genesis")
        if entries.get(name + ".__xian_ir_v1__") != _compiled_ir(name, source):
            raise ValueError(f"native XIAN genesis executable does not match {name} source")
    allowed = {
        "note_count",
        "serial_count",
        "escrow_atoms",
        "__source__",
        "__xian_ir_v1__",
        "__owner__",
        "__submitted__",
        "__developer__",
        "__deployer__",
        "__initiator__",
    }
    if entries.get(POOL + ".__owner__") is not None or any(
        k.startswith("currency.approvals:" + POOL + ":") for k in entries
    ):
        raise ValueError("genesis native XIAN escrow must have no owner or spending approvals")
    ledger = {
        k[len(POOL) + 1 :]: v
        for k, v in entries.items()
        if k.startswith(POOL + ".") and k[len(POOL) + 1 :] not in allowed
    }
    counts = [
        decode_wire_numbers(entries.get(f"{POOL}.{k}"))
        for k in ("note_count", "serial_count", "escrow_atoms")
    ]
    if any(type(v) is not int or v < 0 for v in counts):
        raise ValueError("invalid native XIAN pool counters")
    balance = entries.get("currency.balances:" + POOL, 0)
    if isinstance(balance, dict):
        balance = decode_wire_numbers(balance)
    if checkpoint:
        _validate_checkpoint(ledger, *counts, balance)
    elif ledger or any(counts) or balance != 0:
        raise ValueError("native XIAN genesis pool must start empty")
    return pool_id


def _decoded(value, size):
    if not isinstance(value, str) or len(value) != 4 * ((size + 2) // 3):
        raise ValueError("invalid native XIAN checkpoint field size")
    raw = base64.b64decode(value, validate=True)
    if len(raw) != size or base64.b64encode(raw).decode() != value:
        raise ValueError("invalid native XIAN checkpoint field encoding")
    return raw


def _validate_checkpoint(ledger, notes, serials, escrow, balance):
    # Each committed note has one delivery and one unique key marker. Each
    # spent serial occurs once by index and once by identifier. Bound loops
    # by actual checkpoint size before using the advertised counters.
    if (
        notes > 2**32
        or serials > notes
        or escrow > 2**63 - 1
        or len(ledger) != 3 * notes + 2 * serials
    ):
        raise ValueError("invalid native XIAN checkpoint ledger size")
    if type(balance) not in (ContractingDecimal, int) or Decimal(str(balance)) < Decimal(
        f"{escrow}e-8"
    ):
        raise ValueError("native XIAN checkpoint escrow is underfunded")
    for i in range(notes):
        note = _decoded(ledger.pop(f"notes:{i}", None), 8064)
        delivery = ledger.pop(f"deliveries:{i}", None)
        if (
            not isinstance(delivery, dict)
            or set(delivery) != {"output_index", "packet"}
            or type(delivery["output_index"]) is not int
            or delivery["output_index"] not in (0, 1)
        ):
            raise ValueError("invalid native XIAN checkpoint delivery")
        _decoded(delivery["packet"], 1605)
        key = hashlib.sha3_256(note[:3584]).hexdigest()
        if ledger.pop(f"used_keys:{key}", None) is not True:
            raise ValueError("invalid native XIAN checkpoint note key")
    for i in range(serials):
        serial = ledger.pop(f"serial_index:{i}", None)
        if (
            not isinstance(serial, str)
            or not re.fullmatch("[0-9a-f]{64}", serial)
            or ledger.pop(f"serials:{serial}", None) is not True
        ):
            raise ValueError("invalid native XIAN checkpoint spent serial")
    if ledger:
        raise ValueError("unexpected native XIAN checkpoint field")


def persisted_profile(driver, genesis):
    entries = genesis.get("abci_genesis", genesis).get("genesis", [])
    expected = {row["key"]: row["value"] for row in entries if row["key"] in {FLAG, ID}}
    if driver.value_from_disk("__latest_block") is None:
        return
    for key in (FLAG, ID):
        actual = driver.value_from_disk(key)
        if type(actual) is not type(expected.get(key)) or actual != expected.get(key):
            raise ValueError("committed native XIAN pool identity differs from genesis")


def _uint_arg(params, key, default, maximum):
    text = params.get(key, str(default))
    if not re.fullmatch(r"0|[1-9][0-9]{0,10}", text) or int(text) > maximum:
        raise ValueError("invalid native XIAN pool pagination")
    return int(text)


def ledger_page(ctx):
    driver = ctx.app.client.raw_driver
    get = driver.value_from_disk
    marker = get_committed_latest_block(driver)
    enabled = get(FLAG) is True
    pool_id = get(ID) if enabled else None
    count = get(POOL + ".note_count") if enabled else 0
    serial_count = get(POOL + ".serial_count") if enabled else 0
    if (
        type(count) is not int
        or not 0 <= count <= 2**32
        or type(serial_count) is not int
        or serial_count < 0
    ):
        raise ValueError("invalid committed native XIAN pool counts")
    result = dict(
        chain_id=ctx.app.chain_id,
        pool_id=pool_id,
        suite=SUITE,
        enabled=enabled,
        height=marker["height"],
        app_hash=marker["hash"].lower(),
        note_count=count,
        serial_count=serial_count,
    )
    if ctx.key == "status":
        if len(ctx.path_parts) != 2:
            raise ValueError("unexpected status query parameters")
        return result
    if (
        ctx.key not in ("notes", "serials")
        or set(ctx.params) - {"start", "limit"}
        or len(ctx.path_parts) != 2 + len(ctx.params)
    ):
        raise ValueError("unknown native XIAN pool query")
    total = count if ctx.key == "notes" else serial_count
    start = _uint_arg(ctx.params, "start", 0, total)
    limit = _uint_arg(
        ctx.params, "limit", 16 if ctx.key == "notes" else 128, 32 if ctx.key == "notes" else 256
    )
    if limit == 0:
        raise ValueError("page limit must be positive")
    end = min(start + limit, total)
    rows = []
    for index in range(start, end):
        if ctx.key == "notes":
            note = get(f"{POOL}.notes:{index}")
            delivery = get(f"{POOL}.deliveries:{index}")
            if not isinstance(note, str) or not isinstance(delivery, dict):
                raise ValueError("incomplete native XIAN pool note")
            rows.append(
                dict(
                    index=index,
                    note=note,
                    delivery=delivery["packet"],
                    output_index=delivery["output_index"],
                )
            )
        else:
            serial = get(f"{POOL}.serial_index:{index}")
            if not isinstance(serial, str) or not re.fullmatch("[0-9a-f]{64}", serial):
                raise ValueError("incomplete native XIAN pool spent index")
            rows.append(serial)
    return result | {"start": start, "next": end, ctx.key: rows}

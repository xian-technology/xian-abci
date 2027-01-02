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
SINGLE_PROOF_FEES = POOL + ".single_proof_fees_v2"
PRIVATE_FEES = POOL + ".private_fees_v1"
ID = Constants.MATRICT_POOL_ID_KEY
SUITE = "xian-matrict-n50-v1"
CURRENCY_HASH = "ad08626626ab964a65def6346f05ee61c1beea39e1c6535bbaf93b34a96dd984"
SOURCE_HASH = "f92ab974221bff95d152f559791b0854d307bc82a6a157f994e7368e127f5bc0"

POOL_METADATA = {
    "private_fees_v1",
    "single_proof_fees_v2",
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


@lru_cache(maxsize=2)
def _compiled_ir(name, source):
    return compile_contract_source(module_name=name, source=source, vm_profile="xian_vm_v2")[
        "vm_ir_json"
    ]


def _validate_program(get, accounts, historical_zk):
    if (
        getattr(accounts, "version", None) != 2
        or get("validators.consensus_key_type") != "ml_dsa_65"
    ):
        raise ValueError("native XIAN pool requires strict accounts and ML-DSA validators")
    # An old Ed25519 key must not be able to reach the pool, not even once.
    if accounts.enrollment_open is not None:
        raise ValueError("native XIAN pool requires strict accounts without enrollment")
    fee_policy = get("__fee_policy")
    if (
        historical_zk is not False
        or not isinstance(fee_policy, dict)
        or fee_policy.get("tx_fee_mode") != "paid_metered"
    ):
        raise ValueError("native XIAN pool requires disabled historical zk and paid metering")
    for name, expected in ((POOL, SOURCE_HASH), ("currency", CURRENCY_HASH)):
        source = get(name + ".__source__")
        if not isinstance(source, str) or hashlib.sha256(source.encode()).hexdigest() != expected:
            raise ValueError(f"unrecognized {name} source in native XIAN pool genesis")
        if get(name + ".__xian_ir_v1__") != _compiled_ir(name, source):
            raise ValueError(f"native XIAN genesis executable does not match {name} source")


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
    if PRIVATE_FEES in entries and entries[PRIVATE_FEES] is not True:
        raise ValueError("private fee capability must be true or absent")
    if SINGLE_PROOF_FEES in entries and (
        entries[SINGLE_PROOF_FEES] is not True or entries.get(PRIVATE_FEES) is not True
    ):
        raise ValueError("single-proof fees require an enabled private fee capability")
    pool_id = entries.get(ID)
    if (
        not isinstance(pool_id, str)
        or not re.fullmatch("[0-9a-f]{64}", pool_id)
        or pool_id == "0" * 64
    ):
        raise ValueError("invalid native XIAN genesis pool ID")
    _validate_program(entries.get, accounts, entries.get("__runtime_features.zk", False))
    if entries.get(POOL + ".__owner__") is not None or any(
        k.startswith("currency.approvals:" + POOL + ":") for k in entries
    ):
        raise ValueError("genesis native XIAN escrow must have no owner or spending approvals")
    ledger = {
        k[len(POOL) + 1 :]: v
        for k, v in entries.items()
        if k.startswith(POOL + ".") and k[len(POOL) + 1 :] not in POOL_METADATA
    }
    counts = [
        decode_wire_numbers(entries.get(f"{POOL}.{k}"))
        for k in ("note_count", "serial_count", "escrow_atoms")
    ]
    balance = entries.get("currency.balances:" + POOL, 0)
    if isinstance(balance, dict):
        balance = decode_wire_numbers(balance)
    _validate_counts(counts)
    if checkpoint:
        _validate_checkpoint(ledger.get, len(ledger), *counts, balance)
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


def _validate_counts(counts):
    if any(type(v) is not int or v < 0 for v in counts):
        raise ValueError("invalid native XIAN pool counters")


def _validate_checkpoint(get, field_count, notes, serials, escrow, balance):
    # Each committed note has one delivery and one unique key marker. Each
    # spent serial occurs once by index and once by identifier. Bound loops
    # by actual checkpoint size before using the advertised counters.
    if (
        notes > 2**32
        or serials > notes
        or escrow > 2**63 - 1
        or field_count != 3 * notes + 2 * serials
    ):
        raise ValueError("invalid native XIAN checkpoint ledger size")
    if type(balance) not in (ContractingDecimal, int) or Decimal(str(balance)) < Decimal(
        f"{escrow}e-8"
    ):
        raise ValueError("native XIAN checkpoint escrow is underfunded")
    _validate_note_index(get, notes)
    _validate_spent_index(get, serials)


def _validate_note_index(get, notes):
    seen = set()
    needs_change = False
    for i in range(notes):
        note = _decoded(get(f"notes:{i}"), 8064)
        delivery = get(f"deliveries:{i}")
        if (
            not isinstance(delivery, dict)
            or set(delivery) != {"output_index", "packet"}
            or type(delivery["output_index"]) is not int
            or delivery["output_index"] not in (0, 1)
        ):
            raise ValueError("invalid native XIAN checkpoint delivery")
        ordinal = delivery["output_index"]
        if (needs_change and ordinal != 1) or (i == notes - 1 and ordinal == 0):
            raise ValueError("invalid native XIAN checkpoint output ordinal")
        needs_change = ordinal == 0
        _decoded(delivery["packet"], 1605)
        key = hashlib.sha3_256(note[:3584]).digest()
        if key in seen or get(f"used_keys:{key.hex()}") is not True:
            raise ValueError("invalid native XIAN checkpoint note key")
        seen.add(key)


def _validate_spent_index(get, serials):
    seen = set()
    for i in range(serials):
        serial = get(f"serial_index:{i}")
        if (
            not isinstance(serial, str)
            or not re.fullmatch("[0-9a-f]{64}", serial)
            or serial in seen
            or get(f"serials:{serial}") is not True
        ):
            raise ValueError("invalid native XIAN checkpoint spent serial")
        seen.add(serial)


def persisted_profile(driver, genesis):
    if driver.value_from_disk("__latest_block") is not None:
        validate_checkpoint_identity(driver.value_from_disk, genesis)


def validate_checkpoint_identity(get, genesis):
    entries = genesis.get("abci_genesis", genesis).get("genesis", [])
    expected = {
        row["key"]: row["value"]
        for row in entries
        if row["key"] in {FLAG, ID, PRIVATE_FEES, SINGLE_PROOF_FEES}
    }
    for key in (FLAG, ID, PRIVATE_FEES, SINGLE_PROOF_FEES):
        actual = get(key)
        if type(actual) is not type(expected.get(key)) or actual != expected.get(key):
            raise ValueError("committed native XIAN pool identity differs from genesis")


def _uint_arg(params, key, default, maximum):
    text = params.get(key, str(default))
    if not re.fullmatch(r"0|[1-9][0-9]{0,10}", text) or int(text) > maximum:
        raise ValueError("invalid native XIAN pool pagination")
    return int(text)


def _status(ctx, driver):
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
    return result


def ledger_page(ctx):
    driver = ctx.app.client.raw_driver
    result = _status(ctx, driver)
    prove = "proof" in ctx.params
    if prove and (ctx.params["proof"] != "1" or not result["enabled"]):
        raise ValueError("invalid native XIAN proof request")
    if ctx.key == "status":
        if len(ctx.path_parts) != 2 + int(prove):
            raise ValueError("unexpected status query parameters")
        keys = [FLAG, ID, POOL + ".note_count", POOL + ".serial_count"]
    else:
        keys = _rows(ctx, driver.value_from_disk, result)
    if prove:
        root = bytes.fromhex(result["app_hash"])
        result["proofs"] = [ctx.app.state_root_cache.inclusion_proof(k, root) for k in keys]
    return result


def _rows(ctx, get, result):
    if (
        ctx.key not in ("notes", "serials")
        or set(ctx.params) - {"start", "limit", "proof"}
        or len(ctx.path_parts) != 2 + len(ctx.params)
    ):
        raise ValueError("unknown native XIAN pool query")
    total = result["note_count" if ctx.key == "notes" else "serial_count"]
    start = _uint_arg(ctx.params, "start", 0, total)
    limit = _uint_arg(
        ctx.params, "limit", 16 if ctx.key == "notes" else 128, 32 if ctx.key == "notes" else 256
    )
    if limit == 0:
        raise ValueError("page limit must be positive")
    end = min(start + limit, total)
    rows, keys = [], []
    for index in range(start, end):
        if ctx.key == "notes":
            note_key, delivery_key = f"{POOL}.notes:{index}", f"{POOL}.deliveries:{index}"
            keys.extend((note_key, delivery_key))
            note, delivery = get(note_key), get(delivery_key)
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
            keys.append(f"{POOL}.serial_index:{index}")
            serial = get(keys[-1])
            if not isinstance(serial, str) or not re.fullmatch("[0-9a-f]{64}", serial):
                raise ValueError("incomplete native XIAN pool spent index")
            rows.append(serial)
    result.update({"start": start, "next": end, ctx.key: rows})
    return keys

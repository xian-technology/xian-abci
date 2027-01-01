import hashlib
import json
from copy import deepcopy

import xian_vm_core
from xian_runtime_types.decimal import ContractingDecimal, fix_precision
from xian_runtime_types.encoding import encode_wire, normalize_wire_numbers

from xian.account_registry import ACCOUNT_PREFIXES
from xian.exceptions import TransactionException
from xian.execution_policy import VM_EXECUTION_MODE
from xian.fee_policy import chain_chi_rate
from xian.nonce import validate_nonce
from xian.utils.encoding import canonical_json_text, encode_transaction_bytes


def canonical_json(value: dict) -> str:
    return json.dumps(
        format_dictionary(deepcopy(value)),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def tx_hash_from_tx(tx):
    h = hashlib.sha3_256()
    tx_dict = format_dictionary(tx)
    encoded_tx = encode_wire(tx_dict, vm_profile=VM_EXECUTION_MODE).encode("utf-8")
    h.update(encoded_tx)
    return h.hexdigest()


def admitted_tx_hashes(txs: list[dict]) -> list[str]:
    """Hash a nonempty decided batch with the same ASCII JSON as tx_hash_from_tx.

    Native admission already checked the V2 wire values. Only the shared block
    metadata needs encoding, notably the large integer tag on nanoseconds.
    Keep the executor's original integer metadata intact.
    """
    meta = normalize_wire_numbers(txs[0]["b_meta"])
    encode = json.JSONEncoder(sort_keys=True, separators=(",", ":")).encode
    return [
        hashlib.sha3_256(encode({**tx, "b_meta": meta}).encode("ascii")).hexdigest() for tx in txs
    ]


def transaction_bytes(tx: dict) -> bytes:
    """The wire bytes of a transaction document the node built itself (the
    system transactions): the hex of its canonical JSON."""
    return encode_transaction_bytes(
        canonical_json_text({"metadata": tx["metadata"], "payload": tx["payload"]})
    )


def canonical_transaction_size_bytes(tx: dict) -> int:
    tx_dict = format_dictionary(
        {
            "metadata": deepcopy(tx.get("metadata", {})),
            "payload": deepcopy(tx.get("payload", {})),
        }
    )
    return len(encode_wire(tx_dict, vm_profile=VM_EXECUTION_MODE).encode("utf-8"))


INVALID_BALANCE = "Sender balance is not a number."
INSUFFICIENT_FEE_BALANCE = (
    "Transaction sender's balance cannot cover the chi_supplied fee reservation"
)

ADMISSION_CACHE_MAX_ENTRIES = 32_768
ADMISSION_CACHE_MAX_BYTES = 128 * 1024 * 1024


def create_transaction_admission_cache(chain_id: str):
    return xian_vm_core.TransactionAdmissionCache(
        chain_id,
        max_entries=ADMISSION_CACHE_MAX_ENTRIES,
        max_bytes=ADMISSION_CACHE_MAX_BYTES,
        check_transfer_amount=False,
    )


def admission_cache_for_chain(cache, chain_id):
    return cache if cache is not None and cache.chain_id == chain_id else None


def check_enough_chi(balance: int | ContractingDecimal, chi_per_tau: int, chi_supplied: int):
    """Cover the fee reservation. Execution checks the contract's spending."""
    if type(balance) is not int and not isinstance(balance, ContractingDecimal):
        raise TransactionException(INVALID_BALANCE)
    if isinstance(balance, ContractingDecimal):
        # Match the VM's exact comparison even when balance * rate would
        # exceed the range of a ContractingDecimal.
        balance, denominator = fix_precision(balance).as_integer_ratio()
        chi_supplied *= denominator
    if balance * chi_per_tau < chi_supplied:
        raise TransactionException(INSUFFICIENT_FEE_BALANCE)


def validate_transaction_after_static(
    client,
    nonce_storage,
    tx,
    *,
    fee_policy=None,
    wire_bytes=0,
):
    payload = tx["payload"]
    validate_nonce(payload["nonce"], nonce_storage.get_nonce(payload["sender"]))
    if fee_policy is not None:
        fee_policy.validate_tx(tx, wire_bytes=wire_bytes)
        if not fee_policy.require_chi_balance:
            return

    # A failed storage read says nothing about the sender's ability to pay.
    balance = client.get_var(
        contract="currency",
        variable="balances",
        arguments=[payload["sender"]],
    )
    try:
        chi_rate = chain_chi_rate(client)
    except ValueError as e:
        raise TransactionException(f"Failed to get chi cost: {e}") from e

    chi_supplied = payload["chi_supplied"]
    check_enough_chi(
        0 if balance is None else balance,
        chi_rate,
        0 if chi_supplied is None else chi_supplied,
    )


def validate_raw_tx_size(raw_tx: bytes, max_raw_tx_bytes: int | None) -> None:
    if max_raw_tx_bytes is not None and len(raw_tx) > max_raw_tx_bytes:
        raise TransactionException(
            f"Transaction exceeds maximum configured size of {max_raw_tx_bytes} bytes"
        )


def _decode_account_candidate(raw_tx, chain_id, cache, remaining):
    tx = cache.account_document(raw_tx) if cache is not None else None
    if tx is None:
        tx = xian_vm_core.decode_account_candidate(raw_tx, chain_id)
    if remaining is not None and tx["payload"]["chi_supplied"] > remaining:
        return None
    return tx


def decode_and_validate_transaction_static_bytes(
    raw_tx: bytes,
    *,
    chain_id: str,
    max_raw_tx_bytes: int | None = None,
    admission_cache=None,
    proposal_chi_remaining: int | None = None,
    account_registry=None,
) -> dict | None:
    validate_raw_tx_size(raw_tx, max_raw_tx_bytes)
    admission_cache = admission_cache_for_chain(admission_cache, chain_id)
    try:
        if raw_tx.startswith(ACCOUNT_PREFIXES):
            if account_registry is None:
                raise TransactionException("Hybrid transactions require trusted account state")
            tx = _decode_account_candidate(
                raw_tx, chain_id, admission_cache, proposal_chi_remaining
            )
        elif proposal_chi_remaining is not None:
            tx = xian_vm_core.decode_transaction_for_proposal(
                raw_tx, chain_id, proposal_chi_remaining, admission_cache
            )
        elif admission_cache is not None:
            tx = admission_cache.decode(raw_tx)
        else:
            tx = xian_vm_core.decode_and_validate_transaction(raw_tx, chain_id)
        if account_registry is not None and tx is not None:
            account_registry.authorize(tx, raw_tx)
        return tx
    except ValueError as exc:
        raise TransactionException(str(exc)) from exc


def format_dictionary(d: dict) -> dict:
    return _format_value(d)


def _format_value(value):
    if isinstance(value, dict):
        items = []
        for key, item in value.items():
            assert isinstance(key, str), "Non-string key types not allowed."
            items.append((key, _format_value(item)))
        return dict(sorted(items))
    if isinstance(value, list):
        return [_format_value(item) for item in value]
    return value

"""Only explicit private fee frames can enter the account-free path."""

from hashlib import sha3_256

import xian_vm_core

from xian.exceptions import TransactionException
from xian.matrict import POOL
from xian.utils.tx import validate_raw_tx_size

PREFIXES = (b"XPF1", b"XPF2")


def check(app, raw, *, max_bytes=None):
    """The native checker verifies the exact frame, committed ring and fee.

    Sender is an internal queue slot for the first serial. No account is
    selected, looked up or authorized by this value.
    """
    validate_raw_tx_size(raw, max_bytes)
    fees = app.tx_fee_policy
    if not (app.strict_accounts and fees.meter_execution and fees.charge_fees):
        raise TransactionException("Private fees require strict accounts and paid metering")
    try:
        tx = describe(raw, app.chain_id)
        fees.validate_tx(tx, wire_bytes=len(raw))
        _, _, claims = xian_vm_core.private_fee_admission(
            raw, app.chain_id, *app.client.raw_driver.committed_storage()
        )
    except ValueError as exc:
        raise TransactionException(str(exc)) from exc
    return tx, claims


def describe(raw, chain_id):
    """Read-only projection for indexing. No authentication or release of funds."""
    chi, action = xian_vm_core.private_fee_description(raw)
    # First serial follows the 12-byte header, record tag, digest and 100 references.
    identity = "private-fee/" + sha3_256(raw[465:497]).hexdigest()
    return {
        "metadata": {"private_fee_v1": sha3_256(raw).hexdigest()},
        "payload": {
            "sender": identity,
            "nonce": 0,
            "chi_supplied": chi,
            "chain_id": chain_id,
            "contract": POOL,
            "function": action,
            "kwargs": {},
        },
    }

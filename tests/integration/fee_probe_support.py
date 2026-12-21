"""Shared fee-probe processor setup for the paid-execution integration tests."""

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from contracting.storage.driver import Driver

from schedule_support import genesis_schedule

from xian.execution_policy import EXECUTION_POLICY_KEY
from xian.fee_policy import TxFeePolicy
from xian.processor import TxProcessor
from xian.utils.tx import transaction_bytes

ROOT = Path(__file__).resolve().parents[3]
PROBE = """import currency
value = Variable()
@export
def record():
    value.set(123)
    return currency.balance_of(address=ctx.caller)
@export
def spend(amount: decimal, fail: bool = False):
    value.set(456)
    currency.transfer_from(amount=amount, to='recipient', main_account=ctx.caller)
    assert not fail, 'deliberate failure'
"""
RATE = """S = Hash()
@export
def set_value(new_value: int):
    S['value'] = new_value
"""


# The share (in percent) of the budget left unused that a paid transaction
# is charged (xian-vm-core settlement::UNUSED_CHI_CHARGE_PERCENT).
UNUSED_CHI_CHARGE_PERCENT = 50


def charged_chi(budget: int, used: int) -> int:
    """A paid receipt's ``chi_used``: the chi used plus the unused-chi charge,
    half of the budget left unused, rounded down (revision 14). Fee rewards
    are paid on ``used`` alone; the charge is burned."""
    return used + max(budget - used, 0) * UNUSED_CHI_CHARGE_PERCENT // 100


def paid_out_chi(result, rate: int) -> int:
    """The chi whose fee ``result`` paid out. The probe chains split fees
    1/0/0/0, so the one validator's reward is that chi's worth."""
    reward = result["rewards"]["validator_reward"]["validator"]
    return round(Decimal(str(reward)) * rate)


def make_processor(home, *, balance=100, rate=100):
    driver = Driver(vm_profile="xian_vm_v2", storage_home=home)
    driver.set_contract_from_source(
        "currency", (ROOT / "xian-configs/contracts/currency.s.py").read_text()
    )
    driver.set_contract_from_source("con_probe", PROBE)
    driver.set_contract_from_source("chi_cost", RATE)
    for account in ("alice", "bob"):
        driver.set(f"currency.balances:{account}", balance)
        driver.set(f"currency.approvals:{account}:con_probe", 100)
    driver.set("chi_cost.S:value", rate)
    driver.set("foundation.owner", "foundation")
    driver.set("validators.active_validators", ["validator"])
    driver.set("rewards.S:value", [1, 0, 0, 0])
    driver.set(EXECUTION_POLICY_KEY, genesis_schedule())
    driver.commit()
    client = SimpleNamespace(raw_driver=driver, get_var=driver.get_var)
    return TxProcessor(client=client, protocol=1)


def tx(*, sender="alice", contract="con_probe", function="record", kwargs=None, budget=1000):
    return {
        "payload": {
            "sender": sender,
            "contract": contract,
            "function": function,
            "kwargs": kwargs or {},
            "nonce": 0,
            "chi_supplied": budget,
        },
        "metadata": {"signature": sender + function},
        "b_meta": {"nanos": 1_000_000_000, "height": 1, "hash": "ab", "chain_id": "local"},
    }


def process(processor, transaction, *, policy=None):
    """The block executor's response for ``transaction`` alone in a block."""
    [response] = processor.process_block(
        [transaction],
        [transaction_bytes(transaction)],
        fee_policy=policy or TxFeePolicy.paid_metered(),
    )
    return response

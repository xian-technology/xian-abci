"""Developer rewards follow the chi each called contract actually used.

A transaction that calls into another contract pays both developers, in
proportion to the per-contract costs the VM reports. Without those costs
the whole developer share would go to the entry contract's developer.
"""

import pytest
from contracting.local import BUILTIN_SUBMISSION_SOURCE_PATH
from fee_probe_support import make_processor, process, tx
from xian_runtime_types.decimal import ContractingDecimal

LEAF = """@export
def work(n: int):
    total = 0
    for i in range(n):
        total += i
    return total
"""

ROOT_CONTRACT = """import con_leaf
@export
def run(n: int):
    return con_leaf.work(n=n)
"""


def _developer_rewards(tmp_path, n):
    processor = make_processor(tmp_path)
    driver = processor.client.raw_driver
    try:
        driver.set_contract_from_source("con_leaf", LEAF, developer="leaf_dev")
        driver.set_contract_from_source("con_root", ROOT_CONTRACT, developer="root_dev")
        driver.set("rewards.S:value", [0, 0, 0, 1])
        driver.commit()

        response = process(
            processor,
            tx(contract="con_root", function="run", kwargs={"n": n}, budget=5000),
        )
        result = response["tx_result"]
        assert result["status"] == 0, result
        return result["rewards"]["developer_reward"]
    finally:
        driver.close()


def test_called_contract_developer_shares_the_developer_reward(tmp_path):
    paid = _developer_rewards(tmp_path, 200)

    assert set(paid) == {"leaf_dev", "root_dev"}
    # The loop runs in con_leaf, so its developer earns the larger share.
    assert paid["leaf_dev"] > paid["root_dev"] > 0


@pytest.mark.parametrize(
    "recipient, valid",
    [
        ("é" * 247, False),
        ("é" * 246 + "x", True),
        ("a" * 64, True),
        ("a" * 63 + "B", False),
        ("a" * 64 + " ", False),
        ("a.b", False),
        ("a:b", False),
        ("con_vault", True),
        ("a" * 63 + "Z", True),
    ],
)
def test_developer_change_matches_currency_and_preserves_payouts(tmp_path, recipient, valid):
    processor = make_processor(tmp_path, balance=1000)
    with processor.client.raw_driver as driver:
        driver.set_contract_from_source("submission", BUILTIN_SUBMISSION_SOURCE_PATH.read_text())
        driver.set_contract_from_source("con_leaf", LEAF, developer="alice")
        driver.set_contract_from_source("con_root", ROOT_CONTRACT, developer="root_dev")
        quarter = ContractingDecimal("0.25")
        driver.set("rewards.S:value", [quarter, 0, quarter, quarter * 2])
        driver.commit()

        def call(target, function, sender="alice", **kwargs):
            request = tx(
                sender=sender, contract=target, function=function, kwargs=kwargs, budget=5000
            )
            return process(processor, request)["tx_result"]

        validation = call("currency", "validate_account", account=recipient)
        change = call(
            "submission", "change_developer", contract="con_leaf", new_developer=recipient
        )
        assert validation["status"] == int(not valid)
        expected = recipient if valid else "alice"
        before = {
            key: driver.get(f"currency.balances:{key}") or 0
            for key in ("validator", "foundation", "root_dev", expected)
        }
        result = call("con_root", "run", sender="bob", n=200)
        assert result["status"] == 0
        rewards = result["rewards"]
        assert rewards and set(rewards["developer_reward"]) == {"root_dev", expected}
        assert change["status"] == validation["status"]
        assert driver.get("con_leaf.__developer__") == expected
        for account, bucket in (
            ("validator", "validator"),
            ("foundation", "foundation"),
            ("root_dev", "developer"),
            (expected, "developer"),
        ):
            paid = rewards[f"{bucket}_reward"][account]
            assert paid > 0
            assert driver.get(f"currency.balances:{account}") == before[account] + paid

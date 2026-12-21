"""Compare native batch input preparation against individual VM calls."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from contracting.local import ContractingClient
from xian_vm_core import BlockExecutor

from xian.account_registry import POLICY_KEY, is_registry_transaction
from xian.fee_policy import ChiMinimums, TxFeePolicy
from xian.processor import TxProcessor
from xian.utils.tx import transaction_bytes


def _individual_executor(*args, **kwargs):
    executor = BlockExecutor(*args, **kwargs)

    def add_batch(admitted, *, transition_chi, minimums, admission_cache):
        costs = ChiMinimums(*minimums) if minimums else None
        for tx, raw in admitted:
            minimum = costs.required(len(raw)) if costs else 0
            if is_registry_transaction(tx):
                executor.add_account_transition(raw, transition_chi(), minimum_chi=minimum)
            else:
                executor.add(raw, minimum_chi=minimum)

    return SimpleNamespace(add_batch=add_batch, run_receipts=executor.run_receipts)


def _transaction(sender, contract, function, kwargs, metadata):
    return {
        "payload": {
            "contract": contract,
            "function": function,
            "kwargs": kwargs,
            "sender": sender,
            "chi_supplied": 1000,
            "chain_id": "local",
            "nonce": 1,
        },
        "metadata": metadata,
        "b_meta": {"height": 5, "hash": "ab", "chain_id": "local", "nanos": 12},
    }


def _run(home):
    client = ContractingClient(vm_profile="xian_vm_v2", storage_home=home)
    driver = client.raw_driver
    try:
        processor = TxProcessor(client, protocol=1)
        policy = replace(TxFeePolicy.paid_metered(), minimums=ChiMinimums(200, 8))
        transition = _transaction(
            "ab" * 32,
            "_accounts",
            "rotate",
            {"record": {"epoch": 1}},
            {"tx_format": "xian_account_v1", "auth": {"signature": "proof"}},
        )
        call = _transaction("cd" * 32, "con_x", "read", {}, {"signature": "signature"})
        txs = [transition, call]
        wires = [transaction_bytes(tx) for tx in txs]
        driver.set_contract_from_source("con_x", "@export\ndef read():\n    return block_num\n")
        driver.set(POLICY_KEY, {"version": 2, "transition_chi": 300})
        driver.set("chi_cost.S:value", 1)
        for tx in txs:
            driver.set("currency.balances:" + tx["payload"]["sender"], 5000)
        driver.commit()
        with pytest.raises(ValueError, match="zip"):
            processor.process_block(txs[:1], [], fee_policy=policy)
        assert not driver.pending_stored_items()
        receipts = processor.process_block(txs, wires, fee_policy=policy)
        assert [r["tx_result"]["status"] for r in receipts] == [0, 0]
        assert receipts[0]["tx_result"]["chi_used"] == 650
        assert receipts[1]["tx_result"]["result"] == 5
        return receipts, driver.pending_stored_items()
    finally:
        client.close()


def test_batch_and_individual_calls_match_across_independent_stores(tmp_path, monkeypatch):
    actual = _run(tmp_path / "batch")
    monkeypatch.setattr("xian.processor.BlockExecutor", _individual_executor)
    assert _run(tmp_path / "individual") == actual

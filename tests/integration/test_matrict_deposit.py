"""Exercise the shipped host, compiled canonical pool, and native currency together."""

import base64
import json
from pathlib import Path

from contracting.local import ContractingClient
from xian_runtime_types.encoding import decode_wire_numbers

from schedule_support import genesis_schedule

from xian.execution_policy import EXECUTION_POLICY_KEY
from xian.matrict import FLAG, ID, POOL
from xian.simulator import TransactionSimulator

CHAIN = "xian-matrict-local-26f3db9a1c189d34"
POOL_ID = "0e371b615b094e5c8b5b3a45c251b8970d0fee65598d0c200b923d6774d7781a"
RECORD = (Path(__file__).parents[1] / "fixtures/matrict/deposit.b64").read_text().strip()


def test_real_two_note_deposit_checks_openings_and_rolls_back_invalid_note(tmp_path):
    sources = Path(__file__).resolve().parents[3] / "xian-configs/contracts"
    client = ContractingClient(storage_home=tmp_path, vm_profile="xian_vm_v2")
    try:
        driver = client.raw_driver
        sender = "ab" * 32
        for name in ("currency", POOL):
            driver.set_contract_from_source(name, (sources / f"{name}.s.py").read_text())
        for field in ("escrow_atoms", "serial_count", "note_count"):
            driver.set(f"{POOL}.{field}", 0)
        driver.set(f"currency.balances:{sender}", 10000)
        driver.set(f"currency.approvals:{sender}:{POOL}", 1000)
        driver.set("chi_cost.S:value", 20)
        driver.set(ID, POOL_ID)
        driver.set(EXECUTION_POLICY_KEY, genesis_schedule())
        driver.commit()
        simulator = TransactionSimulator(client=client, chain_id=CHAIN)

        def run(record):
            body = {
                "sender": sender,
                "contract": POOL,
                "function": "deposit",
                "kwargs": {"record": record},
            }
            return simulator.simulate_encoded_transaction(
                json.dumps(body, separators=(",", ":")).encode().hex(), max_chi=200_000
            )

        disabled = run(RECORD)
        assert disabled["status"] == 1 and "disabled" in str(disabled["result"])
        driver.set(FLAG, True)
        driver.commit()
        ok = run(RECORD)
        assert ok["status"] == 0, ok["result"]
        writes = {r["key"]: r["value"] for r in ok["state"]}
        assert writes[f"{POOL}.note_count"] == 2 and writes[f"{POOL}.escrow_atoms"] > 0
        assert decode_wire_numbers(writes[f"currency.balances:{POOL}"]) > 0
        assert [writes[f"{POOL}.deliveries:{i}"]["output_index"] for i in range(2)] == [0, 1]
        assert all(len(base64.b64decode(writes[f"{POOL}.notes:{i}"])) == 8064 for i in range(2))
        assert ok["chi_used"] > 4_000
        # The same wire record with one changed opening still parses, but the
        # native mint check must fail before it can transfer currency or append notes.
        broken = bytearray(base64.b64decode(RECORD))
        broken[-1] ^= 1
        rejected = run(base64.b64encode(broken).decode())
        assert rejected["status"] == 1
        assert all(not row["key"].startswith(f"{POOL}.") for row in rejected["state"])
        assert driver.value_from_disk(f"{POOL}.note_count") == 0

        # Same verified writes as the paid deposit. The checkpoint path must
        # restore a populated ledger while fresh genesis still requires zero.
        from xian.execution_policy import validate_genesis_execution_policy
        from xian.evidence_policy import EVIDENCE_POLICY_KEY, EvidencePolicy
        from xian.state_export import export_state, load_exported_state, import_state
        from xian.state_root import compute_driver_state_root
        from xian.utils.block import stage_latest_block
        import pytest

        for k, v in writes.items():
            driver.set(k, decode_wire_numbers(v))
        driver.set(EXECUTION_POLICY_KEY, genesis_schedule())
        driver.set(EVIDENCE_POLICY_KEY, EvidencePolicy.seed(7, nanos=9).to_state())
        driver.set(
            "__fee_policy",
            {"tx_fee_mode": "paid_metered", "max_tx_chi": 200000, "max_block_chi": 500000},
        )
        driver.set("__runtime_features.zk", False)
        driver.set("_accounts.policy", {"version": 2, "transition_chi": 1000})
        driver.set("validators.consensus_key_type", "ml_dsa_65")
        driver.commit()
        committed_root = compute_driver_state_root(driver)
        driver.set(ID, "aa" * 32)
        driver.commit()
        assert compute_driver_state_root(driver) != committed_root
        driver.set(ID, POOL_ID)
        stage_latest_block(driver, block_hash=committed_root, height=1, nanos=9)
        driver.commit()
        state = load_exported_state(
            export_state(output_dir=tmp_path / "out", storage_home=driver.storage_home)
        )
        assert {"key": ID, "value": POOL_ID} in state["genesis"]
        with pytest.raises(ValueError, match="must start empty"):
            validate_genesis_execution_policy(state)
        target = tmp_path / "recovered"
        import_state(exported_state=state, storage_home=target)
        from contracting.storage.driver import Driver

        with Driver(vm_profile="xian_vm_v2", storage_home=target) as restored:
            assert compute_driver_state_root(restored) == committed_root
            assert restored.get(ID) == POOL_ID
            assert restored.get(f"{POOL}.notes:1") == writes[f"{POOL}.notes:1"]
        for r in state["genesis"]:
            if r["key"].startswith(f"{POOL}.used_keys:"):
                r["value"] = False
                break
        with pytest.raises(ValueError, match="checkpoint note key"):
            validate_genesis_execution_policy(state, checkpoint=True)
    finally:
        client.close()


def test_private_genesis_pins_the_shipped_canonical_contracts():
    import hashlib

    from xian_compiler_core import compile_contract_artifact

    from xian.matrict import CURRENCY_HASH, SOURCE_HASH

    sources = Path(__file__).resolve().parents[3] / "xian-configs/contracts"
    for name, expected in ((POOL, SOURCE_HASH), ("currency", CURRENCY_HASH)):
        artifact = compile_contract_artifact(name, (sources / f"{name}.s.py").read_text())
        assert hashlib.sha256(artifact["source"].encode()).hexdigest() == expected, name

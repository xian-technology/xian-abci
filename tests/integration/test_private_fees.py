"""Use the matching xian-js scripts/private-fees/vectors.mjs offline corpus."""

import base64
import hashlib
import json
import os
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
import xian_vm_core
from contracting.local import ContractingClient
from xian_runtime_types.decimal import ContractingDecimal

from xian.account_registry import POLICY_KEY, RECORD_PREFIX
from xian.exceptions import TransactionException
from xian.fee_policy import TxFeePolicy
from xian.matrict import FLAG, ID, POOL, PRIVATE_FEES
from xian.methods.batch_admission import BatchAdmission, admit_decided
from xian.methods.check_tx import _admit
from xian.nonce import NonceStorage
from xian.perf import NoopPerfTracker
from xian.processor import TxProcessor

SINGLE = POOL + ".single_proof_fees_v2"
CHAIN = "wire-lab"
BALANCE = "currency.balances:" + POOL
DESTINATION = "currency.balances:" + "cd" * 32


def seed(driver, corpus):
    sources = Path(__file__).resolve().parents[3] / "xian-configs/contracts"
    for name in ("currency", POOL):
        driver.set_contract_from_source(name, (sources / f"{name}.s.py").read_text())
    history = json.loads((corpus / "history.json").read_text())
    a = json.loads((corpus / "account.json").read_text())
    driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
    driver.set(RECORD_PREFIX + a["sender"], a["record"])
    driver.set("currency.balances:" + a["sender"], 10000)
    driver.set("chi_cost.S:value", 500)
    driver.set("foundation.owner", "foundation")
    driver.set("validators.active_validators", ["validator"])
    driver.set("rewards.S:value", [ContractingDecimal(v) for v in ("0.5", "0.1", "0.2", "0.2")])
    driver.set(FLAG, True)
    driver.set(PRIVATE_FEES, True)
    driver.set(SINGLE, True)
    driver.set(ID, "a1" * 32)
    count = len(history["notes"])
    driver.set(BALANCE, count * 250)
    driver.set(POOL + ".escrow_atoms", count * 25_000_000_000)
    driver.set(POOL + ".note_count", count)
    driver.set(POOL + ".serial_count", 0)
    for i, row in enumerate(history["notes"]):
        driver.set(f"{POOL}.notes:{i}", row["note"])
        driver.set(f"{POOL}.deliveries:{i}", row["delivery"])
        key = hashlib.sha3_256(base64.b64decode(row["note"])[:3584]).hexdigest()
        driver.set(f"{POOL}.used_keys:{key}", True)
    driver.commit()
    return count


@pytest.fixture
def app(tmp_path):
    if not os.environ.get("XIAN_FEE_CORPUS"):
        pytest.skip("set XIAN_FEE_CORPUS to the generated SDK corpus")
    corpus = Path(os.environ["XIAN_FEE_CORPUS"])
    client = ContractingClient(storage_home=tmp_path, vm_profile="xian_vm_v2")
    try:
        count = seed(client.raw_driver, corpus)
        yield SimpleNamespace(
            client=client,
            strict_accounts=True,
            chain_id=CHAIN,
            max_tx_bytes=4 * 1024 * 1024,
            nonce_storage=NonceStorage(client),
            account_proof_cache=None,
            profiler=NoopPerfTracker(),
            transaction_admission_cache=None,
            tx_fee_policy=TxFeePolicy.paid_metered(),
            current_block_meta={
                "height": 1,
                "nanos": 1_000_000_000,
                "hash": "ab" * 32,
                "chain_id": CHAIN,
            },
            tx_processor=TxProcessor(client, protocol=1),
            length=count,
            check_tx_rejections=Counter(),
            raw=lambda name: (corpus / name).read_bytes(),
        )
    finally:
        client.close()


def decide(app, raws):
    return admit_decided(app, raws, lambda raw, tx, error: str(error))


def execute(app, entries):
    return app.tx_processor.process_block(
        [entry["tx"] for entry in entries],
        [entry["tx_bytes"] for entry in entries],
        fee_policy=app.tx_fee_policy,
        admitted_wire=True,
    )


def changes(result):
    tx = result["tx_result"]
    assert tx["status"] == 0, tx["result"]
    return {row["key"]: row["value"] for row in tx["state"]}


def test_live_private_fee(app):
    raw = app.raw("0.private")
    slot = _admit(app, raw)
    assert slot.sender.startswith("private-fee/") and slot.nonce == 0
    packed, _ = xian_vm_core.select_proposal(
        [raw, raw], BatchAdmission(app, preparing=True), 1_000_000, []
    )
    assert packed == [raw]
    entries = decide(app, [raw, raw])
    assert "error" in entries[1]
    result, conflict = execute(app, [entries[0], entries[0]])
    assert conflict["tx_result"]["status"] == 1 and not conflict["tx_result"]["state"]
    writes = changes(result)
    assert writes[BALANCE] == app.length * 250 - 180
    assert writes[POOL + ".escrow_atoms"] == (app.length * 250 - 180) * 100_000_000
    assert writes[POOL + ".note_count"] == app.length + 3
    assert writes[POOL + ".serial_count"] == 4
    assert writes["currency.balances:foundation"] == 36
    assert writes["currency.balances:validator"] == 126
    assert not any(slot.sender in k or k.startswith("_accounts.") for k in writes)
    app.client.raw_driver.commit()
    with pytest.raises(TransactionException):
        _admit(app, raw)


def test_net_withdrawal(app):
    raw = app.raw("1.private")
    (tx,) = execute(app, decide(app, [raw]))
    writes = changes(tx)
    assert writes[DESTINATION] == 200
    assert writes[BALANCE] == app.length * 250 - 290
    assert writes[POOL + ".escrow_atoms"] == (app.length * 250 - 290) * 100_000_000
    assert writes[POOL + ".serial_count"] == 2
    assert writes[POOL + ".note_count"] == app.length + 1
    assert tx["tx_result"]["chi_used"] == 45000


def test_invalid_and_mixed_records_never_charge_pool(app):
    raw = app.raw("0.private")
    cross = app.raw("2.private")
    bad = [raw[:12], raw + b"x", raw[:97253] + cross[97253:], raw[:12] + raw[97253:], raw[12:97253]]
    for i in [4, 12, 100, 480, 50000, 97252, 97253, 120000, -10524, -1]:
        wrong = bytearray(raw)
        wrong[i] ^= 1
        bad.append(bytes(wrong))
    for other in bad:
        with pytest.raises(TransactionException):
            _admit(app, other)
    assert all("error" in e for e in decide(app, bad))
    for key, value in [
        (FLAG, False),
        (PRIVATE_FEES, None),
        (ID, "a2" * 32),
        ("chi_cost.S:value", 501),
        (BALANCE, 0),
        (POOL + ".escrow_atoms", 0),
    ]:
        app.client.raw_driver.set(key, value)
        with pytest.raises(TransactionException):
            _admit(app, raw)
        app.client.raw_driver.rollback()
    app.chain_id = "other"
    with pytest.raises(TransactionException):
        _admit(app, raw)
    assert app.client.raw_driver.get(BALANCE) == app.length * 250


def test_public_comparison(app):
    for i in [0, 1]:
        raw = app.raw(f"{i}.public")
        assert _admit(app, raw).code == 0
        (result,) = execute(app, decide(app, [raw]))
        changes(result)
        app.client.raw_driver.rollback()


def test_private_fees_genesis_opt_in():
    from native_matrict_helpers import pool_genesis

    from xian.execution_policy import validate_genesis_execution_policy

    for enabled in (False, True):
        initial, _ = pool_genesis(private_fees=enabled)
        validate_genesis_execution_policy(initial)
        assert all(r["key"] != SINGLE for r in initial["abci_genesis"]["genesis"])
        rows = initial["abci_genesis"]["genesis"]
        assert [row["value"] for row in rows if row["key"] == PRIVATE_FEES] == (
            [True] if enabled else []
        )


def test_single_activation():
    from native_matrict_helpers import pool_genesis

    from xian.execution_policy import validate_genesis_execution_policy

    with pytest.raises(ValueError):
        pool_genesis(single_proof_fees=True)
    initial, _ = pool_genesis(private_fees=True, single_proof_fees=True)
    validate_genesis_execution_policy(initial)
    rows = initial["abci_genesis"]["genesis"]
    assert [r["value"] for r in rows if r["key"] == SINGLE] == [True]


@pytest.mark.parametrize("tx_id", [0, 2])
def test_single_settlement(app, tx_id):
    raw = app.raw(f"{tx_id}.single")
    assert len(raw) == 97253
    assert _admit(app, raw).sender.startswith("private-fee/")
    entries = decide(app, [raw, app.raw(f"{tx_id}.private"), raw])
    assert "error" in entries[1] and "error" in entries[2]
    result, conflict = execute(app, [entries[0], entries[0]])
    assert conflict["tx_result"]["status"] == 1 and not conflict["tx_result"]["state"]
    writes = changes(result)
    assert result["tx_result"]["chi_used"] == 45000
    assert writes[BALANCE] == app.length * 250 - 90
    assert writes[POOL + ".escrow_atoms"] == (app.length * 250 - 90) * 100_000_000
    assert writes[POOL + ".note_count"] == app.length + 2
    assert writes[POOL + ".serial_count"] == 2
    assert writes["currency.balances:foundation"] == 18
    assert writes["currency.balances:validator"] == 63
    assert DESTINATION not in writes


def test_single_authority_and_activation(app):
    raw = app.raw("0.single")
    _admit(app, raw)
    for i in [3, 4, 12, 16, 76, 512, 530, 9900, 35000, 97252]:
        with pytest.raises(TransactionException):
            _admit(app, raw[:i] + bytes([raw[i] ^ 1]) + raw[i + 1 :])
    driver = app.client.raw_driver
    for field in [PRIVATE_FEES, SINGLE]:
        driver.set(field, False)
        with pytest.raises(TransactionException):
            _admit(app, raw)
        driver.rollback()
    assert _admit(app, raw).code == 0


@pytest.mark.parametrize("kind", ["private", "single"])
def test_committed_ledger_and_restart(tmp_path, kind):
    import asyncio

    from abci_node import AbciNode, node_constants
    from native_matrict_helpers import pool_genesis, signed

    from abci.malachite.v1.types_pb2 import RequestPrepareProposal, ResponseProcessProposal

    if not os.environ.get("XIAN_FEE_CORPUS"):
        pytest.skip("set XIAN_FEE_CORPUS to the generated SDK corpus")
    corpus = Path(os.environ["XIAN_FEE_CORPUS"])
    initial, keys = pool_genesis(
        private_fees=True, single_proof_fees=True, chain_id=CHAIN, pool_id="a1" * 32
    )
    constants = node_constants(tmp_path, initial)
    count = len(list(corpus.glob("*.deposit")))
    assert count >= 100

    def sign(n, c, f, kw):
        return signed(keys, n, c, f, kw, chain_id=CHAIN, chi=10000)

    async def run():
        node = await AbciNode(constants).start()
        raw = (corpus / ("0." + kind)).read_bytes()
        exit_tx = (corpus / "1.private").read_bytes()
        try:
            await node.init_chain()
            approval = sign(0, "currency", "approve", {"to": POOL, "amount": count * 500})
            txs = [approval] + [
                sign(i + 1, POOL, "deposit", {"record": (corpus / f"{i}.deposit").read_text()})
                for i in range(count)
            ]
            height = 1
            for offset in range(0, len(txs), 100):
                part = txs[offset : offset + 100]
                assert (
                    await node.process_proposal(height, part)
                ).status == ResponseProcessProposal.ACCEPT
                block = await node.finalize_block(height, part)
                for r in block.tx_results:
                    assert r.code == 0, r.log
                await node.commit()
                height += 1
            resp = await node.app.check_tx(raw)
            assert resp.code == 0, resp.log
            prepared = await node.app.prepare_proposal(
                RequestPrepareProposal(max_tx_bytes=1_000_000, txs=[raw, raw, exit_tx])
            )
            assert list(prepared.txs) == [raw, exit_tx]
            assert (
                await node.process_proposal(height, [raw, raw])
            ).status == ResponseProcessProposal.REJECT
            assert (
                await node.process_proposal(height, prepared.txs)
            ).status == ResponseProcessProposal.ACCEPT
            block = await node.finalize_block(height, prepared.txs)
            assert [r.code for r in block.tx_results] == [0, 0]
            await node.commit()
            assert node.app.nonce_storage.get_nonce(resp.sender) is None
        finally:
            await node.stop()
        node = await AbciNode(constants).start()
        try:
            driver = node.app.client.raw_driver
            assert driver.get(POOL + ".serial_count") == (6 if kind == "private" else 4)
            assert driver.get(POOL + ".note_count") == count * 2 + (4 if kind == "private" else 3)
            assert driver.get(DESTINATION) == 200
            assert driver.get(BALANCE) == count * 500 - (470 if kind == "private" else 380)
            assert (await node.app.check_tx(raw)).code != 0
            assert (await node.app.check_tx(exit_tx)).code != 0
        finally:
            await node.stop()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["private", "single"])
def test_warm_verification_is_never_an_admission_decision(app, kind):
    driver = app.client.raw_driver
    raw = app.raw("0." + kind)
    slot = _admit(app, raw)
    first = int.from_bytes(raw[65:69], "little")
    key = f"{POOL}.notes:{first}"
    serial = raw[465:497].hex()
    public_key = raw[529 : 529 + 3584]
    used = f"{POOL}.used_keys:{hashlib.sha3_256(public_key).hexdigest()}"
    for field, value in [
        (key, driver.get(f"{POOL}.notes:{(first + 1) % app.length}")),
        (used, True),
        (f"{POOL}.serials:{serial}", True),
    ]:
        driver.set(field, value)
        with pytest.raises(TransactionException):
            _admit(app, raw)
        driver.rollback()
        assert _admit(app, raw) == slot


@pytest.mark.skipif(not os.environ.get("XIAN_REPLAY_BIN"), reason="requires matching replay binary")
def test_independent_native_replay(tmp_path):
    import asyncio

    from native_matrict_helpers import pool_genesis, signed
    from test_native_accounts import history

    if not os.environ.get("XIAN_FEE_CORPUS"):
        pytest.skip("generate the sibling JS private fee fixture")
    corpus = Path(os.environ["XIAN_FEE_CORPUS"])
    initial, keys = pool_genesis(
        private_fees=True, single_proof_fees=True, chain_id=CHAIN, pool_id="a1" * 32
    )

    async def run():
        async with history(tmp_path, initial) as chain:
            count = len(list(corpus.glob("*.deposit")))
            txs = [
                signed(
                    keys,
                    0,
                    "currency",
                    "approve",
                    {"to": POOL, "amount": count * 500},
                    chain_id=CHAIN,
                )
            ]
            txs.extend(
                signed(
                    keys,
                    i + 1,
                    POOL,
                    "deposit",
                    {"record": (corpus / f"{i}.deposit").read_text()},
                    chain_id=CHAIN,
                    chi=10000,
                )
                for i in range(count)
            )
            for i in range(0, len(txs), 100):
                await chain.block(txs[i : i + 100])
            pay = (corpus / "0.private").read_bytes()
            withdrawal = (corpus / "1.private").read_bytes()
            single = (corpus / "2.single").read_bytes()
            same_notes = (corpus / "2.private").read_bytes()
            await chain.block(
                [pay, withdrawal, single],
                rejected=[
                    [pay, pay],
                    [pay[:-1]],
                    [single, single],
                    [same_notes, single],
                    [single, same_notes],
                    [single[:-1]],
                ],
            )
            await chain.block([], rejected=[[pay], [withdrawal], [single], [same_notes]])

    asyncio.run(run())


@pytest.mark.parametrize("op", ["transfer", "withdraw", "single"])
def test_wallet_engine_binary_output(app, op):
    raw = app.raw("engine-" + op)
    assert _admit(app, raw).code == 0
    (tx,) = execute(app, decide(app, [raw]))
    writes = changes(tx)
    assert writes[POOL + ".serial_count"] == (4 if op == "transfer" else 2)
    if op == "withdraw":
        assert writes[DESTINATION] == 200


def test_private_authorizations_cannot_be_rewrapped_as_public_spends(app):
    # Feed the post-admission processor a regular, otherwise valid account
    # call containing each detached body. The pool must reject note signatures.
    frame = app.raw("0.private")
    for record, template in [
        (frame[12:97253], "0.public"),
        (frame[97253:], "1.public"),
        (app.raw("1.private")[12:], "1.public"),
        (app.raw("0.single")[12:], "0.public"),
    ]:
        original = app.raw(template)
        (normal,) = decide(app, [original])
        assert original[3406:3411] == record[:5]
        substituted = original[:3406] + record + original[3406 + len(record) :]
        normal["tx_bytes"] = substituted
        (response,) = execute(app, [normal])
        tx = response["tx_result"]
        assert tx["status"] == 1 and "authorization" in str(tx["result"]).lower()
        assert not any(
            row["key"].startswith(POOL + ".") or row["key"] == BALANCE for row in tx["state"]
        )
        app.client.raw_driver.rollback()
        with pytest.raises(TransactionException):
            _admit(app, b"XPF1" + frame[4:12] + original[3406 : 3406 + len(record)])


@pytest.mark.parametrize(("kind", "chi"), [("private", 90000), ("single", 45000)])
def test_private_fee_respects_budgets_and_ordered_reprices(app, kind, chi):
    raw = app.raw("0." + kind)
    app.tx_fee_policy = TxFeePolicy.paid_metered(max_tx_chi=chi - 1)
    with pytest.raises(TransactionException):
        _admit(app, raw)
    app.tx_fee_policy = TxFeePolicy.free_metered()
    with pytest.raises(TransactionException):
        _admit(app, raw)
    app.tx_fee_policy = TxFeePolicy.paid_metered(max_tx_chi=chi, max_block_chi=chi)
    assert _admit(app, raw).code == 0
    accepted, excess = decide(app, [raw, app.raw("1.private")])
    assert "error" in excess
    app.client.raw_driver.set("chi_cost.S:value", 250)
    (result,) = execute(app, [accepted])
    assert result["tx_result"]["status"] == 1 and result["tx_result"]["state"] == []

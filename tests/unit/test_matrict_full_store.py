"""Authenticated pool checkpoints must pass application checks before either store moves."""

import base64
import gzip
import hashlib
import json
from pathlib import Path

import pytest
from contracting.storage.driver import Driver
from full_node_store_fixtures import fixture_inspector, reference_config, seed_application
from test_snapshot_restore import archive_bytes
from xian_runtime_types.decimal import ContractingDecimal

from xian.constants import Constants
from xian.full_node_store import full_node_store_manifest_payload
from xian.matrict import FLAG, ID, POOL
from xian.node_admin import apply_snapshot_archive
from xian.node_setup import genesis_sha256
from xian.snapshot_attestation import generate_publisher_key, load_publisher_key
from xian.state_root import compute_driver_state_root


def _funded_state():
    deposit = base64.b64decode(
        (Path(__file__).parents[1] / "fixtures/matrict/deposit.b64").read_bytes()
    )
    rows = {
        FLAG: True,
        ID: "01" * 32,
        POOL + ".note_count": 2,
        POOL + ".serial_count": 2,
        POOL + ".escrow_atoms": 200000001,
        "currency.balances:" + POOL: ContractingDecimal("2.00000001"),
    }
    for index, serial in enumerate(("ae" * 32, "ef" * 32)):
        rows[f"{POOL}.serial_index:{index}"] = serial
        rows[POOL + ".serials:" + serial] = True
    for i in range(2):
        start = 5 + i * 9669
        note = deposit[start : start + 8064]
        key = hashlib.sha3_256(note[:3584]).hexdigest()
        rows[f"{POOL}.notes:{i}"] = base64.b64encode(note).decode()
        rows[f"{POOL}.used_keys:{key}"] = True
        rows[f"{POOL}.deliveries:{i}"] = {
            "output_index": i,
            "packet": base64.b64encode(deposit[start + 8064 : start + 9669]).decode(),
        }
    return rows


@pytest.mark.parametrize(
    ("edit", "error"),
    [
        ("funded", None),
        ("surplus", None),
        ("one_atom_short", "underfunded"),
        ("pool_id", "identity"),
        ("disabled", "identity"),
        ("missing_flag", "identity"),
        ("lost_delivery", "ledger size"),
        ("missing_counter", "counter"),
        ("duplicate_note", "note key"),
        ("spent_marker", "spent serial"),
        ("unexpected_field", "ledger size"),
        ("approval", "approval"),
        ("old_accounts", "strict accounts"),
        ("wrong_currency", "unrecognized currency"),
        ("missing_ir", "executable"),
        ("retired_proofs", "historical zk"),
        ("classic_validators", "strict accounts"),
        ("free_metering", "paid metering"),
        ("pool_owner", "no owner"),
        ("disabled_partial", "cannot contain ledger"),
        ("duplicate_serial", "spent serial"),
        ("partial_pair", "output ordinal"),
    ],
)
def test_pq_full_store_requires_backed_complete_ledger_before_swap(tmp_path, edit, error):
    source, home = tmp_path / "source", tmp_path / "home"
    reference_config(home)
    genesis_path = home / "config/genesis.json"
    genesis = json.loads(genesis_path.read_text())
    genesis["abci_genesis"] = {
        "genesis": [{"key": FLAG, "value": True}, {"key": ID, "value": "01" * 32}]
    }
    if edit == "disabled_partial":
        genesis["abci_genesis"]["genesis"] = [{"key": FLAG, "value": False}]
    genesis["consensus_params"] = {"validator": {"pub_key_types": ["ml_dsa_65"]}}
    genesis_path.write_text(json.dumps(genesis))
    native = seed_application(source / "xian")
    rows = _funded_state()
    rows.update(
        {
            "_accounts.policy": {"version": 2, "transition_chi": 1000},
            "validators.consensus_key_type": "ml_dsa_65",
            "__fee_policy": {"tx_fee_mode": "paid_metered"},
        }
    )
    if edit == "disabled_partial":
        rows[FLAG] = False
        del rows[ID]
    elif edit == "lost_delivery":
        del rows[f"{POOL}.deliveries:0"]
    elif edit == "missing_counter":
        del rows[f"{POOL}.serial_count"]
    elif edit == "missing_flag":
        del rows[FLAG]
    else:
        rows.update(
            {
                "old_accounts": {
                    "_accounts.policy": {
                        "version": 1,
                        "enrollment_open": True,
                        "transition_chi": 1000,
                    }
                },
                "wrong_currency": {"currency.__source__": "other"},
                "missing_ir": {POOL + ".__xian_ir_v1__": None},
                "retired_proofs": {"__runtime_features.zk": True},
                "classic_validators": {"validators.consensus_key_type": "ed25519"},
                "free_metering": {"__fee_policy": {"tx_fee_mode": "free"}},
                "pool_owner": {POOL + ".__owner__": "public"},
                "duplicate_serial": {POOL + ".serial_index:1": "ae" * 32},
                "partial_pair": {
                    POOL + ".deliveries:1": rows[POOL + ".deliveries:1"] | {"output_index": 0}
                },
                "pool_id": {ID: "02" * 32},
                "disabled": {FLAG: False},
                "surplus": {"currency.balances:" + POOL: 3},
                "one_atom_short": {"currency.balances:" + POOL: 2},
                "duplicate_note": {f"{POOL}.notes:1": rows[f"{POOL}.notes:0"]},
                "spent_marker": {f"{POOL}.serials:" + "ae" * 32: False},
                "unexpected_field": {f"{POOL}.extra:0": True},
                "approval": {"currency.approvals:" + POOL + ":someone": 1},
            }.get(edit, {})
        )
    with Driver(storage_home=source / "xian", vm_profile="xian_vm_v2") as driver:
        sources = Path(__file__).resolve().parents[3] / "xian-configs/contracts"
        for name in ("currency", POOL):
            driver.set_contract_from_source(name, (sources / f"{name}.s.py").read_text())
        for key, value in rows.items():
            driver.set(key, value)
        native["app_hash"] = compute_driver_state_root(driver).hex()
        marker = driver.get(Constants.LATEST_BLOCK_KEY)
        driver.set(Constants.LATEST_BLOCK_KEY, marker | {"hash": native["app_hash"]})
        driver.commit()
    (source / "data").mkdir()
    (source / "data/native-checkpoint.json").write_text(json.dumps(native))
    for root in ("data", "xian"):
        (home / root).mkdir()
        (home / root / "original").write_text("kept")
    archive = tmp_path / "funded.tar.gz"
    payload = archive_bytes(
        [
            (p.relative_to(source).as_posix(), p.read_bytes())
            for p in source.rglob("*")
            if p.is_file()
        ]
    )
    archive.write_bytes(payload)
    key_path = tmp_path / "publisher.key"
    pin = generate_publisher_key(key_path)
    manifest = dict(
        manifest_version=3,
        snapshot_kind="full_node_store",
        chain_id=genesis["chain_id"],
        height=123,
        genesis_sha256=genesis_sha256(genesis),
        app_hash=native["app_hash"],
        block_hash=native["block_hash"],
        snapshot_url=archive.as_uri(),
        snapshot_sha256=hashlib.sha256(payload).hexdigest(),
        snapshot_bytes=len(payload),
        uncompressed_bytes=len(gzip.decompress(payload)),
        signing_public_key=pin,
    )
    manifest["signature"] = load_publisher_key(key_path).sign_message(
        full_node_store_manifest_payload(manifest)
    )
    doc = tmp_path / "manifest.json"
    doc.write_text(json.dumps(manifest))

    def restore():
        return apply_snapshot_archive(
            str(doc),
            home,
            trusted_manifest_public_keys=[pin],
            expected_chain_id=genesis["chain_id"],
            native_store_inspector=fixture_inspector,
        )

    if error:
        with pytest.raises(ValueError, match=error):
            restore()
        assert all((home / root / "original").read_text() == "kept" for root in ("data", "xian"))
    else:
        restore()
        with Driver(storage_home=home / "xian", vm_profile="xian_vm_v2") as driver:
            assert compute_driver_state_root(driver).hex() == native["app_hash"]
            assert (
                driver.value_from_disk("currency.balances:" + POOL)
                == rows["currency.balances:" + POOL]
            )


def test_offline_cli_compares_pool_identity_before_catalog_or_state_replacement(
    tmp_path, monkeypatch
):
    from xian.cli import state_snapshot
    from xian.services.state_snapshot import StateSnapshotManager

    home = tmp_path / "node"
    source = tmp_path / "source"
    seed_application(source)
    manager = StateSnapshotManager(storage_home=source, chain_id="local")
    archive = manager.export_snapshot()["output_path"]
    monkeypatch.setattr(state_snapshot.Constants, "STORAGE_HOME", home)
    monkeypatch.setattr(state_snapshot, "load_xian_config", lambda _: {})
    monkeypatch.setattr(
        state_snapshot,
        "load_genesis_data",
        lambda _: {
            "chain_id": "local",
            "abci_genesis": {
                "genesis": [{"key": FLAG, "value": True}, {"key": ID, "value": "02" * 32}]
            },
        },
    )
    with pytest.raises(ValueError, match="identity"):
        state_snapshot.main(["import", "--input-path", archive])
    assert not (home / "lmdb/data.mdb").exists()
    assert not list((home / "snapshots").iterdir())

"""Offline restore must check the selected node before replacing its durable state."""

import asyncio

import pytest
from abci_node import FOUNDER, AbciNode, local_genesis, node_constants, signed_tx, validator_key
from contracting.artifacts import compile_contract_source
from contracting.storage.driver import Driver
from test_native_accounts import FOUNDER_ID, VALIDATOR_ID, genesis, record

from abci.malachite.v1.types_pb2 import RequestInfo
from xian.cli.state_snapshot import main
from xian.fee_policy import CHI_MINIMUMS_KEY, CHI_RATE_KEY, FEE_POLICY_KEY
from xian.malachite_application import validate_checkpoint_submission
from xian.services.state_snapshot import StateSnapshotManager
from xian.state_export import prepare_state_import
from xian.state_root import compute_driver_state_root
from xian.utils.block import get_committed_latest_block, stage_latest_block


@pytest.fixture(scope="module")
def initial():
    return local_genesis()


def archive(root, initial, changes, *, height=1, nanos_offset=0):
    source = root / "source"
    block = initial["abci_genesis"]
    with Driver(vm_profile="xian_vm_v2", storage_home=source) as driver:
        driver.apply_writes({row["key"]: row["value"] for row in block["genesis"]})
        driver.apply_writes(changes)
        stage_latest_block(
            driver,
            block_hash=compute_driver_state_root(driver),
            height=height,
            nanos=block["nanos"] + height + nanos_offset,
        )
        driver.commit()
    manager = StateSnapshotManager(storage_home=source, chain_id=initial["chain_id"])
    return manager.export_snapshot()["output_path"]


def restore(root, initial, path):
    constants = node_constants(root, initial)
    home = constants.STORAGE_HOME
    with Driver(vm_profile="xian_vm_v2", storage_home=home) as driver:
        driver.apply_writes(
            {row["key"]: row["value"] for row in initial["abci_genesis"]["genesis"]}
        )
        driver.set("local.previous", "preserve on failure")
        stage_latest_block(
            driver,
            block_hash=compute_driver_state_root(driver),
            height=5,
            nanos=initial["abci_genesis"]["nanos"] + 5,
        )
        driver.commit()
    return constants, ["--home", str(constants.NODE_HOME), "import", "--input-path", str(path)]


@pytest.mark.parametrize(
    ("changes", "height", "offset", "reason"),
    [
        ({"currency.balances:other": 1}, 0, 0, "genesis"),
        ({}, 0, 1, "genesis"),
        ({"validators.consensus_key_type": "ml_dsa_65"}, 1, 0, "validator key type"),
        ({"submission.__source__": None, "submission.__xian_ir_v1__": None}, 1, 0, "submission"),
        ({"submission.__xian_ir_v1__": '{"vm_profile":"xian_vm_v2"}'}, 1, 0, "submission"),
        ({FEE_POLICY_KEY: None}, 1, 0, "fee policy"),
        ({CHI_MINIMUMS_KEY: None}, 1, 0, "chi"),
        ({CHI_MINIMUMS_KEY: {"min_tx_chi": 300000, "bytes_per_chi": 16}}, 1, 0, "chi"),
        ({CHI_RATE_KEY: 0}, 1, 0, "chi rate"),
    ],
)
def test_offline_import_preserves_state_and_catalog_on_incompatible_snapshot(
    tmp_path, initial, changes, height, offset, reason
):
    path = archive(tmp_path, initial, changes, height=height, nanos_offset=offset)
    constants, args = restore(tmp_path, initial, path)
    with pytest.raises(ValueError, match=reason):
        main(args)
    with Driver(vm_profile="xian_vm_v2", storage_home=constants.STORAGE_HOME) as driver:
        assert driver.get("local.previous") == "preserve on failure"
        marker = get_committed_latest_block(driver)
        assert marker["height"] == 5
        assert bytes.fromhex(marker["hash"]) == compute_driver_state_root(driver)
    assert not list((constants.STORAGE_HOME / "snapshots").iterdir())


@pytest.mark.parametrize(
    ("name", "profile"),
    [("con_other", "xian_vm_v2"), ("submission", "xian_vm_v1")],
)
def test_submission_checkpoint_requires_the_right_native_module(name, profile):
    ir = compile_contract_source(
        module_name=name, source="@export\ndef check():\n    return 17", vm_profile=profile
    )["vm_ir_json"]
    with pytest.raises(ValueError, match="wrong submission"):
        validate_checkpoint_submission({"submission.__xian_ir_v1__": ir}.get)


def test_restart_never_installs_a_local_contract_over_committed_state(tmp_path, initial):
    constants = node_constants(tmp_path, initial)

    async def initialize():
        node = await AbciNode(constants).start()
        try:
            await node.init_chain()
        finally:
            await node.stop()

    asyncio.run(initialize())
    with Driver(storage_home=constants.STORAGE_HOME) as driver:
        marker = get_committed_latest_block(driver)
        driver.delete_contract("submission")
        damaged_root = compute_driver_state_root(driver)
        assert damaged_root.hex() != marker["hash"]

    with pytest.raises(ValueError, match="submission|state root"):
        asyncio.run(AbciNode(constants).start())
    with Driver(storage_home=constants.STORAGE_HOME) as driver:
        assert not driver.has_contract("submission")
        assert get_committed_latest_block(driver) == marker
        assert compute_driver_state_root(driver) == damaged_root


def test_strict_home_rejects_snapshot_without_account_authorization(tmp_path):
    initial = genesis({account: record()[0].to_dict() for account in (FOUNDER_ID, VALIDATOR_ID)})
    changes = {f"_accounts.records:{account}": None for account in (FOUNDER_ID, VALIDATOR_ID)}
    changes["_accounts.policy"] = None
    path = archive(tmp_path, initial, changes)
    _, args = restore(tmp_path, initial, path)
    with pytest.raises(ValueError, match="strict account registry"):
        main(args)


@pytest.mark.parametrize("height", [0, 1])
def test_restored_application_restarts_with_its_active_fee_settings(tmp_path, initial, height):
    changes = {CHI_RATE_KEY: 900, CHI_MINIMUMS_KEY: {"min_tx_chi": 400, "bytes_per_chi": 20}}
    path = archive(tmp_path, initial, changes if height else {}, height=height)
    constants, args = restore(tmp_path, initial, path)
    assert main(args) == 0

    async def restart():
        node = await AbciNode(constants).start()
        try:
            assert (await node.info()).last_block_height == height
            assert node.app.client.raw_driver.get("local.previous") is None
            if height:
                assert node.app.tx_fee_policy.minimums.to_state() == changes[CHI_MINIMUMS_KEY]
                assert node.app.client.raw_driver.get(CHI_RATE_KEY) == 900
        finally:
            await node.stop()

    asyncio.run(restart())


def test_offline_import_preserves_committed_malachite_point(tmp_path, initial):
    async def run():
        source = node_constants(tmp_path / "source", initial)
        node = await AbciNode(source).start()
        try:
            await node.init_chain()
            tx = signed_tx(
                FOUNDER, "currency", "transfer", {"amount": 1, "to": validator_key()}, nonce=0
            )
            await node.finalize_block(1, [tx])
            await node.commit()
            expected = await node.app.malachite_info(RequestInfo())
            assert expected.committed_block_id
        finally:
            await node.stop()

        path = tmp_path / "checkpoint.tar.gz"
        assert main(["--home", str(source.NODE_HOME), "export", "--output-path", str(path)]) == 0
        target, args = restore(tmp_path, initial, path)
        assert main(args) == 0
        node = await AbciNode(target).start()
        try:
            assert await node.app.malachite_info(RequestInfo()) == expected
        finally:
            await node.stop()

        manager = StateSnapshotManager(
            storage_home=target.STORAGE_HOME, chain_id=initial["chain_id"]
        )
        with pytest.raises(ValueError, match="block ID"):
            manager.import_snapshot_archive(path, expected_block_id_hex="00" * 32)
        manager.import_snapshot_archive(
            path, expected_block_id_hex=expected.committed_block_id.hex()
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    ("height", "value"), [(0, "aa" * 32), (1, "aa" * 31), (1, None), (1, "GG" * 32)]
)
def test_bad_consensus_block_id_is_rejected(initial, height, value):
    state = dict(initial["abci_genesis"], number=height, consensus_block_id=value)
    with pytest.raises(ValueError, match="block ID"):
        prepare_state_import(state)


def test_offline_verify_uses_current_genesis_and_never_installs_the_archive(
    tmp_path, initial, capsys
):
    import hashlib
    from pathlib import Path

    path = Path(archive(tmp_path, initial, {}))
    constants, _ = restore(tmp_path, initial, path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    args = ["--home", str(constants.NODE_HOME), "verify", "--input-path", str(path)]
    assert main(args + ["--expected-sha256", digest]) == 0
    report = capsys.readouterr().out
    assert "height=1" in report and digest in report
    with pytest.raises(ValueError, match="SHA-256"):
        main(args + ["--expected-sha256", "00" * 32])
    bad_archive = archive(tmp_path / "incompatible", initial, {FEE_POLICY_KEY: None})
    with pytest.raises(ValueError, match="fee policy"):
        main(args[:-1] + [bad_archive])
    assert not list((constants.STORAGE_HOME / "snapshots").iterdir())
    with Driver(vm_profile="xian_vm_v2", storage_home=constants.STORAGE_HOME) as driver:
        assert driver.get("local.previous") == "preserve on failure"
        assert get_committed_latest_block(driver)["height"] == 5

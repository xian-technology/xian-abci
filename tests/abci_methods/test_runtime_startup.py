import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

import pytest
from contracting.storage.lmdb_environment import DEFAULT_ENVIRONMENT_POOL

from xian.runtime_features import RuntimeFeatureUnsupportedError
from xian.utils.block import (
    get_latest_block_height,
    write_latest_block,
    stage_latest_block,
)
from xian.xian_abci import (
    Xian,
    _require_runtime_feature_support,
    main,
)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--malachite-home", "/tmp/native-home"],
        ["--socket", "/tmp/native.sock"],
        ["--malachite-home", "/tmp/native-home", "--socket", ""],
    ],
)
def test_application_entry_point_requires_an_explicit_native_home_and_socket(args, capsys):
    with (
        patch("xian.xian_abci.configure_logging"),
        patch("xian.xian_abci.signal.signal"),
        patch.object(Xian, "create", side_effect=AssertionError("unexpected startup")) as create,
        pytest.raises(SystemExit) as error,
    ):
        main(args)

    assert error.value.code == 2
    assert "--malachite-home and --socket are required" in capsys.readouterr().err
    create.assert_not_called()


def test_application_entry_point_starts_native_server_on_requested_socket(tmp_path):
    socket = str(tmp_path / "app.sock")
    with (
        patch("xian.xian_abci.configure_logging"),
        patch("xian.xian_abci.signal.signal"),
        patch("xian.xian_abci.os.umask"),
        patch("xian.xian_abci.MalachiteApplicationServer") as server,
        patch.object(Xian, "create") as create,
    ):
        server.return_value.run.return_value = 0
        result = main(["--malachite-home", str(tmp_path), "--socket", socket])

    assert result == 0
    assert create.await_args.kwargs["constants"].STORAGE_HOME == tmp_path / "xian"
    server.assert_called_once_with(app=create.return_value, socket_path=socket)
    server.return_value.run.assert_called_once_with()


def test_application_entry_point_can_inspect_a_stopped_store(tmp_path, capsys):
    with (
        patch.object(Xian, "create") as create,
        patch("xian.node_store.inspect_malachite_lmdb", return_value={"height": 2}) as inspect,
    ):
        assert main(["--inspect-malachite-lmdb", str(tmp_path)]) == 0

    assert capsys.readouterr().out == '{"height": 2}\n'
    inspect.assert_called_once_with(tmp_path)
    create.assert_not_called()


@pytest.mark.usefixtures("node_fixture")
def test_vm_host_api_mismatch_fails_before_initializing_storage(node_constants, monkeypatch):
    import xian_vm_core

    native_runtime_info = xian_vm_core.runtime_info
    monkeypatch.setattr(
        xian_vm_core,
        "runtime_info",
        lambda mode: {**native_runtime_info(mode), "host_api_revision": "xvm-host-api-0"},
    )
    with (
        patch(
            "xian.xian_abci.initialize_execution_policy",
            side_effect=AssertionError("storage initialized before VM checks"),
        ),
        pytest.raises(ValueError, match=r"host API revision 'xvm-host-api-0'.*xian-tech-vm-core"),
    ):
        Xian(node_constants)


@pytest.mark.usefixtures("node_fixture")
def test_a_genesis_fee_policy_the_node_cannot_read_fails_the_start(node_constants):
    genesis = json.loads(node_constants.GENESIS.read_text())
    for entry in genesis["abci_genesis"]["genesis"]:
        if entry["key"] == "__fee_policy":
            entry["value"] = {"tx_fee_mode": "unknown"}
    node_constants.GENESIS.write_text(json.dumps(genesis))

    with pytest.raises(SystemExit) as stopped:
        Xian(node_constants)

    # A supervisor reads status 0 as an intended stop.
    assert stopped.value.code == 1
    # A supervisor retaining this traceback must not retain an open store.
    assert DEFAULT_ENVIRONMENT_POOL.ref_count(node_constants.STORAGE_HOME / "lmdb") == 0


@pytest.mark.usefixtures("node_fixture")
def test_interrupted_start_releases_the_checkpoint_for_retry(node_constants):
    with (
        patch.object(Xian, "_configure_transaction_processing", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt) as stopped,
    ):
        Xian(node_constants)

    assert stopped.value is not None
    assert DEFAULT_ENVIRONMENT_POOL.ref_count(node_constants.STORAGE_HOME / "lmdb") == 0


class RuntimeFeatureGateTests(unittest.TestCase):
    def test_zk_verifier_gate_noops_when_feature_disabled(self):
        _require_runtime_feature_support({"zk": False})

    def test_zk_verifier_gate_exits_for_retired_profile(self):
        with self.assertRaises(SystemExit):
            _require_runtime_feature_support({"zk": True})


@pytest.mark.usefixtures("node_fixture")
class RuntimeStartupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = await Xian.create(constants=self.constants)
        self.addCleanup(self.app.client.close)
        self.addAsyncCleanup(self.app.close)

    async def test_start_runtime_initializes_bds_on_runtime_loop(self):
        fake_bds = type(
            "FakeBDS",
            (),
            {
                "start": Mock(),
                "close": AsyncMock(),
            },
        )()
        fake_metrics = type(
            "FakeMetrics",
            (),
            {
                "start": AsyncMock(),
                "close": AsyncMock(),
            },
        )()

        self.app.bds_enabled = True
        self.app.bds = fake_bds
        self.app.metrics_service = fake_metrics

        await self.app.start_runtime()

        fake_bds.start.assert_called_once_with(
            self.app.genesis,
            self.app.state_patch_manager,
            self.app.block_committed,
            self.app.committed_block_meta,
        )
        fake_metrics.start.assert_awaited_once()

    async def test_refresh_refuses_committed_zk_without_the_verifier(self):
        # E.g. a snapshot imported from a chain that switched zk on by patch.
        driver = self.app.client.raw_driver
        driver.set("__runtime_features.zk", True)
        driver.commit()

        with self.assertRaisesRegex(RuntimeFeatureUnsupportedError, "historical release"):
            self.app.refresh_runtime_features()
        self.assertEqual(self.app.runtime_features, {"zk": False, "matrict": False})

    async def test_startup_uses_authoritative_marker_when_mirror_repair_fails(self):
        storage_home = self.app.client.raw_driver.storage_home
        write_latest_block({"hash": "99" * 32, "height": 13, "nanos": 1300}, storage_home)
        from xian.evidence_policy import EVIDENCE_POLICY_KEY, EvidencePolicy

        self.app.client.raw_driver.set(
            EVIDENCE_POLICY_KEY, EvidencePolicy.seed(7, nanos=1400).to_state()
        )
        self.app.client.raw_driver.commit()
        root = self.app.state_root_cache.rebuild_from_driver(self.app.client.raw_driver)
        stage_latest_block(
            self.app.client.raw_driver,
            block_hash=root,
            height=14,
            nanos=1400,
        )
        self.app.client.raw_driver.commit()

        with (
            patch(
                "xian.utils.block._write_latest_block_json",
                side_effect=OSError("injected startup mirror repair failure"),
            ),
            patch("xian.utils.block.logger") as mirror_logger,
        ):
            restarted_app = await Xian.create(constants=self.constants)

        try:
            self.assertEqual(get_latest_block_height(storage_home), 13)
            self.assertEqual(
                restarted_app.client.raw_driver.value_from_disk("__latest_block"),
                {"hash": root.hex(), "height": 14, "nanos": 1400},
            )
            mirror_logger.bind.return_value.warning.assert_called_once()
        finally:
            await restarted_app.close()
            restarted_app.client.close()

    async def test_runtime_disables_debug_tx_traces_when_log_level_is_info(
        self,
    ):
        with (
            patch(
                "xian.xian_abci.load_xian_config",
                return_value={
                    "transaction_trace_logging": True,
                    "app_log_level": "INFO",
                },
            ),
            patch(
                "xian.xian_abci.load_genesis_data",
                return_value=self.app.genesis,
            ),
        ):
            app = Xian(constants=self.constants)

        self.addCleanup(app.client.close)
        self.addAsyncCleanup(app.close)
        self.assertTrue(app.transaction_trace_logging)
        self.assertFalse(app.transaction_trace_debug_logging)
        self.assertFalse(app.transaction_trace_full_logging)
        self.assertFalse(app.tx_processor.trace_logging)

    async def test_runtime_enables_full_tx_traces_only_at_trace_level(self):
        with (
            patch(
                "xian.xian_abci.load_xian_config",
                return_value={
                    "transaction_trace_logging": True,
                    "app_log_level": "TRACE",
                },
            ),
            patch(
                "xian.xian_abci.load_genesis_data",
                return_value=self.app.genesis,
            ),
        ):
            app = Xian(constants=self.constants)

        self.addCleanup(app.client.close)
        self.addAsyncCleanup(app.close)
        self.assertTrue(app.transaction_trace_logging)
        self.assertTrue(app.transaction_trace_debug_logging)
        self.assertTrue(app.transaction_trace_full_logging)
        self.assertTrue(app.tx_processor.trace_logging)


if __name__ == "__main__":
    unittest.main()

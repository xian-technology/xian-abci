from dataclasses import asdict

import pytest

from xian import toml_utils
from xian.app_logging import configure_logging
from xian.constants import Constants
from xian.node_config import validate_node_config
from xian.node_defaults import RUNTIME_DEFAULTS
from xian.node_setup import write_toml
from xian.services.bds.config import BdsConfig
from xian.services.snapshot_limits import SnapshotLimits


def test_generated_runtime_config_is_supported(tmp_path):
    path = tmp_path / "xian.toml"
    defaults = {key: value for key, value in asdict(RUNTIME_DEFAULTS).items() if value is not None}
    write_toml(path, defaults)
    config = toml_utils.loads(path.read_text(encoding="utf-8"))
    config["bds"] = asdict(BdsConfig())
    config.update({"snapshot_" + key: value for key, value in asdict(SnapshotLimits()).items()})
    config["simulation_max_chi"] = 50000
    assert validate_node_config(config) == BdsConfig()


def test_unknown_settings_are_named_without_echoing_values():
    with pytest.raises(ValueError) as raised:
        validate_node_config({**asdict(RUNTIME_DEFAULTS), "typo": "secret", "another": {}})
    assert str(raised.value) == "unknown xian.toml key(s): another, typo"


@pytest.mark.parametrize("config", [None, {}, asdict(RUNTIME_DEFAULTS)])
def test_partial_runtime_settings_use_defaults(config):
    assert validate_node_config(config) == BdsConfig()


@pytest.mark.parametrize("key", ["tx_fee_mode", "max_tx_chi", "max_block_chi"])
def test_fee_policy_fields_belong_to_chain_state(key):
    with pytest.raises(ValueError, match=f"unknown xian.toml key\\(s\\): {key}"):
        validate_node_config({key: "value"})


def test_nested_settings_are_validated_before_startup():
    with pytest.raises(ValueError, match="unknown bds"):
        validate_node_config({"bds": {"typo": "secret"}})


def test_runtime_receives_the_parsed_bds_configuration():
    config = validate_node_config({"bds": {"host": "indexer", "port": 5544}})
    assert config == BdsConfig(host="indexer", port=5544)


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"bds_enabled": "false"}, "bds_enabled must be true or false"),
        ({"metrics_enabled": 1}, "metrics_enabled must be true or false"),
        ({"metrics_port": "abc"}, "metrics_port must be an integer"),
        ({"metrics_port": True}, "metrics_port must be an integer"),
        ({"app_log_retention_days": 7.0}, "app_log_retention_days must be an integer"),
        ({"metrics_bds_refresh_seconds": "5"}, "metrics_bds_refresh_seconds must be a number"),
        ({"metrics_host": 1}, "metrics_host must be text"),
        ({"simulation_max_chi": "1"}, "simulation_max_chi must be an integer"),
        ({"bds": "on"}, "bds must be a table"),
        ({"bds": {"port": "abc"}}, "bds.port must be an integer"),
        ({"bds": {"port": ""}}, "bds.port must be an integer"),
        ({"bds": {"catchup_enabled": "off"}}, "bds.catchup_enabled must be true or false"),
        (
            {"bds": {"catchup_poll_seconds": float("nan")}},
            "bds.catchup_poll_seconds must be finite",
        ),
        ({"bds": {"catchup_poll_seconds": 10**1000}}, "bds.catchup_poll_seconds must be finite"),
        ({"bds": {"dsn": ["a"]}}, "bds.dsn must be text"),
    ],
)
def test_a_value_of_the_wrong_type_is_named(config, message):
    with pytest.raises(ValueError) as raised:
        validate_node_config(config)
    assert str(raised.value) == message


def test_a_whole_number_of_seconds_is_a_number():
    config = validate_node_config(
        {"metrics_bds_refresh_seconds": 5, "bds": {"catchup_poll_seconds": 2}}
    )
    assert config.catchup_poll_seconds == 2.0


@pytest.mark.parametrize("poll", [0, -0.5])
@pytest.mark.parametrize("enabled", [True, False])
def test_bds_publication_retries_always_need_a_positive_interval(poll, enabled):
    settings = {"catchup_enabled": enabled, "catchup_poll_seconds": poll}
    with pytest.raises(ValueError, match=r"bds\.catchup_poll_seconds must be positive"):
        validate_node_config({"bds": settings})


def test_a_wrong_log_setting_is_named_before_the_log_opens(tmp_path):
    with pytest.raises(ValueError, match="^app_log_rotation_hours must be an integer$"):
        configure_logging(Constants(tmp_path / "node"), {"app_log_rotation_hours": "often"})
    assert not (tmp_path / "node").exists()

"""Validate the supported node-local configuration fields."""

from dataclasses import fields

from xian.node_defaults import RUNTIME_DEFAULTS, NodeRuntimeDefaults
from xian.services.bds.config import BdsConfig
from xian.services.snapshot_limits import SnapshotLimits


def validate_pruning_settings(pruning_enabled: object, blocks_to_keep: object) -> None:
    if type(pruning_enabled) is not bool:
        raise ValueError("pruning_enabled must be a boolean")
    if type(blocks_to_keep) is not int:
        raise ValueError("blocks_to_keep must be an integer")
    if blocks_to_keep <= 0:
        raise ValueError("blocks_to_keep must be greater than zero")


def validate_node_config(config: dict[str, object] | None) -> BdsConfig:
    settings = config or {}
    allowed = {field.name for field in fields(NodeRuntimeDefaults)}
    allowed.update("snapshot_" + field.name for field in fields(SnapshotLimits))
    # Homes prepared by older releases may still have these unused settings.
    allowed.update(
        {"bds", "pending_nonce_reservation_ttl_seconds", "max_pending_nonces_per_sender"}
    )
    unknown = sorted(set(settings) - allowed)
    if unknown:
        raise ValueError(f"unknown xian.toml key(s): {', '.join(unknown)}")
    validate_pruning_settings(
        settings.get("pruning_enabled", RUNTIME_DEFAULTS.pruning_enabled),
        settings.get("blocks_to_keep", RUNTIME_DEFAULTS.blocks_to_keep),
    )
    return BdsConfig.from_runtime_settings(config)

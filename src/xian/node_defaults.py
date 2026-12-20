"""Application defaults shared by runtime, node setup and backend CLI configuration."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NodeRuntimeDefaults:
    bds_enabled: bool = False
    metrics_enabled: bool = False
    metrics_host: str = "127.0.0.1"
    metrics_port: int = 9108
    metrics_bds_refresh_seconds: float = 5.0
    transaction_trace_logging: bool = False
    app_log_level: str = "INFO"
    app_log_json: bool = False
    app_log_rotation_hours: int = 1
    app_log_retention_days: int = 7
    app_log_max_file_mb: int = 50
    app_log_max_total_mb: int = 250
    simulation_enabled: bool = True
    simulation_max_concurrency: int = 2
    simulation_timeout_ms: int = 3000
    # None leaves the chain fee policy in charge of the simulation budget.
    simulation_max_chi: int | None = None


RUNTIME_DEFAULTS = NodeRuntimeDefaults()

DEFAULT_RPC_URL = "http://127.0.0.1:26657"
DEFAULT_MAX_TX_BYTES = 4 * 1024 * 1024

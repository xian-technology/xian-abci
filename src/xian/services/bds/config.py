from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

from xian.config_values import check_types, finite_float


def validate_dsn(dsn: str | None) -> None:
    """The password lives only in bds.password_file, never in the DSN."""
    if not dsn:
        return
    parts = urlsplit(dsn)
    if parts.password is not None or "password" in parse_qs(parts.query):
        raise ValueError(
            "bds.dsn must not contain a password: put it in the file named by bds.password_file"
        )


@dataclass(frozen=True)
class BdsConfig:
    dsn: str | None = None
    host: str = "127.0.0.1"
    port: int = 5432
    database: str = "xian"
    user: str = "xian"
    # A file holding the database password (read when connecting). None means
    # no password.
    password_file: str | None = None
    pool_min_size: int = 1
    pool_max_size: int = 10
    statement_timeout_ms: int = 0
    # How long to wait when borrowing a connection from the pool. Zero means
    # wait forever (asyncpg's default); positive values cap the wait so an
    # exhausted pool fails fast instead of hanging the ABCI app.
    acquire_timeout_ms: int = 10_000
    application_name: str = "xian-bds"
    catchup_enabled: bool = True
    catchup_poll_seconds: float = 1.0
    rpc_url: str | None = None
    spool_dir: str | None = None
    spool_warn_entries: int = 256
    spool_warn_bytes: int = 536_870_912
    disk_free_warn_bytes: int = 2_147_483_648

    def __post_init__(self) -> None:
        # Publication retries use this interval even when idle polling is off.
        poll = finite_float(self.catchup_poll_seconds, name="bds.catchup_poll_seconds")
        if poll <= 0:
            raise ValueError("bds.catchup_poll_seconds must be positive")
        object.__setattr__(self, "catchup_poll_seconds", poll)

    def read_password(self) -> str:
        """The password from ``password_file``; trailing newlines are not part
        of it (as for Postgres' POSTGRES_PASSWORD_FILE)."""
        if self.password_file is None:
            return ""
        try:
            with open(self.password_file, encoding="utf-8") as handle:
                return handle.read().rstrip("\n")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(
                f"bds.password_file {self.password_file} cannot be read: {exc}"
            ) from exc

    @classmethod
    def from_runtime_settings(
        cls,
        xian_config: Mapping[str, Any] | None = None,
    ) -> BdsConfig:
        settings = (xian_config or {}).get("bds", {})
        if not isinstance(settings, Mapping):
            raise ValueError("bds must be a table")
        # Existing node configs may still specify the retired in-memory queue size.
        unknown = sorted(set(settings) - {field.name for field in fields(cls)} - {"queue_max_size"})
        if unknown:
            raise ValueError(f"unknown bds key(s): {', '.join(unknown)}")
        check_types(settings, cls, prefix="bds.")
        # An empty text stands for a setting that is left out.
        given = {
            name: value
            for name, value in settings.items()
            if name != "queue_max_size" and value not in ("", None)
        }
        validate_dsn(given.get("dsn"))
        return cls(**given)

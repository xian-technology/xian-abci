from __future__ import annotations

import errno
import hashlib
import os
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from xian_runtime_types.encoding import encode_wire, loads_wire_json

from xian import toml_utils
from xian.execution_policy import VM_EXECUTION_MODE
from xian.node_defaults import RUNTIME_DEFAULTS

DEFAULT_XIAN_CONFIG_TOML = toml_utils.dumps(
    {name: value for name, value in asdict(RUNTIME_DEFAULTS).items() if value is not None}
).strip()

SUPPORTED_APP_LOG_LEVELS = {
    "TRACE",
    "DEBUG",
    "INFO",
    "SUCCESS",
    "WARNING",
    "ERROR",
    "CRITICAL",
}


def resolve_app_logging_settings(
    *,
    level: str = RUNTIME_DEFAULTS.app_log_level,
    json_logging: bool = RUNTIME_DEFAULTS.app_log_json,
    rotation_hours: int = RUNTIME_DEFAULTS.app_log_rotation_hours,
    retention_days: int = RUNTIME_DEFAULTS.app_log_retention_days,
    max_file_mb: int = RUNTIME_DEFAULTS.app_log_max_file_mb,
    max_total_mb: int = RUNTIME_DEFAULTS.app_log_max_total_mb,
) -> dict[str, Any]:
    if not isinstance(level, str):
        raise ValueError("app_log_level must be a string")
    normalized_level = level.upper()
    if normalized_level not in SUPPORTED_APP_LOG_LEVELS:
        raise ValueError(f"app_log_level must be one of {sorted(SUPPORTED_APP_LOG_LEVELS)}")
    limits = {
        "rotation_hours": rotation_hours,
        "retention_days": retention_days,
        "max_file_mb": max_file_mb,
        "max_total_mb": max_total_mb,
    }
    for name, value in limits.items():
        if type(value) is not int or value <= 0:
            raise ValueError(f"app_log_{name} must be a positive integer")
    if max_total_mb < max_file_mb:
        raise ValueError("app_log_max_total_mb must cover app_log_max_file_mb")
    return {
        "level": normalized_level,
        "json": bool(json_logging),
        "rotation_hours": rotation_hours,
        "retention_days": retention_days,
        "max_file_mb": max_file_mb,
        "max_total_mb": max_total_mb,
    }


def load_genesis(path: Path) -> dict[str, Any]:
    return loads_wire_json(path.read_bytes())


SECRET_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700


def _write_text(path: Path, text: str, *, overwrite: bool, private: bool) -> None:
    if path.exists() and not overwrite:
        raise FileExistsError(f"{path} already exists")
    if not private:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return

    _write_private_text(path, text, overwrite=overwrite)


def _write_private_text(path: Path, text: str, *, overwrite: bool) -> None:
    if path.is_symlink():
        raise OSError(errno.ELOOP, "Refusing a symbolic link for a private file", str(path))
    path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as target:
            temporary = Path(target.name)
            os.fchmod(target.fileno(), SECRET_FILE_MODE)
            target.write(text)
            target.flush()
            os.fsync(target.fileno())
        if overwrite:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _json_file_text(payload: dict[str, Any]) -> str:
    return encode_wire(payload, vm_profile=VM_EXECUTION_MODE) + "\n"


def write_json(
    path: Path,
    payload: dict[str, Any],
    *,
    overwrite: bool = False,
    private: bool = False,
) -> None:
    _write_text(path, _json_file_text(payload), overwrite=overwrite, private=private)


class GenesisIntegrityError(ValueError):
    """The genesis is not the one the network pinned with ``genesis_sha256``."""


def genesis_sha256(genesis: dict[str, Any]) -> str:
    """A network's genesis pin: the SHA-256 of the ``config/genesis.json`` bytes a home gets.

    Any formatting of the same document hashes alike, because a home always
    receives the canonical encoding; any other document hashes differently.
    """
    return _text_sha256(_json_file_text(genesis))


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verify_genesis_sha256(observed: str, expected: str | None) -> None:
    """Refuse a genesis whose SHA-256 differs from the network's pin (no pin: accept)."""
    if expected is not None and observed != expected:
        raise GenesisIntegrityError(
            f"genesis sha256 {observed} does not match the network's pinned "
            f"genesis_sha256 {expected}; refusing this genesis"
        )


def write_toml(
    path: Path,
    payload: dict[str, Any],
    *,
    overwrite: bool = False,
    private: bool = False,
) -> None:
    _write_text(path, toml_utils.dumps(payload), overwrite=overwrite, private=private)

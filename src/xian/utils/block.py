import json
import os
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from xian_runtime_types.encoding import decode_wire_numbers

from xian.constants import Constants as c
from xian.log_safety import error_fields
from xian.state_root import exported_nonce_items

# The FinalizeBlock event that carries the block's own receipt (vm-core
# ``chain_record``): what the chain itself changed, as receipt JSON.
SYSTEM_RECEIPT_EVENT = "SystemReceipt"
LATEST_BLOCK_DEFAULT = {"hash": "", "height": 0, "nanos": 0}
LATEST_BLOCK_READ_RETRIES = 8
LATEST_BLOCK_READ_RETRY_DELAY_SECONDS = 0.01


def _latest_block_path(storage_home: Path | None = None) -> Path:
    resolved_storage_home = Path(storage_home) if storage_home is not None else c.STORAGE_HOME
    return resolved_storage_home / "__latest_block.json"


def _normalize_latest_block(latest_block: object) -> dict:
    if not isinstance(latest_block, dict):
        raise ValueError("latest-block metadata must be a mapping")
    return {
        "hash": str(latest_block.get("hash", "") or ""),
        "height": int(latest_block.get("height", 0) or 0),
        "nanos": int(latest_block.get("nanos", 0) or 0),
    }


def _write_latest_block_json(
    latest_block_path: Path,
    latest_block: dict,
    *,
    replace_existing: bool,
) -> None:
    latest_block_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=latest_block_path.parent,
            prefix=f".{latest_block_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            json.dump(_normalize_latest_block(latest_block), temp_file)
            temp_file.flush()
            os.fsync(temp_file.fileno())

        if replace_existing:
            os.replace(temp_path, latest_block_path)
        else:
            try:
                os.link(temp_path, latest_block_path)
            except FileExistsError:
                pass
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _load_latest_block(storage_home: Path | None = None) -> dict:
    latest_block_path = _latest_block_path(storage_home)
    create_latest_block_json_if_not_exists(storage_home)
    last_error: Exception | None = None

    for _ in range(LATEST_BLOCK_READ_RETRIES):
        try:
            with open(latest_block_path, "r", encoding="utf-8") as f:
                return _normalize_latest_block(json.load(f))
        except FileNotFoundError as exc:
            last_error = exc
            create_latest_block_json_if_not_exists(storage_home)
        except json.JSONDecodeError as exc:
            last_error = exc
        time.sleep(LATEST_BLOCK_READ_RETRY_DELAY_SECONDS)

    if isinstance(last_error, FileNotFoundError):
        raise Exception("__latest_block.json not found") from last_error
    if isinstance(last_error, json.JSONDecodeError):
        raise Exception("Error decoding __latest_block.json") from last_error
    raise Exception("Error loading __latest_block.json")


def _load_committed_latest_block(raw_driver) -> dict | None:
    latest_block = raw_driver.value_from_disk(c.LATEST_BLOCK_KEY)
    if latest_block is None:
        return None
    if not isinstance(latest_block, dict):
        raise ValueError("committed latest-block marker must be a mapping")

    normalized = _normalize_latest_block(latest_block)
    try:
        bytes.fromhex(normalized["hash"])
    except ValueError as exc:
        raise ValueError("committed latest-block marker has an invalid app hash") from exc
    return normalized


def stage_latest_block(
    raw_driver,
    *,
    block_hash: bytes,
    height: int,
    nanos: int,
    consensus_block_id: str | None = None,
) -> dict:
    """Stage block metadata in the same durable transaction as block state."""
    latest_block = _normalize_latest_block(
        {
            "hash": block_hash.hex(),
            "height": height,
            "nanos": nanos,
        }
    )
    stored_marker = latest_block.copy()
    if consensus_block_id is not None:
        stored_marker["consensus_block_id"] = consensus_block_id
    raw_driver.apply_writes({c.LATEST_BLOCK_KEY: stored_marker})
    return latest_block


def write_latest_block(
    latest_block: dict,
    storage_home: Path | None = None,
) -> None:
    """Write the compatibility mirror for already-durable block metadata."""
    _write_latest_block_json(
        _latest_block_path(storage_home),
        latest_block,
        replace_existing=True,
    )


def try_write_latest_block(
    latest_block: dict,
    storage_home: Path | None = None,
) -> bool:
    """Best-effort update of the non-authoritative JSON compatibility mirror."""
    try:
        write_latest_block(latest_block, storage_home)
    except OSError as exc:
        logger.bind(
            stage="latest_block_mirror",
            block_height=latest_block.get("height"),
            storage_home=str(Path(storage_home) if storage_home is not None else c.STORAGE_HOME),
            **error_fields(exc),
        ).warning("Failed to update latest-block JSON compatibility mirror")
        return False
    return True


def get_committed_latest_block(raw_driver) -> dict:
    """Read the durable block marker without pending writes or the JSON mirror."""
    committed = _load_committed_latest_block(raw_driver)
    return dict(LATEST_BLOCK_DEFAULT) if committed is None else committed


def reconcile_latest_block(raw_driver, storage_home: Path | None = None) -> dict:
    """Repair the JSON mirror from the atomic LMDB commit marker.

    Without a committed marker, the database is at the initial height. The
    JSON file is never an authority because it is outside the LMDB transaction.
    """
    committed = get_committed_latest_block(raw_driver)

    latest_block_path = _latest_block_path(storage_home)
    try:
        with open(latest_block_path, "r", encoding="utf-8") as latest_block_file:
            mirrored = _normalize_latest_block(json.load(latest_block_file))
    except (OSError, OverflowError, TypeError, ValueError):
        mirrored = None

    if mirrored != committed:
        try_write_latest_block(committed, storage_home)
    return committed


def nanoseconds_to_utc_datetime(nanoseconds: int) -> datetime:
    seconds, remainder = divmod(nanoseconds, 1_000_000_000)
    microseconds = remainder // 1_000
    return datetime.fromtimestamp(seconds, UTC).replace(microsecond=microseconds)


def get_nanotime_from_block_time(timeobj) -> int:
    seconds = timeobj.seconds
    nanos = timeobj.nanos
    return (seconds * 1_000_000_000) + nanos


def stage_genesis_state(driver, block):
    state_changes = block.get("genesis", [])
    rewards = block.get("rewards", [])

    for change in state_changes:
        driver.set(change["key"], decode_wire_numbers(change["value"]))

    # The keys the genesis hash covers (an export's form), not re-derived
    # from the sender: a second delimiter would store other keys.
    for key, value in exported_nonce_items(block):
        driver.set(key, value)

    for change in rewards:
        driver.set(change["key"], decode_wire_numbers(change["value"]))


def apply_state_changes_from_block(client, block):
    stage_genesis_state(client.raw_driver, block)
    client.raw_driver.commit()


async def store_genesis_block(client, genesis_block: dict):
    if genesis_block is not None:
        apply_state_changes_from_block(client, genesis_block)


def create_latest_block_json_if_not_exists(
    storage_home: Path | None = None,
):
    latest_block_path = _latest_block_path(storage_home)
    if latest_block_path.exists():
        return
    _write_latest_block_json(
        latest_block_path,
        LATEST_BLOCK_DEFAULT,
        replace_existing=False,
    )


def get_latest_block_hash(storage_home: Path | None = None):
    # Get the latest block hash from the json file
    latest_block = _load_latest_block(storage_home)
    return bytes.fromhex(latest_block.get("hash"))


def set_latest_block(
    *,
    block_hash: bytes | None = None,
    height: int | None = None,
    nanos: int | None = None,
    storage_home: Path | None = None,
) -> None:
    latest_block_path = _latest_block_path(storage_home)
    latest_block = _load_latest_block(storage_home)

    if block_hash is not None:
        latest_block["hash"] = block_hash.hex()
    if height is not None:
        latest_block["height"] = int(height)
    if nanos is not None:
        latest_block["nanos"] = int(nanos)

    _write_latest_block_json(
        latest_block_path,
        latest_block,
        replace_existing=True,
    )


def set_latest_block_hash(h, storage_home: Path | None = None):
    # Set the latest block hash in the json file
    set_latest_block(block_hash=h, storage_home=storage_home)


def get_latest_block_height(storage_home: Path | None = None):
    # Get the latest block height from the json file
    latest_block = _load_latest_block(storage_home)
    return latest_block.get("height")


def get_latest_block_nanos(storage_home: Path | None = None):
    latest_block = _load_latest_block(storage_home)
    return int(latest_block.get("nanos", 0) or 0)


def set_latest_block_height(h, storage_home: Path | None = None):
    # Set the latest block height in the json file
    set_latest_block(height=h, storage_home=storage_home)


def set_latest_block_nanos(nanos, storage_home: Path | None = None):
    set_latest_block(nanos=nanos, storage_home=storage_home)

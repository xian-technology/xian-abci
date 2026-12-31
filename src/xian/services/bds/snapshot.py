from __future__ import annotations

import hashlib
import json
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from xian_runtime_types.encoding import decode_wire_numbers, loads_wire_json

from xian.checkpoint_validation import canonical_hex
from xian.execution_policy import validate_genesis_execution_policy
from xian.node_setup import genesis_sha256
from xian.services.bds import sql
from xian.services.bds.bds import BDS, GENESIS_BLOCK_HASH, initial_block_height
from xian.services.bds.reindex import RpcBlockSource, read_finalized_checkpoint
from xian.services.bds.serializer import canonical_json_text

SNAPSHOT_FORMAT_VERSION = 2
IMPORT_BATCH_SIZE = 1000


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: tuple[str, ...]
    order_by: str
    datetime_columns: frozenset[str] = frozenset()
    decimal_columns: frozenset[str] = frozenset()
    overriding_system_value: bool = False
    import_query: str | None = None

    @property
    def select_query(self) -> str:
        columns = ", ".join(self.columns)
        return f"SELECT {columns} FROM {self.name} ORDER BY {self.order_by};"

    @property
    def insert_query(self) -> str:
        if self.import_query is not None:
            return self.import_query
        columns = ", ".join(self.columns)
        placeholders = ", ".join(f"${index}" for index in range(1, len(self.columns) + 1))
        overriding = " OVERRIDING SYSTEM VALUE" if self.overriding_system_value else ""
        return f"INSERT INTO {self.name} ({columns}){overriding} VALUES ({placeholders});"


TABLE_SPECS = (
    TableSpec(
        name="bds_meta",
        columns=("key", "value", "updated_at"),
        order_by="key ASC",
        datetime_columns=frozenset({"updated_at"}),
        import_query="""
        INSERT INTO bds_meta (key, value, updated_at)
        VALUES ($1, $2, $3)
        ON CONFLICT (key) DO UPDATE SET
            value = EXCLUDED.value,
            updated_at = EXCLUDED.updated_at;
        """.strip(),
    ),
    TableSpec(
        name="blocks",
        columns=(
            "height",
            "block_hash",
            "block_time",
            "block_time_iso",
            "tx_count",
            "app_hash",
            "created_at",
            "protocol",
        ),
        order_by="height ASC",
        datetime_columns=frozenset({"block_time_iso", "created_at"}),
    ),
    TableSpec(
        name="transactions",
        columns=(
            "hash",
            "block_height",
            "block_hash",
            "block_time",
            "tx_index",
            "sender",
            "nonce",
            "contract",
            "function",
            "success",
            "status_code",
            "chi_used",
            "result",
            "payload",
            "envelope",
            "created_at",
        ),
        order_by="block_height ASC, tx_index ASC",
        datetime_columns=frozenset({"created_at"}),
    ),
    TableSpec(
        name="addresses",
        columns=(
            "address",
            "tx_count",
            "first_block_height",
            "first_seen",
            "last_block_height",
            "last_tx_index",
            "last_seen",
            "last_tx_hash",
            "last_contract",
            "last_function",
            "updated_at",
        ),
        order_by="address ASC",
        datetime_columns=frozenset({"first_seen", "last_seen", "updated_at"}),
    ),
    TableSpec(
        name="state_changes",
        columns=(
            "change_id",
            "block_height",
            "block_hash",
            "block_time",
            "tx_hash",
            "tx_index",
            "write_index",
            "key",
            "new_value",
            "previous_change_id",
            "previous_tx_hash",
            "origin_type",
            "created_at",
        ),
        order_by="change_id ASC",
        datetime_columns=frozenset({"created_at"}),
        overriding_system_value=True,
    ),
    TableSpec(
        name="state",
        columns=(
            "key",
            "value",
            "last_change_id",
            "last_tx_hash",
            "last_block_height",
            "updated_at",
        ),
        order_by="key ASC",
        datetime_columns=frozenset({"updated_at"}),
    ),
    TableSpec(
        name="events",
        columns=(
            "id",
            "block_height",
            "tx_hash",
            "tx_index",
            "event_index",
            "contract",
            "event",
            "signer",
            "caller",
            "data_indexed",
            "data",
            "created_at",
        ),
        order_by="id ASC",
        datetime_columns=frozenset({"created_at"}),
        overriding_system_value=True,
    ),
    TableSpec(
        name="rewards",
        columns=(
            "id",
            "block_height",
            "tx_hash",
            "tx_index",
            "reward_index",
            "type",
            "recipient_key",
            "source_contract",
            "value",
            "created_at",
        ),
        order_by="id ASC",
        datetime_columns=frozenset({"created_at"}),
        decimal_columns=frozenset({"value"}),
        overriding_system_value=True,
    ),
    TableSpec(
        name="contracts",
        columns=(
            "name",
            "last_tx_hash",
            "submitted_at_block",
            "submitted_at",
            "source",
            "xsc001",
        ),
        order_by="name ASC",
        datetime_columns=frozenset({"submitted_at"}),
    ),
    TableSpec(
        name="state_patches",
        columns=(
            "hash",
            "block_height",
            "block_hash",
            "block_time",
            "patch_count",
            "patches",
            "created_at",
        ),
        order_by="block_height ASC",
        datetime_columns=frozenset({"created_at"}),
    ),
)


def default_snapshot_output_path(
    *,
    output_dir: Path,
    indexed_height: int | None,
    now: datetime | None = None,
) -> Path:
    resolved_now = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    height_suffix = indexed_height if indexed_height is not None else "empty"
    return output_dir / f"xian-bds-snapshot-h{height_suffix}-{resolved_now}.tar.gz"


def _encode_row_value(spec: TableSpec, column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in spec.datetime_columns:
        return value.isoformat()
    if column in spec.decimal_columns:
        return str(value)
    return value


def _decode_row_value(spec: TableSpec, column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in spec.datetime_columns:
        return datetime.fromisoformat(str(value))
    if column in spec.decimal_columns:
        return Decimal(str(value))
    return value


def serialize_snapshot_row(spec: TableSpec, row: dict[str, Any]) -> dict[str, Any]:
    return {column: _encode_row_value(spec, column, row[column]) for column in spec.columns}


def deserialize_snapshot_row(spec: TableSpec, payload: dict[str, Any]) -> tuple[Any, ...]:
    if set(payload) != set(spec.columns):
        raise ValueError(f"invalid BDS snapshot row columns: {spec.name}")
    return tuple(_decode_row_value(spec, column, payload[column]) for column in spec.columns)


_RUNTIME_JSON_COLUMNS = {
    "transactions": {"result"},
    "state": {"value"},
    "state_changes": {"new_value"},
    "events": {"data", "data_indexed"},
    "state_patches": {"patches"},
}


def _validate_snapshot_value(spec: TableSpec, row: dict[str, Any]) -> None:
    for column in _RUNTIME_JSON_COLUMNS.get(spec.name, ()):
        value = row[column]
        wire = loads_wire_json(value) if isinstance(value, str) else value
        typed = decode_wire_numbers(wire)
        canonical_json_text(typed)


def _snapshot_integer(token: str) -> int:
    # PostgreSQL heights and nanosecond timestamps can exceed the wire safe-integer range.
    if token == "-0":
        raise ValueError("negative zero is not a canonical snapshot integer")
    return int(token)


def _snapshot_rows(path: Path):
    if not path.is_file():
        raise FileNotFoundError(f"snapshot table file missing: {path.name}")
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line, parse_int=_snapshot_integer)


def _snapshot_meta_values(path: Path) -> dict[str, str]:
    values = {}
    for row in _snapshot_rows(path):
        if row["key"] in values:
            raise ValueError("duplicate BDS snapshot metadata key")
        values[row["key"]] = row["value"]
    return values


def _snapshot_chain_identity(genesis: dict[str, Any]) -> dict[str, Any]:
    validate_genesis_execution_policy(genesis)
    return {
        "chain_id": genesis["chain_id"],
        "genesis_sha256": genesis_sha256(genesis),
        "initial_height": initial_block_height(genesis),
    }


def _snapshot_checkpoint(metadata: dict[str, Any]) -> tuple[int | None, str | None, str | None]:
    indexed = metadata.get("indexed")
    if not isinstance(indexed, dict):
        raise ValueError("BDS snapshot indexed metadata missing")
    height = indexed.get("indexed_height")
    block_hash = indexed.get("indexed_block_hash")
    app_hash = indexed.get("indexed_app_hash")
    if height is None and block_hash is None and app_hash is None:
        return None, None, None
    if type(height) is not int or height < 0:
        raise ValueError("BDS snapshot checkpoint height is invalid")
    return height, _snapshot_hash(block_hash), _snapshot_hash(app_hash)


def _snapshot_hash(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("BDS snapshot checkpoint hashes are missing")
    return value.upper()


def _validate_snapshot_history(path: Path, metadata: dict[str, Any], first_height: int) -> None:
    expected = 0
    last = (None, None, None)
    for row in _snapshot_rows(path):
        height = row["height"]
        if type(height) is not int or height != expected:
            raise ValueError(f"BDS snapshot block history is not contiguous at height {expected}")
        block_hash, app_hash = row["block_hash"], row["app_hash"]
        if height == 0 and (block_hash, app_hash) != (GENESIS_BLOCK_HASH, GENESIS_BLOCK_HASH):
            raise ValueError("BDS snapshot genesis block identity is invalid")
        last = (height, _snapshot_hash(block_hash), _snapshot_hash(app_hash))
        expected = first_height if height == 0 else height + 1
    if last != _snapshot_checkpoint(metadata):
        raise ValueError("BDS snapshot checkpoint does not match the block table")


def _preflight_snapshot(root: Path, metadata: dict[str, Any], first_height: int) -> None:
    for spec in TABLE_SPECS:
        count = 0
        for row in _snapshot_rows(root / f"{spec.name}.jsonl"):
            deserialize_snapshot_row(spec, row)
            _validate_snapshot_value(spec, row)
            count += 1
        if metadata.get("tables", {}).get(spec.name, {}).get("row_count") != count:
            raise ValueError(f"BDS snapshot row count mismatch: {spec.name}")
    meta_rows = _snapshot_meta_values(root / "bds_meta.jsonl")
    if meta_rows.get("schema_version") != str(sql.SCHEMA_VERSION):
        raise ValueError("BDS snapshot schema metadata mismatch")
    if (
        "chain" in metadata
        and meta_rows.get("genesis_sha256") != metadata["chain"]["genesis_sha256"]
    ):
        raise ValueError("BDS snapshot genesis does not match the indexed database")
    _validate_snapshot_history(root / "blocks.jsonl", metadata, first_height)


def _safe_extract_snapshot(archive: tarfile.TarFile, destination: Path) -> None:
    destination_resolved = destination.resolve()
    for member in archive.getmembers():
        member_path = (destination / member.name).resolve()
        if destination_resolved not in member_path.parents and member_path != destination_resolved:
            raise ValueError(f"unsafe snapshot member path: {member.name}")
    archive.extractall(path=destination, filter="data")


def _publish_archive(staged: Path, output: Path, force: bool) -> None:
    if force:
        if output.exists():
            staged.chmod(output.stat().st_mode & 0o777)
        staged.replace(output)
        return

    # Another export can finish while this one is reading the database.
    try:
        output.hardlink_to(staged)
    except FileExistsError:
        raise
    except OSError:
        # A backup volume may lack hard links. Reserve the name exclusively.
        output.touch(exist_ok=False)
        try:
            staged.replace(output)
        except OSError:
            output.unlink(missing_ok=True)
            raise


async def export_bds_snapshot(
    *,
    bds: BDS,
    output_path: Path,
    force: bool = False,
    genesis: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if output_path.exists() and not force:
        raise FileExistsError(f"snapshot already exists: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    status = await bds.get_status()

    with TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)
        metadata: dict[str, Any] = {
            "snapshot_format_version": SNAPSHOT_FORMAT_VERSION,
            "schema_version": sql.SCHEMA_VERSION,
            "exported_at": datetime.now(UTC).isoformat(),
            "spool_pending_count": status["spool_pending_count"],
            "tables": {},
        }
        if genesis is not None:
            metadata["chain"] = _snapshot_chain_identity(genesis)

        async with bds.db.acquire() as connection:
            async with connection.transaction(isolation="repeatable_read", readonly=True):
                indexed = dict(await connection.fetchrow(sql.select_index_status()))
                indexed.pop("indexed_first_height", None)
                indexed.pop("indexed_first_native_height", None)
                if isinstance(block_time := indexed.get("indexed_block_time_iso"), datetime):
                    indexed["indexed_block_time_iso"] = block_time.isoformat()
                metadata["indexed"] = indexed
                for spec in TABLE_SPECS:
                    row_count = 0
                    table_path = temp_root / f"{spec.name}.jsonl"
                    with table_path.open("w", encoding="utf-8") as handle:
                        async for record in connection.cursor(spec.select_query):
                            serialized = serialize_snapshot_row(spec, dict(record))
                            handle.write(
                                json.dumps(
                                    serialized,
                                    separators=(",", ":"),
                                    sort_keys=True,
                                )
                            )
                            handle.write("\n")
                            row_count += 1
                    metadata["tables"][spec.name] = {"row_count": row_count}

        _preflight_snapshot(temp_root, metadata, bds.first_height)
        metadata_path = temp_root / "metadata.json"
        metadata_path.write_text(
            json.dumps(metadata, indent=2, sort_keys=True),
            encoding="utf-8",
        )

        with TemporaryDirectory(dir=output_path.parent) as archive_dir:
            staged = Path(archive_dir) / output_path.name
            with tarfile.open(staged, "w:gz") as archive:
                archive.add(metadata_path, arcname="metadata.json")
                for spec in TABLE_SPECS:
                    name = f"{spec.name}.jsonl"
                    archive.add(temp_root / name, arcname=name)
            _publish_archive(staged, output_path, force)

    return {
        "output_path": str(output_path),
        "indexed_height": indexed["indexed_height"],
        "spool_pending_count": status["spool_pending_count"],
        "tables": metadata["tables"],
    }


async def import_bds_snapshot(
    *,
    bds: BDS,
    snapshot_path: Path,
    clear_spool: bool = False,
    trusted_block_source: RpcBlockSource | None = None,
    expected_sha256: str | None = None,
    genesis: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not snapshot_path.exists():
        raise FileNotFoundError(f"snapshot not found: {snapshot_path}")

    with TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)
        metadata = _unpack_snapshot(snapshot_path, temp_root, expected_sha256)
        chain = _verify_snapshot_identity(metadata, genesis, expected_sha256 is not None)
        await _verify_snapshot_indexed_chain_state(
            metadata=metadata,
            trusted_block_source=trusted_block_source,
            chain_id=chain["chain_id"] if chain is not None else None,
            checksum_verified=expected_sha256 is not None,
        )

        _preflight_snapshot(temp_root, metadata, bds.first_height)
        if not clear_spool:
            # An unreadable retained entry would make compaction fail after
            # commit. Recheck at compaction before deleting any files.
            bds.validated_spool_blocks()

        async with bds.db.acquire() as connection, connection.transaction():
            await bds.replace_schema(connection)
            await _restore_snapshot_rows(connection, temp_root)

    if clear_spool:
        bds.clear_spool()
    compacted = await bds.compact_spool()
    status = await bds.get_status()
    return {
        "snapshot_path": str(snapshot_path),
        "indexed_height": status["indexed"]["indexed_height"],
        "tables": metadata.get("tables", {}),
        "clear_spool": clear_spool,
        "compacted": compacted,
        "status": status,
    }


def _unpack_snapshot(path: Path, destination: Path, expected_sha256: str | None) -> dict:
    with path.open("rb") as handle:
        if expected_sha256 is not None:
            checksum = canonical_hex(expected_sha256, "trusted BDS snapshot SHA-256")
            if hashlib.file_digest(handle, "sha256").hexdigest() != checksum:
                raise ValueError("BDS snapshot archive SHA-256 mismatch")
            handle.seek(0)
        with tarfile.open(fileobj=handle, mode="r:gz") as archive:
            _safe_extract_snapshot(archive, destination)
    metadata = json.loads((destination / "metadata.json").read_text(encoding="utf-8"))
    if metadata.get("snapshot_format_version") != SNAPSHOT_FORMAT_VERSION:
        raise ValueError("unsupported BDS snapshot format version")
    if metadata.get("schema_version") != sql.SCHEMA_VERSION:
        raise ValueError("BDS snapshot schema version mismatch")
    return metadata


def _verify_snapshot_identity(
    metadata: dict, genesis: dict | None, checksum_verified: bool
) -> dict | None:
    chain = _snapshot_chain_identity(genesis) if genesis is not None else None
    if checksum_verified and (chain is None or metadata.get("chain") != chain):
        raise ValueError("Pinned BDS snapshot must identify the local chain and genesis")
    if chain is not None and metadata.get("chain") != chain:
        raise ValueError("BDS snapshot identifies a different chain or genesis")
    return chain


async def _restore_snapshot_rows(connection, root: Path) -> None:
    for spec in TABLE_SPECS:
        rows = (
            deserialize_snapshot_row(spec, row)
            for row in _snapshot_rows(root / f"{spec.name}.jsonl")
        )
        for batch in batched(rows, IMPORT_BATCH_SIZE):
            await connection.executemany(spec.insert_query, batch)
        if spec.overriding_system_value:
            identity = spec.columns[0]
            await connection.execute(
                f"""
                SELECT setval(pg_get_serial_sequence('{spec.name}', '{identity}'),
                              COALESCE((SELECT MAX({identity}) FROM {spec.name}), 1), true);
                """
            )


async def _verify_snapshot_indexed_chain_state(
    *,
    metadata: dict[str, Any],
    trusted_block_source: RpcBlockSource | None,
    chain_id: str | None,
    checksum_verified: bool,
) -> None:
    height, block_hash, app_hash = _snapshot_checkpoint(metadata)
    if height is None:
        raise ValueError("BDS snapshot has no indexed checkpoint to restore")
    if checksum_verified:
        return
    if trusted_block_source is None or height == 0:
        raise ValueError(
            "BDS snapshot requires a trusted SHA-256 or a locally verifiable checkpoint"
        )
    await trusted_block_source.execution_schedule()
    trusted_block_hash, trusted_app_hash = await read_finalized_checkpoint(
        trusted_block_source, height, chain_id
    )
    if trusted_block_hash != block_hash:
        raise ValueError("BDS snapshot indexed block hash mismatch")
    if trusted_app_hash != app_hash:
        raise ValueError("BDS snapshot indexed app hash mismatch")

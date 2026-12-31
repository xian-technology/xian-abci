from __future__ import annotations

import ast
import asyncio
import json
import shutil
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from itertools import batched
from pathlib import Path
from timeit import default_timer as timer
from typing import Any, NamedTuple

from loguru import logger
from xian_runtime_types.encoding import decode_wire_numbers
from xian_vm_core import schedule_protocol_at

from xian.execution_policy import genesis_schedule_text, validate_genesis_execution_policy
from xian.node_setup import genesis_sha256
from xian.perf import NoopPerfTracker
from xian.services.bds import market_sql, sql
from xian.services.bds.candles import CandleSourceSpec, get_candle_source_spec
from xian.services.bds.config import BdsConfig
from xian.services.bds.database import DB
from xian.services.bds.payloads import BdsBlockPayload, BdsTransactionPayload
from xian.services.bds.serializer import (
    canonical_decimal,
    canonical_json_text,
    postgres_json,
    postgres_text,
    projected_row,
    utc_datetime,
)
from xian.utils.state_patches import StatePatchManager

GENESIS_BLOCK_HASH = "GENESIS"
GENESIS_TX_HASH = "GENESIS"
GENESIS_CREATED_AT = datetime(1970, 1, 1, tzinfo=timezone.utc)
XSC001_REQUIRED_EXPORTS = {
    "change_metadata": ("key", "value"),
    "transfer": ("amount", "to"),
    "approve": ("amount", "to"),
    "transfer_from": ("amount", "to", "main_account"),
    "balance_of": ("address",),
}


def _jsonb_param(value: Any) -> str:
    return postgres_json(canonical_json_text(value))


def _nullable_jsonb_param(value: Any) -> str | None:
    if value is None:
        return None
    return _jsonb_param(value)


def _receipt_rewards(
    result: dict[str, Any],
) -> Iterator[tuple[str, str | None, str | None, Decimal]]:
    if records := result.get("reward_records"):
        for record in records:
            yield (
                str(record.get("type", "")),
                postgres_text(key) if (key := record.get("recipient_key")) is not None else None,
                record.get("source_contract"),
                canonical_decimal(record.get("value", 0)),
            )
        return

    for reward_type, rewards in (result.get("rewards") or {}).items():
        for recipient_key, value in rewards.items():
            yield reward_type, postgres_text(recipient_key), None, canonical_decimal(value)


def _json_text(document: str | None) -> str | None:
    """A stored JSON document as text: a string without its quotes, null as nothing."""
    if document is None:
        return None
    value = json.loads(document)
    return value if value is None or isinstance(value, str) else document


def _normalize_token_balance(
    raw_value: str | None,
    numeric_value: Decimal | None,
) -> str | None:
    if numeric_value is not None:
        return f"{numeric_value:f}"
    return _json_text(raw_value)


def _is_name_call(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name


def _has_export_decorator(node: ast.FunctionDef) -> bool:
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Name) and decorator.id == "export":
            return True
        if _is_name_call(decorator, "export"):
            return True
    return False


def _positional_arg_names(node: ast.FunctionDef) -> tuple[str, ...]:
    return tuple(arg.arg for arg in node.args.posonlyargs + node.args.args)


def _assigns_balances_hash(node: ast.AST) -> bool:
    if isinstance(node, ast.Assign):
        targets = node.targets
        value = node.value
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
        value = node.value
    else:
        return False

    return (
        value is not None
        and _is_name_call(value, "Hash")
        and any(isinstance(target, ast.Name) and target.id == "balances" for target in targets)
    )


def _source_has_xsc001_surface(source: str) -> bool:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False

    has_balances_hash = False
    exported_functions: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        if _assigns_balances_hash(node):
            has_balances_hash = True
            continue
        if isinstance(node, ast.FunctionDef) and _has_export_decorator(node):
            exported_functions[node.name] = _positional_arg_names(node)

    if not has_balances_hash:
        return False

    return all(
        exported_functions.get(function_name) == required_args
        for function_name, required_args in XSC001_REQUIRED_EXPORTS.items()
    )


@dataclass(frozen=True, slots=True)
class SpoolFileInfo:
    path: Path
    size_bytes: int


@dataclass(frozen=True, slots=True)
class SpoolStatusSnapshot:
    files: tuple[SpoolFileInfo, ...]
    total_bytes: int
    oldest_pending: dict[str, Any] | None
    newest_pending: dict[str, Any] | None


class _StateWrite(NamedTuple):
    tx_hash: str
    tx_index: int
    write_index: int
    key: str
    value: str
    origin: str


def _system_transaction(payload: BdsBlockPayload, tx_index: int) -> BdsTransactionPayload:
    """The pseudo-transaction of what the chain itself changed in a block.

    The receipt repeats the changes of the block's patches. Those are indexed
    from their bundles, which say which patch made them.
    """
    patched = {
        (change["key"], _jsonb_param(change["value"]))
        for execution in payload.state_patches
        for change in execution.get("changes", [])
    }
    receipt = payload.system_receipt
    call = {"sender": "sys", "nonce": 0, "contract": "SYSTEM", "function": "SYSTEM", "kwargs": {}}
    return BdsTransactionPayload(
        tx_index=tx_index,
        envelope={"kind": "system"},
        payload=call,
        tx_result={
            "hash": f"SYSTEM_{payload.block_meta['height']}",
            "status": 0,
            "chi_used": 0,
            "events": receipt["events"],
            "state": [
                change
                for change in receipt["state"]
                if (change["key"], _jsonb_param(change["value"])) not in patched
            ],
        },
    )


async def _write_state_changes(
    connection,
    block_meta: dict[str, Any],
    block_time: datetime,
    writes: list[_StateWrite],
) -> None:
    if writes:
        # Column arrays retain receipt order and keep the parameter count fixed.
        await connection.execute(
            sql.write_state_changes(),
            block_meta["height"],
            block_meta["hash"],
            block_meta["nanos"],
            block_time,
            *zip(*writes, strict=True),
        )


@dataclass(slots=True)
class _BlockProjectionBatches:
    addresses: list[tuple[Any, ...]] = field(default_factory=list)
    rewards: list[tuple[Any, ...]] = field(default_factory=list)
    events: list[tuple[Any, ...]] = field(default_factory=list)
    state_writes: list[_StateWrite] = field(default_factory=list)

    async def flush(self, connection) -> None:
        for query, rows in (
            (sql.upsert_address_activity, self.addresses),
            (sql.insert_reward, self.rewards),
        ):
            if rows:
                await connection.executemany(query(), rows)
        if self.events:
            # The block projection lock serializes writers. Unlike nextval(), the
            # committed maximum does not advance when the block rolls back.
            start = await connection.fetchval(sql.next_event_id())
            await connection.executemany(
                sql.insert_event(), ((*row, i) for i, row in enumerate(self.events, start))
            )


class BdsHistoryError(RuntimeError):
    """The stored block history must be recovered before indexing can continue."""


def initial_block_height(genesis: dict) -> int:
    return max(int(genesis.get("initial_height") or 1), 1)


async def _verify_indexed_genesis(reader, genesis: dict) -> None:
    if await reader.fetchval(sql.select_genesis_sha256()) != genesis_sha256(genesis):
        raise BdsHistoryError(
            "BDS genesis is missing or differs from this home. Use a matching database, "
            "restore a verified BDS snapshot or reset and rebuild from retained history."
        )


class BDS:
    CATCHUP_RETRY_DELAY_SECONDS = 2.0
    PUBLICATION_RETRY_SECONDS = 0.025
    SPOOL_COMPACTION_BATCH_SIZE = 1_000

    def __init__(self, config: BdsConfig, *, profiler=None):
        self.config = config
        self.profiler = profiler or NoopPerfTracker()
        self.db = DB(config)
        self.spool_dir = Path(config.spool_dir or ".bds-spool")
        self._catchup_task: asyncio.Task | None = None
        self._indexed_height: int | None = None
        self._retention_tip: tuple[str, str] | None = None
        self._history_checked = False
        self._history_error: str | None = None
        self.first_height = 1
        self._genesis_app_hash = ""
        self._chain_id = ""
        self._genesis_sha256 = ""
        self._indexing_error: str | None = None
        self._block_source = None
        self._reindexer = None

    @property
    def index_ready(self) -> bool:
        return self._history_checked

    async def open_storage(self) -> None:
        await self.db.init_pool()

    async def reset_schema(self) -> None:
        async with self.db.acquire() as connection, connection.transaction():
            await self.replace_schema(connection)

    async def replace_schema(self, connection) -> None:
        """Recreate BDS tables inside the caller's transaction."""
        await connection.execute(sql.drop_all_tables())
        await self._create_schema(connection)
        self._history_checked = False
        self._history_error = None
        self._indexed_height = None

    async def ensure_schema(self) -> None:
        await self._prepare_schema()

    async def initialize_storage(
        self,
        genesis: dict,
        *,
        reset: bool = False,
    ) -> None:
        self._history_checked = False
        validate_genesis_execution_policy(genesis)
        self.follow_chain_start(genesis)
        await self.open_storage()
        if reset:
            await self.reset_schema()
        else:
            await self.ensure_schema()

        if await self.db.has_entries("blocks"):
            await _verify_indexed_genesis(self.db, genesis)
        else:
            await self.process_genesis_block(genesis)

    def follow_chain_start(self, genesis: dict) -> None:
        self.first_height = initial_block_height(genesis)
        self._chain_id = genesis.get("chain_id", "")
        self._genesis_sha256 = genesis_sha256(genesis)
        self._genesis_app_hash = genesis.get("abci_genesis", {}).get("hash", "").upper()

    def start(
        self,
        genesis: dict,
        state_patch_manager: StatePatchManager,
        block_committed: asyncio.Event,
        committed_block_meta: Callable[[], dict],
    ) -> None:
        """Start the committed-height follower on the node's runtime loop."""
        if self._catchup_task is not None:
            return
        self.follow_chain_start(genesis)
        from xian.services.bds.reindex import BdsReindexer, MalachiteRpcClient

        self._block_source = MalachiteRpcClient(self.config.rpc_url)
        self._reindexer = BdsReindexer(
            bds=self,
            block_source=self._block_source,
            state_patch_manager=state_patch_manager,
            chain_id=genesis["chain_id"],
            read_committed_block=self._block_source.committed_block,
            profiler=self.profiler,
        )
        self._catchup_task = asyncio.create_task(
            self._run_catchup(genesis, block_committed, committed_block_meta),
            name="xian-bds-follower",
        )

    async def close(self) -> None:
        if self._catchup_task is not None:
            self._catchup_task.cancel()
            await asyncio.gather(self._catchup_task, return_exceptions=True)
            self._catchup_task = None
        if self._block_source is not None:
            await self._block_source.close()
            self._block_source = None
        self._reindexer = None
        await self.db.close_pool()

    def _read_spool_file(self, spool_path: Path) -> BdsBlockPayload:
        try:
            return BdsBlockPayload.from_spool_dict(
                json.loads(spool_path.read_text(encoding="utf-8"))
            )
        except (ValueError, LookupError, TypeError, AttributeError) as exc:
            raise ValueError(
                f"BDS spool file {spool_path} is not readable: {type(exc).__name__}: {exc}"
            ) from exc

    def _pending_spool_files(self) -> list[Path]:
        return sorted(self.spool_dir.glob("*.json"))

    def _pending_spool_file_infos(self) -> list[SpoolFileInfo]:
        pending: list[SpoolFileInfo] = []
        for path in self._pending_spool_files():
            try:
                pending.append(SpoolFileInfo(path=path, size_bytes=path.stat().st_size))
            except FileNotFoundError:
                continue
        return pending

    def clear_spool(self) -> None:
        for path in self.spool_dir.glob("*.json*"):
            path.unlink(missing_ok=True)

    def _next_expected_height(self) -> int:
        return max((self._indexed_height or 0) + 1, self.first_height)

    def validated_spool_blocks(self) -> dict[Path, tuple[int, str, str]]:
        blocks = {}
        for path in self._pending_spool_files():
            payload = self._read_spool_file(path)
            blocks[path] = (
                payload.block_meta["height"],
                payload.block_meta["hash"],
                payload.app_hash,
            )
        return blocks

    async def compact_spool(self) -> dict[str, Any]:
        blocks = self.validated_spool_blocks()
        indexed_height = await self.db.fetchval("SELECT MAX(height) FROM blocks")
        removed_files = 0
        removed_bytes = 0
        removed_temp_files = 0

        for temp_path in self.spool_dir.glob("*.json.tmp"):
            removed_temp_files += 1
            temp_path.unlink(missing_ok=True)

        if indexed_height is not None:
            candidates = (
                (path, identity)
                for path, identity in blocks.items()
                if identity[0] <= indexed_height
            )
            for batch in batched(candidates, self.SPOOL_COMPACTION_BATCH_SIZE):
                heights = [height for _, (height, _, _) in batch]
                rows = await self.db.fetch(sql.select_block_identities(), [heights])
                indexed = {(row["height"], row["block_hash"], row["app_hash"]) for row in rows}
                for path, identity in batch:
                    if identity in indexed:
                        removed_bytes += path.stat().st_size
                        removed_files += 1
                        path.unlink(missing_ok=True)

        return {
            "indexed_height": indexed_height,
            "removed_files": removed_files,
            "removed_bytes": removed_bytes,
            "removed_temp_files": removed_temp_files,
            "kept_files": len(self._pending_spool_files()),
        }

    async def drain_spool(self, *, timeout_seconds: float = 60.0) -> dict[str, Any]:
        """Offline recovery for payloads left by a spool-based node."""
        await self._refresh_indexed_height()
        timed_out = False
        try:
            async with asyncio.timeout(timeout_seconds):
                while not await self._drain_available_spool():
                    await asyncio.sleep(self.CATCHUP_RETRY_DELAY_SECONDS)
        except TimeoutError:
            timed_out = True

        compacted = await self.compact_spool()
        status = await self.get_status()
        return {
            "worker_started": True,
            "timed_out": timed_out,
            "timeout_seconds": timeout_seconds,
            "compacted": compacted,
            "status": status,
        }

    async def _drain_available_spool(self) -> bool:
        for path, (height, _, _) in self.validated_spool_blocks().items():
            expected = self._next_expected_height()
            if height < expected:
                continue
            if height != expected or not await self.persist_block(self._read_spool_file(path)):
                return False
            self._indexed_height = height
        return True

    def _spool_entry_metadata(self, spool_file: SpoolFileInfo) -> dict[str, Any]:
        entry = {"file": spool_file.path.name, "size_bytes": spool_file.size_bytes}
        try:
            loaded_payload = self._read_spool_file(spool_file.path)
        except ValueError as exc:
            # The follower does not need the file, so the status stays available.
            return {**entry, "error": str(exc)}
        return {
            **entry,
            "block_height": loaded_payload.block_meta["height"],
            "block_hash": loaded_payload.block_meta["hash"],
            "block_time": utc_datetime(loaded_payload.block_time).isoformat(),
            "tx_count": len(loaded_payload.transactions),
            "state_patch_count": len(loaded_payload.state_patches),
            "app_hash": loaded_payload.app_hash,
        }

    def _spool_status_snapshot(self) -> SpoolStatusSnapshot:
        files = tuple(self._pending_spool_file_infos())
        return SpoolStatusSnapshot(
            files=files,
            total_bytes=sum(spool_file.size_bytes for spool_file in files),
            oldest_pending=(self._spool_entry_metadata(files[0]) if files else None),
            newest_pending=(self._spool_entry_metadata(files[-1]) if files else None),
        )

    async def get_status(self, *, current_block_height: int | None = None) -> dict[str, Any]:
        return await self._get_status(current_block_height, verify_history=True)

    def _can_confirm_height(self) -> bool:
        return bool(
            self.index_ready
            and self._genesis_sha256
            and self._indexing_error is None
            and self._catchup_task is not None
            and not self._catchup_task.done()
        )

    async def _verified_database(self, query: str, height: int, *identity: str) -> bool:
        return (
            await self.db.fetchval(
                query,
                (
                    height,
                    self._genesis_sha256,
                    str(sql.SCHEMA_VERSION),
                    *identity,
                ),
            )
            is True
        )

    async def retention_height(self, committed_height: int) -> int:
        """Keep the verified follower tip itself for restart verification."""
        # Startup verifies continuity and every append commits the next height.
        # Probe that exact row and database identity in one SQL snapshot. Never
        # accept an arbitrary MAX(height) or a cached value during an outage.
        height = self._indexed_height
        if type(height) is not int or not 0 < height <= committed_height:
            return 0
        genesis, identity = self._genesis_sha256, self._retention_tip
        if not self._can_confirm_height() or identity is None:
            return 0
        try:
            async with asyncio.timeout(1):
                confirmed = await self._verified_database(
                    sql.verify_retention_height(), height, *identity
                )
        except Exception:
            return 0
        if not confirmed or not self._still_covers(height, genesis, identity):
            return 0
        return height

    def _still_covers(self, height: int, genesis: str, identity: tuple[str, str]) -> bool:
        # A refresh or reset can run concurrently with the database probe.
        return (
            self._can_confirm_height()
            and self._genesis_sha256 == genesis
            and type(self._indexed_height) is int
            and self._retention_tip is not None
            and (
                self._indexed_height > height
                or (self._indexed_height == height and self._retention_tip == identity)
            )
        )

    async def graphql_readiness(self, *, probe: str, current_block_height: int | None) -> dict:
        """Check the verified follower and its live reader without rescanning history."""
        identity = self._retention_tip
        if not self._chain_id or identity is None or current_block_height is None:
            return {"ready": False}
        status = await self._get_status(current_block_height, verify_history=False)
        if status["alerts"] or status["index_height_delta"] != 0:
            return {"ready": False}
        reader_matches = await self._verified_database(
            sql.verify_graphql_reader(), current_block_height, *identity, "xian-graphql-" + probe
        )
        if (
            not reader_matches
            or not self._can_confirm_height()
            or (self._indexed_height, self._retention_tip) != (current_block_height, identity)
        ):
            return {"ready": False}
        return {
            "ready": True,
            "probe": probe,
            "height": current_block_height,
            "block_hash": identity[0],
            "chain_id": self._chain_id,
            "genesis_sha256": self._genesis_sha256,
            "schema_version": sql.SCHEMA_VERSION,
        }

    async def get_monitoring_status(
        self, *, current_block_height: int, current_block_nanos: int | None = None
    ) -> dict[str, Any]:
        status = await self._get_status(current_block_height, verify_history=False)
        indexed = status["indexed"]
        indexed_height = indexed["indexed_height"]
        indexed_nanos = indexed["indexed_block_time"]
        if indexed_height == current_block_height:
            status["indexed_time_lag_seconds"] = 0.0
        elif indexed_height and current_block_nanos is not None and indexed_nanos is not None:
            status["indexed_time_lag_seconds"] = max(current_block_nanos - indexed_nanos, 0) / 1e9

        if status["db_status"] != "ok" or indexed_height is None or self._block_source is None:
            return status
        next_height = max(indexed_height + 1, self.first_height)
        status["next_required_height"] = next_height
        try:
            async with asyncio.timeout(1):
                earliest = await self._block_source.earliest_height()
        except Exception as exc:
            logger.bind(error_type=type(exc).__name__).debug("BDS retention status unavailable")
            return status
        if earliest <= 0:
            return status

        margin = next_height - earliest
        status["earliest_retained_height"] = earliest
        status["retained_history_margin_blocks"] = margin
        if margin < 0:
            status["alerts"].append(
                {
                    "level": "error",
                    "code": "index_history_pruned",
                    "message": "The node no longer retains the next required BDS block",
                }
            )
        return status

    async def _get_status(
        self, current_block_height: int | None, *, verify_history: bool
    ) -> dict[str, Any]:
        spool_snapshot = self._spool_status_snapshot()

        db_status = "ok"
        db_error = None
        history_error = None
        indexed = {
            "indexed_block_count": 0,
            "indexed_height": None,
            "indexed_block_hash": None,
            "indexed_block_time": None,
            "indexed_block_time_iso": None,
            "indexed_tx_count": None,
            "indexed_app_hash": None,
        }
        try:
            if verify_history:
                row = await self.db.fetchrow(sql.select_index_status())
                if row is not None:
                    self._validated_indexed_height(row)
                    indexed = {field: row[field] for field in indexed}
                    self._history_error = None
            else:
                row = await self.db.fetchrow(sql.select_indexed_tip())
                if self._history_error is not None:
                    raise BdsHistoryError(self._history_error)
                # The follower verifies continuity at startup. Every subsequent
                # write claims exactly the next height inside its SQL transaction.
                if self._history_checked and row is not None:
                    indexed.update(row)
                    height = indexed["indexed_height"]
                    indexed["indexed_block_count"] = (
                        1 if height == 0 else height - self.first_height + 2
                    )
        except BdsHistoryError as exc:
            db_status = "error"
            history_error = db_error = str(exc)
            self._record_history_gap(exc)
        except Exception as exc:
            indexed["indexed_height"] = self._indexed_height
            db_status = "error"
            db_error = f"{type(exc).__name__}: {exc}"

        indexed_height = indexed["indexed_height"]
        index_height_delta = None
        height_lag = None
        if isinstance(current_block_height, int) and isinstance(indexed_height, int):
            index_height_delta = current_block_height - indexed_height
            height_lag = max(index_height_delta, 0)

        # Legacy status clients display storage for the configured spool path.
        disk_path = self.spool_dir.absolute()
        while not disk_path.exists():
            disk_path = disk_path.parent
        disk_usage = shutil.disk_usage(disk_path)

        pool_stats: dict[str, Any] | None = None
        if self.db.pool is not None:
            try:
                size = self.db.pool.get_size()
                idle = self.db.pool.get_idle_size()
                max_size = self.db.pool.get_max_size()
                min_size = self.db.pool.get_min_size()
                in_use = max(size - idle, 0)
                utilization = (in_use / max_size) if max_size > 0 else 0.0
                pool_stats = {
                    "size": size,
                    "idle": idle,
                    "in_use": in_use,
                    "max_size": max_size,
                    "min_size": min_size,
                    "utilization": utilization,
                }
            except Exception as exc:  # asyncpg API quirks — don't fail status
                logger.bind(error_type=type(exc).__name__).debug("Unable to collect pool stats")

        alerts: list[dict[str, Any]] = []
        if self._indexing_error:
            alerts.append(
                {"level": "error", "code": "indexing_failed", "message": self._indexing_error}
            )
        if history_error is not None:
            alerts.append({"level": "error", "code": "index_history_gap", "message": history_error})
        elif db_status != "ok":
            alerts.append(
                {
                    "level": "error",
                    "code": "db_unavailable",
                    "message": "BDS database status is degraded",
                }
            )
        if len(spool_snapshot.files) >= self.config.spool_warn_entries:
            alerts.append(
                {
                    "level": "warning",
                    "code": "spool_entries_high",
                    "message": "BDS spool entry count exceeded warning threshold",
                    "threshold": self.config.spool_warn_entries,
                    "value": len(spool_snapshot.files),
                }
            )
        if spool_snapshot.total_bytes >= self.config.spool_warn_bytes:
            alerts.append(
                {
                    "level": "warning",
                    "code": "spool_bytes_high",
                    "message": "BDS spool size exceeded warning threshold",
                    "threshold": self.config.spool_warn_bytes,
                    "value": spool_snapshot.total_bytes,
                }
            )
        if disk_usage.free <= self.config.disk_free_warn_bytes:
            alerts.append(
                {
                    "level": "warning",
                    "code": "disk_free_low",
                    "message": "Low free disk space on BDS spool filesystem",
                    "threshold": self.config.disk_free_warn_bytes,
                    "value": disk_usage.free,
                }
            )
        if isinstance(index_height_delta, int) and index_height_delta < 0:
            alerts.append(
                {
                    "level": "error",
                    "code": "indexed_height_ahead",
                    "message": "BDS indexed height is ahead of the current chain height",
                    "current_block_height": current_block_height,
                    "indexed_height": indexed_height,
                    "value": abs(index_height_delta),
                }
            )

        has_height_lag = isinstance(height_lag, int) and height_lag > 0

        running = self._catchup_task is not None and not self._catchup_task.done()
        return {
            "worker_running": running,
            "index_ready": self.index_ready,
            "catchup_running": running,
            "spool_dir": str(self.spool_dir),
            "spool_pending_count": len(spool_snapshot.files),
            "spool_total_bytes": spool_snapshot.total_bytes,
            "spool_oldest_pending": spool_snapshot.oldest_pending,
            "spool_newest_pending": spool_snapshot.newest_pending,
            "storage": {
                "filesystem_total_bytes": disk_usage.total,
                "filesystem_used_bytes": disk_usage.used,
                "filesystem_free_bytes": disk_usage.free,
            },
            "db_status": db_status,
            "db_error": db_error,
            "pool": pool_stats,
            "indexed": indexed,
            "current_block_height": current_block_height,
            "index_height_delta": index_height_delta,
            "height_lag": height_lag,
            "catching_up": has_height_lag,
            "alerts": alerts,
        }

    async def _refresh_indexed_height(self) -> int | None:
        self._history_checked = False
        self._retention_tip = None
        span = await self.db.fetchrow(sql.select_indexed_block_span())
        try:
            self._indexed_height = self._validated_indexed_height(span)
            # Offline spool maintenance has no running RPC follower.
            if self._reindexer is not None and self._indexed_height:
                await self._verify_native_tip(self._indexed_height)
        except BdsHistoryError as exc:
            self._record_history_gap(exc)
            raise
        self._history_checked = True
        self._history_error = None
        return self._indexed_height

    async def _verify_native_tip(self, height: int) -> None:
        tip = await self.db.fetchrow(sql.select_indexed_tip())
        checkpoint = await self._reindexer.index_checkpoint(height)
        if tip["indexed_height"] != height or checkpoint != (
            tip["indexed_block_hash"],
            tip["indexed_app_hash"],
        ):
            raise BdsHistoryError(f"BDS tip disagrees with native block {height}")
        self._retention_tip = checkpoint

    def _record_history_gap(self, error: BdsHistoryError) -> None:
        self._history_error = str(error)
        self._indexed_height = None
        self._history_checked = False

    def _validated_indexed_height(self, span) -> int | None:
        last = span["indexed_height"]
        if last is None:
            return None
        first = span["indexed_first_height"]
        native_start = span["indexed_first_native_height"]
        if first == 0:
            expected_count = 1 if last == 0 else last - self.first_height + 2
            expected_native_start = None if last == 0 else self.first_height
            if (
                span["indexed_block_count"] == expected_count
                and native_start == expected_native_start
            ):
                return last
        raise BdsHistoryError(
            f"BDS block history through height {last} is not contiguous from genesis "
            f"and initial height {self.first_height}. Restore a verified BDS snapshot or "
            "reset and rebuild from retained history."
        )

    async def _run_catchup(
        self,
        genesis: dict,
        block_committed: asyncio.Event,
        committed_block_meta: Callable[[], dict],
    ) -> None:
        initialized = False
        publication_delay = self.PUBLICATION_RETRY_SECONDS
        while True:
            try:
                if not initialized:
                    await self.initialize_storage(genesis)
                    initialized = True
                if not self._history_checked:
                    await self._refresh_indexed_height()

                block_committed.clear()
                local_height = committed_block_meta()["height"]
                indexable_height = local_height
                if self._next_expected_height() <= local_height:
                    # The application commits before the Rust host publishes the
                    # block and receipt atomically. Index only published history.
                    indexable_height = min(local_height, await self._block_source.latest_height())
                await self._catch_up_once(indexable_height)
                self._indexing_error = None
                # Application commit often precedes Rust publication by milliseconds.
                # Waiting an entire idle poll here can keep the index a block behind.
                poll = self.config.catchup_poll_seconds
                if indexable_height < local_height:
                    delay = min(publication_delay, poll)
                    publication_delay = min(delay * 2, poll)
                else:
                    delay = poll if self.config.catchup_enabled else None
                    publication_delay = self.PUBLICATION_RETRY_SECONDS
                with suppress(TimeoutError):
                    await asyncio.wait_for(block_committed.wait(), timeout=delay)
            except Exception as exc:
                self._indexing_error = (
                    str(exc)
                    if isinstance(exc, BdsHistoryError)
                    else (
                        f"Indexing from block {self._next_expected_height()} failed "
                        f"({type(exc).__name__}). Check Postgres and retained RPC history."
                    )
                )
                logger.bind(next_height=self._next_expected_height()).exception(
                    "BDS follower failed; retrying"
                )
                if not initialized:
                    await self.db.close_pool()
                await asyncio.sleep(self.CATCHUP_RETRY_DELAY_SECONDS)

    async def _catch_up_once(self, committed_height: int) -> None:
        for height in range(self._next_expected_height(), committed_height + 1):
            self._retention_tip = await self._reindexer.index_block(height)
            self._indexed_height = height

    async def get_spool_entries(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        pending_spool = self._pending_spool_file_infos()
        selected = pending_spool[offset : offset + limit]
        return [self._spool_entry_metadata(spool_file) for spool_file in selected]

    async def _prepare_schema(self) -> None:
        has_meta = await self.db.fetchval("SELECT to_regclass('public.bds_meta')")
        current_version = await self.db.fetchval(sql.select_schema_version()) if has_meta else None
        if current_version is None:
            if await self._managed_tables_present():
                raise BdsHistoryError(
                    "BDS schema metadata is missing for existing tables; "
                    "reset BDS storage before starting the current runtime"
                )
        elif str(current_version) != str(sql.SCHEMA_VERSION):
            raise BdsHistoryError(
                f"BDS schema version {current_version!r} does not match runtime schema "
                f"version {sql.SCHEMA_VERSION}; reset BDS storage and reindex or import "
                "a compatible BDS snapshot before starting the current runtime"
            )

        async with self.db.acquire() as connection, connection.transaction():
            await self._create_schema(connection)

    async def _create_schema(self, connection) -> None:
        await connection.execute(sql.create_meta())
        for statement in self._schema_statements():
            await connection.execute(statement)
        now = utc_datetime(datetime.now())
        await connection.execute(sql.upsert_schema_version(), str(sql.SCHEMA_VERSION), now)

    @staticmethod
    def _schema_statements() -> tuple[str, ...]:
        return (
            sql.create_blocks(),
            sql.create_transactions(),
            sql.create_addresses(),
            sql.create_state_changes(),
            sql.create_state(),
            sql.create_events(),
            sql.create_rewards(),
            sql.create_contracts(),
            sql.create_state_patches(),
            market_sql.create_market_views(),
            market_sql.create_candle_api(),
        )

    async def _managed_tables_present(self) -> bool:
        return bool(
            await self.db.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                      AND table_name IN (
                        'blocks',
                        'transactions',
                        'state',
                        'state_changes',
                        'events',
                        'rewards',
                        'contracts',
                        'state_patches',
                        'addresses'
                      )
                );
                """
            )
        )

    async def process_genesis_block(self, genesis: dict):
        validate_genesis_execution_policy(genesis)
        start_time = timer()
        block = genesis["abci_genesis"]
        # Match stage_genesis_state: reward entries are the final writes.
        genesis_state = decode_wire_numbers([*block["genesis"], *block.get("rewards", [])])
        block_time = GENESIS_CREATED_AT

        async with self.db.acquire() as connection:
            async with connection.transaction():
                inserted_height = await connection.fetchval(
                    sql.insert_block(),
                    0,
                    GENESIS_BLOCK_HASH,
                    0,
                    block_time,
                    1,
                    GENESIS_BLOCK_HASH,
                    block_time,
                    schedule_protocol_at(genesis_schedule_text(genesis), 0),
                )
                if inserted_height is None:
                    await _verify_indexed_genesis(connection, genesis)
                    return
                await connection.execute(sql.insert_genesis_sha256(), genesis_sha256(genesis))
                await connection.execute(
                    sql.insert_transaction(),
                    GENESIS_TX_HASH,
                    0,
                    GENESIS_BLOCK_HASH,
                    0,
                    0,
                    "sys",
                    0,
                    "GENESIS_SUBMISSION",
                    "process_genesis_block",
                    True,
                    0,
                    0,
                    _jsonb_param({"status": "ok", "genesis_entries": len(genesis_state)}),
                    _jsonb_param({"kind": "genesis"}),
                    _jsonb_param(
                        {
                            "kind": "genesis",
                            "genesis": genesis_state,
                        }
                    ),
                    block_time,
                )
                await connection.execute(
                    sql.upsert_address_activity(),
                    "sys",
                    0,
                    block_time,
                    0,
                    GENESIS_TX_HASH,
                    "GENESIS_SUBMISSION",
                    "process_genesis_block",
                    block_time,
                )

                await _write_state_changes(
                    connection,
                    {"height": 0, "hash": GENESIS_BLOCK_HASH, "nanos": 0},
                    block_time,
                    [
                        _StateWrite(
                            GENESIS_TX_HASH,
                            0,
                            write_index,
                            postgres_text(state["key"]),
                            _jsonb_param(state["value"]),
                            "genesis",
                        )
                        for write_index, state in enumerate(genesis_state)
                    ],
                )

                await self._index_contract_sources(
                    connection, genesis_state, GENESIS_TX_HASH, 0, block_time
                )

        logger.debug(f"Saved genesis block to BDS in {timer() - start_time:.3f} seconds")

    async def persist_block(self, payload: BdsBlockPayload) -> bool:
        start_time = timer()
        created_at = utc_datetime(payload.block_time)
        height = payload.block_meta["height"]
        block_hash = payload.block_meta["hash"]

        try:
            async with self.db.acquire() as connection:
                async with connection.transaction(isolation="read_committed"):
                    await connection.execute(sql.lock_block_projection())
                    tip = await self._projection_tip(connection)
                    if tip is None:
                        raise BdsHistoryError("Initialize BDS genesis before indexing blocks")
                    indexed_height = tip["indexed_height"]
                    if height <= indexed_height:
                        return await self._matches_indexed_block(
                            connection, height, block_hash, payload.app_hash
                        )
                    next_height = max(indexed_height + 1, self.first_height)
                    if height != next_height:
                        raise BdsHistoryError(
                            f"Expected BDS block {next_height}, received {height}"
                        )
                    self._verify_parent(tip, payload.block_meta)
                    inserted_height = await connection.fetchval(
                        sql.insert_block(),
                        height,
                        block_hash,
                        payload.block_meta["nanos"],
                        created_at,
                        len(payload.transactions),
                        payload.app_hash,
                        created_at,
                        payload.protocol,
                    )
                    if inserted_height is None:
                        return await self._matches_indexed_block(
                            connection, height, block_hash, payload.app_hash
                        )

                    await self._write_block_projection(connection, payload, created_at)
        except BdsHistoryError as exc:
            self._record_history_gap(exc)
            logger.bind(block_height=height).error("BDS history check failed: {}", exc)
            return False
        except Exception:
            logger.bind(block_height=height).exception("Failed to persist block to BDS")
            return False

        logger.debug(
            "Saved block {} to BDS in {:.3f} seconds",
            height,
            timer() - start_time,
        )
        return True

    async def _write_block_projection(
        self, connection, payload: BdsBlockPayload, created_at: datetime
    ) -> None:
        state_patches = payload.state_patches or []
        batches = _BlockProjectionBatches()

        if payload.transactions:
            await connection.executemany(
                sql.insert_transaction(),
                (
                    self._transaction_values(payload.block_meta, created_at, tx)
                    for tx in payload.transactions
                ),
            )

        for tx in payload.transactions:
            await self._project_transaction(
                connection,
                block_meta=payload.block_meta,
                block_time=created_at,
                batches=batches,
                tx=tx,
            )

        # RPC can preserve sparse positions when a transaction has no receipt.
        patch_tx_index = max((tx.tx_index for tx in payload.transactions), default=-1) + 1
        if state_patches:
            await self._persist_state_patches(
                connection,
                block_meta=payload.block_meta,
                block_time=created_at,
                batches=batches,
                state_patches=state_patches,
                state_patch_hash=payload.state_patch_hash
                or f"STATE_PATCH_{payload.block_meta['height']}",
                tx_index=patch_tx_index,
            )

        if payload.system_receipt is not None:
            # Its values are the block's final ones, so it comes last.
            system = _system_transaction(payload, patch_tx_index + bool(state_patches))
            await connection.execute(
                sql.insert_transaction(),
                *self._transaction_values(payload.block_meta, created_at, system),
            )
            await self._project_transaction(
                connection,
                block_meta=payload.block_meta,
                block_time=created_at,
                batches=batches,
                tx=system,
                origin="system",
            )

        await batches.flush(connection)
        await _write_state_changes(connection, payload.block_meta, created_at, batches.state_writes)

    async def _projection_tip(self, connection):
        if not self._history_checked:
            span = await connection.fetchrow(sql.select_indexed_block_span())
            self._validated_indexed_height(span)
            self._history_checked = True
        return await connection.fetchrow(sql.select_indexed_tip())

    def verify_genesis_parent(self, block_meta: dict) -> None:
        # Height zero is synthetic in BDS. The first native header commits
        # to the actual rooted allocations and has no preceding block ID.
        if (
            self.first_height == 1
            and self._genesis_app_hash
            and block_meta.get("parent")
            != {
                "hash": "",
                "app_hash": self._genesis_app_hash,
            }
        ):
            raise BdsHistoryError("BDS block 1 does not extend the configured genesis")

    def _verify_parent(self, tip, block_meta: dict) -> None:
        if tip["indexed_height"] == 0:
            self.verify_genesis_parent(block_meta)
            return
        # Only legacy spool entries omit the RPC parent.
        if "parent" not in block_meta:
            return
        if block_meta["parent"] != {
            "hash": tip["indexed_block_hash"],
            "app_hash": tip["indexed_app_hash"],
        }:
            raise BdsHistoryError(
                f"BDS block {block_meta['height']} does not extend indexed history"
            )

    @staticmethod
    async def _matches_indexed_block(
        connection, height: int, block_hash: str, app_hash: str
    ) -> bool:
        existing = await connection.fetchrow(sql.select_block_identity(), height)
        if existing is None:
            raise RuntimeError(f"BDS block insert conflicted but height {height} is absent")
        if existing["block_hash"] == block_hash and existing["app_hash"] == app_hash:
            return True
        raise BdsHistoryError(f"BDS block identity mismatch at height {height}")

    @staticmethod
    def _transaction_values(
        block_meta: dict[str, Any], block_time: datetime, tx: BdsTransactionPayload
    ) -> tuple[Any, ...]:
        tx_result = tx.tx_result
        payload = tx.payload
        tx_hash = tx_result["hash"]
        return (
            tx_hash,
            block_meta["height"],
            block_meta["hash"],
            block_meta["nanos"],
            int(tx.tx_index),
            payload["sender"],
            payload["nonce"],
            payload["contract"],
            payload["function"],
            tx_result["status"] == 0,
            tx_result["status"],
            tx_result["chi_used"],
            _nullable_jsonb_param(tx_result.get("result")),
            postgres_json(json.dumps(payload, separators=(",", ":"))),
            postgres_json(json.dumps(tx.envelope, separators=(",", ":"))),
            block_time,
        )

    async def _project_transaction(
        self,
        connection,
        *,
        block_meta: dict[str, Any],
        block_time: datetime,
        batches: _BlockProjectionBatches,
        tx: BdsTransactionPayload,
        origin: str = "transaction",
    ) -> None:
        tx_result = tx.tx_result
        payload = tx.payload
        tx_hash = tx_result["hash"]
        tx_index = int(tx.tx_index)

        batches.addresses.append(
            (
                payload["sender"],
                block_meta["height"],
                block_time,
                tx_index,
                tx_hash,
                payload["contract"],
                payload["function"],
                block_time,
            )
        )

        batches.state_writes.extend(
            _StateWrite(
                tx_hash,
                tx_index,
                write_index,
                postgres_text(change["key"]),
                _jsonb_param(change["value"]),
                origin,
            )
            for write_index, change in enumerate(tx_result["state"])
        )

        batches.rewards.extend(
            (block_meta["height"], tx_hash, tx_index, index, *reward, block_time)
            for index, reward in enumerate(_receipt_rewards(tx_result))
        )

        for event_index, event in enumerate(tx_result.get("events", [])):
            batches.events.append(
                (
                    block_meta["height"],
                    tx_hash,
                    tx_index,
                    event_index,
                    str(event.get("contract", "")),
                    postgres_text(str(event.get("event", "ContractEvent"))),
                    str(event.get("signer", "")),
                    str(event.get("caller", "")),
                    _jsonb_param(event.get("data_indexed", {})),
                    _jsonb_param(event.get("data", {})),
                    block_time,
                )
            )

        if tx_result["status"] == 0:
            await self._index_contract_sources(
                connection, tx_result["state"], tx_hash, block_meta["height"], block_time
            )

    async def _index_contract_sources(
        self, connection, changes, tx_hash, height, block_time, *, preserve_submission=False
    ) -> None:
        for name, record in self._collect_contract_records(changes).items():
            source = record["source"]
            if source is None:
                continue
            submitted = record["submitted_at"]
            if submitted is None and height == 0:
                submitted = self.get_submission_time(changes, name)
            await connection.execute(
                sql.upsert_contract(preserve_submission=preserve_submission),
                name,
                tx_hash,
                height,
                submitted or block_time,
                postgres_text(source),
                self.is_XSC001(source),
            )

    async def _persist_state_patches(
        self,
        connection,
        *,
        block_meta: dict[str, Any],
        block_time: datetime,
        batches: _BlockProjectionBatches,
        state_patches: list[dict[str, Any]],
        state_patch_hash: str,
        tx_index: int,
    ) -> None:
        flattened_changes = []
        for execution in state_patches:
            for change in execution.get("changes", []):
                flattened_changes.append(
                    {
                        "patch_id": execution.get("patch_id"),
                        "proposal_id": execution.get("proposal_id"),
                        "bundle_hash": execution.get("bundle_hash"),
                        "execution_hash": execution.get("execution_hash"),
                        "activation_height": execution.get("activation_height"),
                        "governance_contract": execution.get("governance_contract"),
                        "emergency": execution.get("emergency", False),
                        "key": change["key"],
                        "value": change["value"],
                        "comment": change.get("comment", ""),
                    }
                )

        await connection.execute(
            sql.insert_transaction(),
            state_patch_hash,
            block_meta["height"],
            block_meta["hash"],
            block_meta["nanos"],
            tx_index,
            "sys",
            0,
            "STATE_PATCHER",
            "STATE_PATCH",
            True,
            0,
            0,
            _jsonb_param(
                {
                    "bundle_count": len(state_patches),
                    "patch_count": len(flattened_changes),
                    "comment": "Governed state patch pseudo-transaction",
                }
            ),
            _jsonb_param({"kind": "state_patch"}),
            _jsonb_param(
                {
                    "kind": "state_patch",
                    "executions": state_patches,
                }
            ),
            block_time,
        )
        batches.addresses.append(
            (
                "sys",
                block_meta["height"],
                block_time,
                tx_index,
                state_patch_hash,
                "STATE_PATCHER",
                "STATE_PATCH",
                block_time,
            )
        )

        batches.state_writes.extend(
            _StateWrite(
                state_patch_hash,
                tx_index,
                write_index,
                postgres_text(change["key"]),
                _jsonb_param(change["value"]),
                "state_patch",
            )
            for write_index, change in enumerate(flattened_changes)
        )

        await self._index_contract_sources(
            connection,
            flattened_changes,
            state_patch_hash,
            block_meta["height"],
            block_time,
            preserve_submission=True,
        )
        await connection.execute(
            sql.insert_state_patch_record(),
            state_patch_hash,
            block_meta["height"],
            block_meta["hash"],
            block_meta["nanos"],
            len(flattened_changes),
            _jsonb_param(state_patches),
            block_time,
        )

    async def get_contracts(self, limit: int = 100, offset: int = 0):
        rows = await self.db.fetch(sql.select_contracts(), [limit, offset])
        return [projected_row(row) for row in rows]

    async def get_token_contracts(self, limit: int = 100, offset: int = 0):
        rows = await self.db.fetch(sql.select_token_contracts(), [limit, offset])
        items: list[dict[str, Any]] = []
        total = 0

        for row in rows:
            record = projected_row(row)
            total = int(record.pop("total_count", 0) or 0)
            if record["contract"] is None:
                continue
            items.append(
                {
                    "contract": record["contract"],
                    "last_tx_hash": record.get("last_tx_hash"),
                    "submitted_at_block": record.get("submitted_at_block"),
                    "submitted_at": record.get("submitted_at"),
                    "name": _json_text(record.get("token_name")),
                    "symbol": _json_text(record.get("token_symbol")),
                    "logo_url": _json_text(record.get("token_logo_url")),
                }
            )

        return {
            "available": True,
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    async def get_contract_summary(self, contract_name: str):
        row = await self.db.fetchrow(sql.select_contract_summary(), [contract_name])
        return dict(row) if row is not None else None

    async def get_blocks(self, limit: int = 100, offset: int = 0):
        rows = await self.db.fetch(sql.select_blocks(), [limit, offset])
        return [dict(row) for row in rows]

    async def get_block(self, block_height: int):
        row = await self.db.fetchrow(sql.select_block_by_height(), [block_height])
        return dict(row) if row is not None else None

    async def get_block_by_hash(self, block_hash: str):
        row = await self.db.fetchrow(sql.select_block_by_hash(), [block_hash])
        return dict(row) if row is not None else None

    async def get_tx(self, tx_hash: str):
        row = await self.db.fetchrow(sql.select_transaction_by_hash(), [tx_hash])
        return projected_row(row) if row is not None else None

    async def get_txs_for_block(self, block_ref: str):
        if len(block_ref) == 64:
            rows = await self.db.fetch(sql.select_transactions_for_block_hash(), [block_ref])
        else:
            rows = await self.db.fetch(sql.select_transactions_for_block_height(), [int(block_ref)])
        return [projected_row(row) for row in rows]

    async def get_txs_by_sender(self, sender: str, limit: int = 100, offset: int = 0):
        # A balance recipient can contain NUL. The raw TEXT sender cannot.
        if "\0" in sender:
            return []
        rows = await self.db.fetch(sql.select_transactions_by_sender(), [sender, limit, offset])
        return [projected_row(row) for row in rows]

    async def get_recent_addresses(self, limit: int = 100, offset: int = 0):
        rows = await self.db.fetch(sql.select_recent_addresses(), [limit, offset])
        return [dict(row) for row in rows]

    async def get_txs_by_contract(self, contract: str, limit: int = 100, offset: int = 0):
        rows = await self.db.fetch(sql.select_transactions_by_contract(), [contract, limit, offset])
        return [projected_row(row) for row in rows]

    async def get_events_for_tx(self, tx_hash: str):
        rows = await self.db.fetch(sql.select_events_for_tx(), [tx_hash])
        return [projected_row(row) for row in rows]

    async def get_events(
        self,
        contract: str,
        event: str,
        limit: int = 100,
        offset: int = 0,
        *,
        after_id: int | None = None,
    ):
        if after_id is not None:
            rows = await self.db.fetch(
                sql.select_events_by_contract_event_after_id(),
                [contract, postgres_text(event), after_id, limit],
            )
        else:
            rows = await self.db.fetch(
                sql.select_events_by_contract_event(),
                [contract, postgres_text(event), limit, offset],
            )
        return [projected_row(row) for row in rows]

    async def get_recent_events(self, limit: int = 100, offset: int = 0):
        rows = await self.db.fetch(sql.select_recent_events(), [limit, offset])
        return [projected_row(row) for row in rows]

    async def get_dex_candles(
        self,
        market_id: str | int,
        *,
        source_spec: CandleSourceSpec | None = None,
        interval_seconds: int = 60,
        limit: int = 100,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ):
        spec = source_spec or get_candle_source_spec()
        market_id_text, market_id_int = spec.normalize_market_id(market_id)
        page = await self.db.fetchrow(
            sql.select_dex_candles(),
            [
                spec.contract,
                market_id_text,
                int(interval_seconds),
                int(limit),
                utc_datetime(start_time) if start_time is not None else None,
                utc_datetime(end_time) if end_time is not None else None,
            ],
        )
        market = {
            "source": spec.source,
            "market_id": market_id_text,
            "pair_id": market_id_int,
        }
        return {
            "available": True,
            "contract": spec.contract,
            **market,
            "interval_seconds": int(interval_seconds),
            "items": [{**market, **dict(row)} for row in page["items"]],
            "limit": int(limit),
            "offset": 0,
            "indexed_height": page["indexed_height"],
            "next_before": page["next_before"],
        }

    async def get_state(self, key: str, limit: int = 100, offset: int = 0):
        rows = await self.db.fetch(sql.select_state(), [postgres_text(key), limit, offset])
        return [projected_row(row) for row in rows]

    async def get_token_balances(
        self,
        address: str,
        limit: int = 100,
        offset: int = 0,
        *,
        include_zero: bool = False,
    ):
        rows = await self.db.fetch(
            sql.select_token_balances(),
            [postgres_text(address), include_zero, limit, offset],
        )
        items: list[dict[str, Any]] = []
        total = 0

        for row in rows:
            record = projected_row(row)
            total = int(record.pop("total_count", 0) or 0)
            if record["contract"] is None:
                continue
            items.append(
                {
                    "contract": record["contract"],
                    "balance": _normalize_token_balance(
                        record.pop("balance", None),
                        record.pop("balance_numeric", None),
                    ),
                    "last_tx_hash": record.get("last_tx_hash"),
                    "last_block_height": record.get("last_block_height"),
                    "updated_at": record.get("updated_at"),
                    "name": _json_text(record.get("token_name")),
                    "symbol": _json_text(record.get("token_symbol")),
                    "logo_url": _json_text(record.get("token_logo_url")),
                }
            )

        return {
            "available": True,
            "address": address,
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    async def get_state_history(self, key: str, limit: int = 100, offset: int = 0):
        rows = await self.db.fetch(sql.select_state_history(), [postgres_text(key), limit, offset])
        return [projected_row(row) for row in rows]

    async def get_state_previous(self, key: str):
        row = await self.db.fetchrow(sql.select_state_previous(), [postgres_text(key)])
        return projected_row(row) if row is not None else None

    async def get_state_for_tx(self, tx_hash: str):
        rows = await self.db.fetch(sql.select_state_tx(), [tx_hash])
        return [projected_row(row) for row in rows]

    async def get_state_for_block(self, key: str):
        if len(key) == 64:
            rows = await self.db.fetch(sql.select_state_block_hash(), [key])
        else:
            rows = await self.db.fetch(sql.select_state_block_height(), [int(key)])
        return [projected_row(row) for row in rows]

    async def get_state_patches(self, limit: int = 100, offset: int = 0):
        rows = await self.db.fetch(sql.select_state_patches(), [limit, offset])
        return [projected_row(row) for row in rows]

    async def get_state_patches_for_block(self, block_height: int):
        rows = await self.db.fetch(sql.select_state_patches_for_block(), [block_height])
        return [projected_row(row) for row in rows]

    async def get_state_patch_by_hash(self, patch_hash: str):
        row = await self.db.fetchrow(sql.select_state_patch_by_hash(), [patch_hash])
        return projected_row(row) if row is not None else None

    async def get_state_changes_for_patch(self, patch_hash: str):
        rows = await self.db.fetch(sql.select_state_changes_for_patch(), [patch_hash])
        return [projected_row(row) for row in rows]

    async def get_developer_rewards(self, recipient_key: str):
        row = await self.db.fetchrow(
            sql.select_developer_rewards_summary(), [postgres_text(recipient_key)]
        )
        return projected_row(row) if row is not None else None

    def is_XSC001(self, source: str) -> bool:
        return _source_has_xsc001_surface(source)

    def get_submission_time(
        self, genesis_state: list[dict[str, Any]], contract_name: str
    ) -> datetime:
        for item in genesis_state:
            if "con_" not in contract_name:
                if contract_name == "submission":
                    return GENESIS_CREATED_AT
                return datetime(1970, 1, 1, 1, 0, 0, tzinfo=timezone.utc)
            if isinstance(item, dict) and item.get("key") == f"{contract_name}.__submitted__":
                time_value = item["value"].get("__time__")
                return utc_datetime(datetime(*time_value))
        return GENESIS_CREATED_AT

    def _submission_time_from_state_value(self, value: Any) -> datetime | None:
        if isinstance(value, dict):
            time_value = value.get("__time__")
            if isinstance(time_value, list | tuple) and len(time_value) >= 6:
                return utc_datetime(datetime(*time_value[:6]))

        if all(
            hasattr(value, attribute)
            for attribute in (
                "year",
                "month",
                "day",
                "hour",
                "minute",
                "second",
            )
        ):
            return utc_datetime(
                datetime(
                    value.year,
                    value.month,
                    value.day,
                    value.hour,
                    value.minute,
                    value.second,
                )
            )

        return None

    def _collect_contract_records(
        self, state_changes: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        contracts: dict[str, dict[str, Any]] = {}

        for state_change in state_changes:
            if not isinstance(state_change, dict):
                continue
            key = state_change.get("key")
            if not isinstance(key, str) or "." not in key:
                continue

            contract_name, variable = key.split(".", 1)
            if variable not in {"__source__", "__submitted__"}:
                continue

            record = contracts.setdefault(contract_name, {"source": None, "submitted_at": None})

            if variable == "__source__":
                record["source"] = state_change.get("value")
            else:
                record["submitted_at"] = self._submission_time_from_state_value(
                    state_change.get("value")
                )

        return contracts

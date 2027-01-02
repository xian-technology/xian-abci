from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC
from typing import Any, Protocol

import aiohttp
import xian_vm_core
from contracting.storage.driver import Driver
from google.protobuf.timestamp_pb2 import Timestamp
from loguru import logger
from xian_runtime_types.encoding import decode_wire_numbers, loads_wire_json

from xian.account_registry import COMPACT_PREFIXES
from xian.constants import Constants
from xian.execution_policy import (
    VM_EXECUTION_MODE,
    canonical_schedule_text,
    validate_genesis_execution_policy,
)
from xian.methods import private_fee
from xian.node_defaults import DEFAULT_RPC_URL
from xian.perf import NoopPerfTracker
from xian.services.bds.bds import BDS, initial_block_height
from xian.services.bds.payloads import BdsBlockPayload, BdsTransactionPayload
from xian.services.bds.runtime import resolve_bds_config
from xian.utils.block import SYSTEM_RECEIPT_EVENT
from xian.utils.config import (
    load_genesis_data,
    normalize_rpc_url,
)
from xian.utils.encoding import decode_transaction_bytes, hash_bytes
from xian.utils.state_patches import StatePatchManager, resolve_state_patch_dir


class RpcBlockSource(Protocol):
    async def execution_schedule(self) -> str: ...

    async def latest_height(self) -> int: ...

    async def earliest_height(self) -> int: ...

    async def block(self, height: int) -> dict[str, Any]: ...

    async def block_results(self, height: int) -> dict[str, Any]: ...

    async def close(self) -> None: ...


async def _validate_source_policies(
    block_source: RpcBlockSource, trusted_block_source: RpcBlockSource | None
) -> None:
    await block_source.execution_schedule()
    if trusted_block_source is not None:
        await trusted_block_source.execution_schedule()


def _rpc_uint(value: object, field: str) -> int:
    # int() alone silently truncates fractional JSON numbers and accepts booleans.
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    raise ValueError(f"RPC {field} must be a nonnegative integer")


def _rpc_timestamp(value: str) -> Timestamp:
    timestamp = Timestamp()
    timestamp.FromJsonString(value)
    return timestamp


def resolve_rpc_url(
    explicit_rpc_url: str | None = None,
    *,
    configured_rpc_url: str | None = None,
) -> str:
    if rpc_url := explicit_rpc_url or configured_rpc_url:
        return normalize_rpc_url(rpc_url)

    return DEFAULT_RPC_URL


class MalachiteRpcClient:
    def __init__(self, rpc_url: str):
        self.rpc_url = normalize_rpc_url(rpc_url)
        self._session: aiohttp.ClientSession | None = None

    async def _session_or_create(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        session = await self._session_or_create()
        async with session.get(
            f"{self.rpc_url}/{path}",
            params=params,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            response.raise_for_status()
            payload = await response.json()
        if "error" in payload:
            raise ValueError(f"Malachite {path} {params or {}}: {payload['error']}")
        return payload["result"]

    async def execution_schedule(self) -> str:
        """The node's committed execution schedule, as its stored text."""
        result = await self._get("abci_query", {"path": '"/execution_schedule"'})
        response = result.get("response")
        code = response.get("code") if isinstance(response, dict) else None
        if type(code) is not int or code != 0:
            raise ValueError("RPC execution schedule query failed")
        value = response.get("value")
        if not isinstance(value, str) or not value:
            raise ValueError("RPC execution schedule is missing")
        text = canonical_schedule_text(json.loads(base64.b64decode(value, validate=True)))
        xian_vm_core.schedule_check_genesis(text, checkpoint=True)
        return text

    async def latest_height(self) -> int:
        status = await self._get("status")
        return _rpc_uint(status["sync_info"]["latest_block_height"], "height")

    async def earliest_height(self) -> int:
        status = await self._get("status")
        return _rpc_uint(status["sync_info"]["earliest_block_height"], "height")

    async def block(self, height: int) -> dict[str, Any]:
        return await self._get("block", {"height": str(height)})

    async def block_results(self, height: int) -> dict[str, Any]:
        return await self._get("block_results", {"height": str(height)})

    async def committed_block(self, height: int) -> tuple[dict[str, Any], dict[str, Any]]:
        page = await self._get("committed_blocks", {"after_height": str(height - 1)})
        if not page["blocks"]:
            raise ValueError(f"Committed block {height} is unavailable")
        (entry,) = page["blocks"]
        return {"block_id": entry["block_id"], "block": entry["block"]}, entry["block_results"]

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


@dataclass(frozen=True)
class ReindexPlan:
    latest_height: int
    indexed_height: int | None
    start_height: int
    end_height: int

    @property
    def total_blocks(self) -> int:
        if self.end_height < self.start_height:
            return 0
        return self.end_height - self.start_height + 1

    @property
    def resulting_indexed_height(self) -> int | None:
        if self.total_blocks:
            return max(self.indexed_height or 0, self.end_height)
        return self.indexed_height


def _check_start_height(start_height: int | None, expected: int) -> None:
    if start_height is not None and start_height != expected:
        raise ValueError(f"BDS reindex must append contiguously; next indexed height is {expected}")


def finalized_app_hash(block_results: dict[str, Any]) -> str:
    """The RPC encodes the post-execution application hash as base64."""
    digest = base64.b64decode(block_results["app_hash"], validate=True)
    if len(digest) != 32:
        raise ValueError("invalid finalized app hash")
    return digest.hex().upper()


def _receipt_fields(receipt: dict[str, Any]) -> tuple[int, str | None, int]:
    return (
        _rpc_uint(receipt["code"], "code"),
        receipt.get("data") or None,
        _rpc_uint(receipt.get("gas_used", 0), "gas_used"),
    )


def _indexed_receipt_fields(block_results: dict[str, Any]) -> list[tuple[int, str | None, int]]:
    return [_receipt_fields(receipt) for receipt in block_results.get("txs_results") or []]


def _system_receipt_wire(block_results: dict[str, Any]) -> dict[str, Any] | None:
    """Read the single optional system receipt without losing its numeric tags."""
    events = block_results.get("finalize_block_events") or []
    receipts = [event for event in events if event["type"] == SYSTEM_RECEIPT_EVENT]
    match receipts:
        case []:
            return None
        case [{"attributes": [{"key": "data", "value": str(text)}]}]:
            match loads_wire_json(text):
                case {"state": list(), "events": list()} as receipt:
                    return receipt
    raise ValueError("Invalid or duplicate RPC system receipt")


def _system_receipt_identity(block_results: dict[str, Any]) -> str:
    # Python equality collapses True, 1 and a decoded fixed-point one. Compare
    # typed JSON instead, ignoring only whitespace and object member order.
    return json.dumps(_system_receipt_wire(block_results), sort_keys=True)


def _rpc_block_hash(block: dict[str, Any], height: int) -> str:
    block_hash = block["block_id"]["hash"]
    if not isinstance(block_hash, str) or not block_hash:
        raise ValueError(f"RPC returned no block hash for BDS block {height}")
    return block_hash.upper()


async def read_finalized_checkpoint(
    source: RpcBlockSource, height: int, chain_id: str | None
) -> tuple[str, str]:
    block, results = await asyncio.gather(source.block(height), source.block_results(height))
    header = block["block"]["header"]
    _validate_block_coordinates(header, results, height, chain_id)
    return _rpc_block_hash(block, height), finalized_app_hash(results)


def _parent_identity(header: dict) -> dict[str, str]:
    return {
        "hash": header.get("last_block_id", {}).get("hash", "").upper(),
        "app_hash": header.get("app_hash", "").upper(),
    }


def _validate_block_coordinates(
    header: dict, results: dict, height: int, chain_id: str | None
) -> None:
    if (
        _rpc_uint(header["height"], "height") != height
        or _rpc_uint(results["height"], "height") != height
    ):
        raise ValueError(f"RPC returned the wrong height for BDS block {height}")
    if chain_id is not None and header.get("chain_id") != chain_id:
        raise ValueError(f"RPC returned a different chain for BDS block {height}")


async def _verified_archive_height(
    archive: RpcBlockSource, local: RpcBlockSource, *, chain_id: str, initial_height: int
) -> int:
    if not chain_id:
        raise ValueError("Trusted BDS archive recovery requires a local genesis chain ID")
    checkpoint_height = min(await asyncio.gather(archive.latest_height(), local.latest_height()))
    if checkpoint_height < initial_height:
        raise ValueError(
            "Trusted BDS archive and local node have no committed checkpoint in common"
        )
    archive_checkpoint, local_checkpoint = await asyncio.gather(
        read_finalized_checkpoint(archive, checkpoint_height, chain_id),
        read_finalized_checkpoint(local, checkpoint_height, chain_id),
    )
    if archive_checkpoint != local_checkpoint:
        raise ValueError(f"Trusted BDS archive disagrees with local block {checkpoint_height}")
    return checkpoint_height


class BdsReindexer:
    def __init__(
        self,
        *,
        bds: BDS,
        block_source: RpcBlockSource,
        state_patch_manager: StatePatchManager,
        trusted_block_source: RpcBlockSource | None = None,
        chain_id: str | None = None,
        read_committed_block: Callable[[int], Awaitable[tuple[dict, dict]]] | None = None,
        archive_checkpoint_height: int | None = None,
        profiler=None,
    ):
        self.chain_id = chain_id
        self.bds = bds
        self.block_source = block_source
        self.state_patch_manager = state_patch_manager
        self.trusted_block_source = trusted_block_source
        self._read_committed_block = read_committed_block or self._read_block_and_results
        self.archive_checkpoint_height = archive_checkpoint_height
        self._policy_validated = False
        # The source's schedule and the last height it answers for.
        self._schedule: tuple[str, int] | None = None
        self.profiler = profiler or NoopPerfTracker()

    async def _block_protocol(self, height: int) -> int:
        """The protocol block ``height`` ran under, from the source's schedule.

        A schedule committed at height ``c`` is final up to ``c`` plus the
        cancel cutoff (lead and cutoff keep every later change beyond it), so
        it is read again only past that height.
        """
        if self._schedule is None or height > self._schedule[1]:
            committed = await self.block_source.latest_height()
            text = await self.block_source.execution_schedule()
            self._schedule = (text, committed + json.loads(text)["cancel_cutoff_blocks"])
        return xian_vm_core.schedule_protocol_at(self._schedule[0], height)

    async def _validate_source_policy(self) -> None:
        if not self._policy_validated:
            await _validate_source_policies(self.block_source, self.trusted_block_source)
            self._policy_validated = True

    async def index_checkpoint(self, height: int) -> tuple[str, str]:
        # At the retention boundary the next block still commits to both hashes.
        if await self.block_source.earliest_height() == height + 1:
            block, results = await self._read_committed_block(height + 1)
            header = block["block"]["header"]
            _validate_block_coordinates(header, results, height + 1, self.chain_id)
            parent = _parent_identity(header)
            return parent["hash"], parent["app_hash"]
        return await read_finalized_checkpoint(self.block_source, height, self.chain_id)

    async def build_plan(
        self,
        *,
        start_height: int | None = None,
        end_height: int | None = None,
    ) -> ReindexPlan:
        await self._validate_source_policy()
        latest_height = await self._latest_height()
        status = await self.bds.get_status(current_block_height=latest_height)
        if status.get("db_status") == "error":
            raise RuntimeError(status["db_error"])
        indexed_height = status["indexed"]["indexed_height"]

        next_height = max((indexed_height or 0) + 1, self.bds.first_height)
        _check_start_height(start_height, next_height)
        await self._verify_caught_up_tip(status["indexed"], latest_height)

        resolved_end = latest_height if end_height is None else end_height
        resolved_end = min(resolved_end, latest_height)

        return ReindexPlan(
            latest_height=latest_height,
            indexed_height=indexed_height,
            start_height=next_height,
            end_height=resolved_end,
        )

    async def _verify_caught_up_tip(self, indexed: dict, latest_height: int) -> None:
        # Appending a block checks its parent in the write transaction. At
        # the source tip there is no next block to catch a divergent index.
        height = indexed["indexed_height"]
        if not height or height < latest_height:
            return
        if height > latest_height:
            raise ValueError(f"BDS height {height} is ahead of the RPC source at {latest_height}")
        expected = indexed["indexed_block_hash"], indexed["indexed_app_hash"]
        for source in (self.block_source, self.trusted_block_source):
            if source is None:
                continue
            if await read_finalized_checkpoint(source, height, self.chain_id) != expected:
                raise ValueError(f"BDS tip disagrees with RPC block {height}")

    async def _latest_height(self) -> int:
        if self.archive_checkpoint_height is not None:
            return self.archive_checkpoint_height
        return await self.block_source.latest_height()

    async def verify_rebuild_range(
        self, first_height: int, start_height: int | None, end_height: int | None
    ) -> None:
        _check_start_height(start_height, first_height)
        if end_height is not None and end_height < first_height:
            raise ValueError(f"BDS rebuild end height must be at least {first_height}")
        latest_height = await self._latest_height()
        if latest_height >= first_height:
            first = await self.build_payload(first_height)
            self.bds.verify_genesis_parent(first.block_meta)
            last_height = latest_height if end_height is None else min(end_height, latest_height)
            if last_height != first_height:
                await self.build_payload(last_height)

    async def reindex_range(self, plan: ReindexPlan) -> int:
        persisted = 0
        for height in range(plan.start_height, plan.end_height + 1):
            await self.index_block(height)
            persisted += 1
            if persisted == 1 or persisted % 100 == 0:
                logger.info(
                    "BDS reindex progress: persisted block {} ({}/{})",
                    height,
                    persisted,
                    plan.total_blocks,
                )
        return persisted

    async def index_block(self, height: int) -> tuple[str, str]:
        payload = await self.build_payload(height)
        with self.profiler.scope("bds_postgres_write"):
            if not await self.bds.persist_block(payload):
                raise RuntimeError(f"BDS could not persist block {height}")
        return payload.block_meta["hash"], payload.app_hash

    async def build_payload(self, height: int) -> BdsBlockPayload:
        with self.profiler.scope("bds_rpc_fetch"):
            await self._validate_source_policy()
            block_response, block_results = await self._read_committed_block(height)
            await self._verify_block_against_trusted_source(
                height=height,
                block_response=block_response,
                block_results=block_results,
            )
            protocol = await self._block_protocol(height)
        with self.profiler.scope("bds_decode"):
            return self._decode_block_payload(height, block_response, block_results, protocol)

    def _decode_block_payload(
        self, height: int, block_response: dict, block_results: dict, protocol: int
    ) -> BdsBlockPayload:
        block = block_response["block"]
        header = block["header"]
        _validate_block_coordinates(header, block_results, height, self.chain_id)
        timestamp = _rpc_timestamp(header["time"])
        block_time = timestamp.ToDatetime(UTC)
        tx_bytes_list = self._extract_block_txs(block)
        tx_results = block_results.get("txs_results") or []
        if len(tx_bytes_list) != len(tx_results):
            raise ValueError(
                f"block {height} tx/result count mismatch: "
                f"{len(tx_bytes_list)} txs vs {len(tx_results)} results"
            )

        transactions: list[BdsTransactionPayload] = []
        for tx_index, (tx_b64, tx_result_rpc) in enumerate(
            zip(tx_bytes_list, tx_results, strict=True)
        ):
            payload = self._build_transaction_payload(
                chain_id=header.get("chain_id", ""),
                tx_b64=tx_b64,
                tx_index=tx_index,
                tx_result_rpc=tx_result_rpc,
            )
            if payload is not None:
                transactions.append(payload)

        system_receipt = decode_wire_numbers(_system_receipt_wire(block_results))
        patch_hash, applied_patches = self.state_patch_manager.build_applied_patches_for_block(
            height, system_receipt
        )
        return BdsBlockPayload(
            block_meta={
                "height": height,
                "hash": _rpc_block_hash(block_response, height),
                "nanos": timestamp.ToNanoseconds(),
                "parent": _parent_identity(header),
            },
            block_time=block_time,
            app_hash=finalized_app_hash(block_results),
            protocol=protocol,
            transactions=transactions,
            state_patches=applied_patches,
            state_patch_hash=patch_hash,
            system_receipt=system_receipt,
        )

    async def _read_block_and_results(self, height: int) -> tuple[dict, dict]:
        async with asyncio.TaskGroup() as reads:
            block = reads.create_task(self.block_source.block(height))
            results = reads.create_task(self.block_source.block_results(height))
        return block.result(), results.result()

    async def _verify_block_against_trusted_source(
        self,
        *,
        height: int,
        block_response: dict[str, Any],
        block_results: dict[str, Any],
    ) -> None:
        if self.trusted_block_source is None:
            return

        trusted_block = await self.trusted_block_source.block(height)
        source_block_hash = _rpc_block_hash(block_response, height)
        trusted_block_hash = _rpc_block_hash(trusted_block, height)
        if source_block_hash != trusted_block_hash:
            raise ValueError(
                f"block {height} hash mismatch: "
                f"source={source_block_hash} trusted={trusted_block_hash}"
            )

        source_header = block_response["block"]["header"]
        trusted_header = trusted_block["block"]["header"]
        source_app_hash = str(source_header["app_hash"]).upper()
        trusted_app_hash = str(trusted_header["app_hash"]).upper()
        if source_app_hash != trusted_app_hash:
            raise ValueError(
                f"block {height} app hash mismatch: "
                f"source={source_app_hash} trusted={trusted_app_hash}"
            )
        if any(
            source_header.get(field) != trusted_header.get(field)
            for field in ("chain_id", "height", "time")
        ):
            raise ValueError(f"block {height} header metadata mismatch")
        if self._extract_block_txs(block_response["block"]) != self._extract_block_txs(
            trusted_block["block"]
        ):
            raise ValueError(f"block {height} transaction data mismatch")
        trusted_results = await self.trusted_block_source.block_results(height)
        _validate_block_coordinates(trusted_header, trusted_results, height, self.chain_id)
        self._verify_finalized_results(height, block_results, trusted_results)

    @staticmethod
    def _verify_finalized_results(height: int, block_results: dict, trusted_results: dict) -> None:
        if finalized_app_hash(block_results) != finalized_app_hash(trusted_results):
            raise ValueError(f"block {height} finalized app hash mismatch")
        if _indexed_receipt_fields(block_results) != _indexed_receipt_fields(trusted_results):
            raise ValueError(f"block {height} transaction receipt mismatch")
        if _system_receipt_identity(block_results) != _system_receipt_identity(trusted_results):
            raise ValueError(f"block {height} system receipt mismatch")

    @staticmethod
    def _extract_block_txs(block: dict[str, Any]) -> list[str]:
        data = block.get("data", {})
        if isinstance(data, dict):
            txs = data.get("txs")
            return list(txs or [])
        if isinstance(data, list):
            return list(data)
        return []

    @staticmethod
    def _decode_tx_result_data(data_b64: str | None) -> dict[str, Any] | None:
        if not data_b64:
            return None
        decoded = base64.b64decode(data_b64, validate=True).decode("utf-8")
        parsed = decode_wire_numbers(loads_wire_json(decoded))
        return parsed if isinstance(parsed, dict) else None

    def _build_transaction_payload(
        self,
        *,
        chain_id: str,
        tx_b64: str,
        tx_index: int,
        tx_result_rpc: dict[str, Any],
    ) -> BdsTransactionPayload | None:
        code, data, _ = _receipt_fields(tx_result_rpc)
        decoded_result = self._decode_tx_result_data(data)
        if not self._is_indexable_tx_result(decoded_result):
            # FinalizeBlock returns a simple error object for a rejection
            # before execution. Its raw bytes may not even be a transaction.
            if code != 0 and isinstance(decoded_result, dict) and "error" in decoded_result:
                return None
            raise ValueError(f"missing execution receipt at transaction {tx_index}")

        tx_result = dict(decoded_result)
        if _rpc_uint(tx_result["status"], "status") != code:
            raise ValueError(f"receipt status disagrees with RPC code at transaction {tx_index}")
        tx_result["status"] = code
        tx_result["chi_used"] = _rpc_uint(tx_result["chi_used"], "chi_used")
        raw_tx = base64.b64decode(tx_b64, validate=True)
        if raw_tx.startswith(private_fee.PREFIXES):
            envelope = private_fee.describe(raw_tx, chain_id)
        elif raw_tx.startswith(COMPACT_PREFIXES):
            envelope = xian_vm_core.decode_account_candidate(raw_tx, chain_id)
        else:
            envelope, _ = decode_transaction_bytes(raw_tx)
        tx_hash = hash_bytes(raw_tx).upper()
        tx_result["hash"] = tx_hash
        tx_result.setdefault("events", [])
        tx_result.setdefault("rewards", {})
        return BdsTransactionPayload(
            tx_index=tx_index,
            envelope=envelope,
            payload=envelope["payload"],
            tx_result=tx_result,
        )

    @staticmethod
    def _is_indexable_tx_result(
        tx_result: dict[str, Any] | None,
    ) -> bool:
        if not isinstance(tx_result, dict):
            return False
        return {
            "status",
            "state",
            "chi_used",
        }.issubset(tx_result.keys())


async def run_bds_reindex(
    *,
    constants: Constants,
    rpc_url: str | None = None,
    trusted_archive_rpc_url: str | None = None,
    start_height: int | None = None,
    end_height: int | None = None,
    reset: bool = False,
) -> ReindexPlan:
    if rpc_url and trusted_archive_rpc_url:
        raise ValueError("Choose either an RPC source or a trusted archival RPC")
    genesis = load_genesis_data(constants)
    chain_id = genesis.get("chain_id")
    bds_config = resolve_bds_config(constants)
    bds = BDS(config=bds_config)
    source_rpc_url = resolve_rpc_url(
        rpc_url or trusted_archive_rpc_url, configured_rpc_url=bds_config.rpc_url
    )
    trusted_rpc_url = resolve_rpc_url(configured_rpc_url=bds_config.rpc_url)
    block_source = MalachiteRpcClient(source_rpc_url)
    trusted_block_source = (
        None if source_rpc_url == trusted_rpc_url else MalachiteRpcClient(trusted_rpc_url)
    )
    try:
        validate_genesis_execution_policy(genesis)
        await _validate_source_policies(block_source, trusted_block_source)
        first_height = initial_block_height(genesis)
        archive_checkpoint_height = None
        if trusted_archive_rpc_url and trusted_block_source is not None:
            archive_checkpoint_height = await _verified_archive_height(
                block_source, trusted_block_source, chain_id=chain_id, initial_height=first_height
            )
        with Driver(vm_profile=VM_EXECUTION_MODE, storage_home=constants.STORAGE_HOME) as driver:
            state_patch_manager = StatePatchManager(driver, chain_id=chain_id)
            state_patch_manager.load_patches(resolve_state_patch_dir(constants))
            reindexer = BdsReindexer(
                bds=bds,
                block_source=block_source,
                state_patch_manager=state_patch_manager,
                trusted_block_source=None if trusted_archive_rpc_url else trusted_block_source,
                chain_id=chain_id,
                archive_checkpoint_height=archive_checkpoint_height,
            )
            if reset:
                bds.follow_chain_start(genesis)
                await reindexer.verify_rebuild_range(first_height, start_height, end_height)
            await bds.initialize_storage(genesis, reset=reset)
            plan = await reindexer.build_plan(
                start_height=start_height,
                end_height=end_height,
            )
            await _apply_reindex_plan(reindexer, plan, source_rpc_url)
            return plan
    finally:
        await block_source.close()
        if trusted_block_source is not None:
            await trusted_block_source.close()
        await bds.close()


async def _apply_reindex_plan(
    reindexer: BdsReindexer, plan: ReindexPlan, source_rpc_url: str
) -> None:
    if plan.total_blocks == 0:
        logger.info("BDS reindex is already caught up at height {}", plan.indexed_height)
        return
    logger.info(
        "Starting BDS reindex from block {} to {} via {}",
        plan.start_height,
        plan.end_height,
        source_rpc_url,
    )
    await reindexer.reindex_range(plan)

from __future__ import annotations

import hashlib
import json
import re
from binascii import unhexlify
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from contracting.compilation import parser
from loguru import logger
from xian_runtime_types.decimal import ContractingDecimal, canonical_fixed
from xian_runtime_types.encoding import decode, is_wrapper_set
from xian_runtime_types.time import Datetime, to_contract_time
from xian_vm_core import MAX_STORAGE_KEY_BYTES, execute_tx, schedule_status

from abci.malachite.v1.types_pb2 import ResponseQuery
from xian.constants import Constants as c
from xian.evidence_policy import committed_evidence_policy_response
from xian.execution_engine import (
    ContractPreparationError,
    vm_call_context,
)
from xian.execution_policy import (
    EXECUTION_POLICY_KEY,
    committed_height,
    committed_schedule_text,
    next_protocol,
)
from xian.log_safety import error_fields
from xian.methods._query_pages import (
    MAX_ARCHIVE_SCAN,
    MAX_LEGACY_CONTRACTS,
    contract_names_page,
    open_votes_page,
    parse_contract_cursor,
)
from xian.services.bds.candles import get_candle_source_spec
from xian.utils.block import (
    get_committed_latest_block,
    nanoseconds_to_utc_datetime,
)
from xian.utils.encoding import (
    encode_abci_json,
    encode_str,
    event_attribute_text,
    normalize_for_abci_json,
)

DEFAULT_KEYS_QUERY_LIMIT = 100
MAX_KEYS_QUERY_LIMIT = 200
DEFAULT_LIST_QUERY_LIMIT = 100
MAX_LIST_QUERY_LIMIT = 1000
MAX_UNBOND_PAGE_LIMIT = 100
DEFAULT_DEX_CANDLE_INTERVAL_SECONDS = 60
MAX_DEX_CANDLE_INTERVAL_SECONDS = 604800
# Splitting a path holds up consensus. The longest useful one is a simulation
# payload in hex, a quarter of this.
MAX_QUERY_PATH_BYTES = 1 << 20


@dataclass(frozen=True, slots=True)
class OffsetPagination:
    limit: int = DEFAULT_LIST_QUERY_LIMIT
    offset: int = 0


@dataclass(frozen=True, slots=True)
class QueryContext:
    app: Any
    path_parts: list[str]
    params: dict[str, str]
    route: str
    key: str
    bds_block_height: int | None = None
    data: bytes = b""

    @property
    def raw_driver(self):
        return self.app.client.raw_driver


@dataclass(frozen=True, slots=True)
class QueryResult:
    result: Any
    key: str | None = None
    # Work that must run after the node state lock is released.
    deferred: Callable[[], Awaitable[Any]] | None = None


class UnknownQueryPath(ValueError):
    pass


class QueryContractFailure(ValueError):
    """A bounded query cannot return a complete or valid contract result."""


_PAGE_OPTIONS = {
    "state": ("limit=", "offset="),
    "state_history": ("limit=", "offset="),
    "events": ("limit=", "offset=", "after_id="),
    "keys": ("limit=", "after=", "after_hex="),
    "token_balances": ("limit=", "offset=", "include_zero="),
    "txs_by_sender": ("limit=", "offset="),
}


def _paged_path(path: str, route: str) -> tuple[list[str], dict[str, str]]:
    # A full set of options disambiguates keys, names and accounts ending
    # with an option-like segment. Balances have an extra include_zero flag.
    *parts, key = path.split("/", 2 if route == "events" else 1)
    options = _PAGE_OPTIONS[route]
    page = []
    for _ in range(3 if route == "token_balances" else 2):
        prefix, slash, option = key.rpartition("/")
        if not slash or not option.startswith(options):
            break
        page.append(option)
        key = prefix
    page.reverse()
    return [*parts, key], _query_params(page)


def _query_path_parts(path: str) -> tuple[list[str], dict[str, str]]:
    # Storage keys, event names and accounts can contain empty path segments.
    path = path.lstrip("/")
    if path.startswith(("get/", "state_previous/", "developer_rewards/")):
        return path.split("/", 1), {}
    route, slash, _ = path.partition("/")
    if slash and route in _PAGE_OPTIONS:
        return _paged_path(path, route)
    parts = [part for part in path.split("/") if part]
    return parts, _query_params(parts)


def _query_params(path_parts: list[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    for path in path_parts:
        if "=" not in path:
            continue
        key, value = path.split("=", 1)
        params[key] = value
    return params


def _submission_iso(value) -> str | None:
    if isinstance(value, Datetime):
        value = to_contract_time(value)
    if isinstance(value, dict):
        time_value = value.get("__time__")
        if isinstance(time_value, (list, tuple)) and len(time_value) >= 6:
            year, month, day, hour, minute, second = time_value[:6]
            return (
                f"{int(year):04d}-{int(month):02d}-{int(day):02d}T"
                f"{int(hour):02d}:{int(minute):02d}:{int(second):02d}Z"
            )
    return None


def _bounded_int_param(
    params: dict[str, str],
    key: str,
    *,
    default: int,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    try:
        value = int(params.get(key, default))
    except (TypeError, ValueError):
        value = default
    value = max(minimum, value)
    if maximum is not None:
        value = min(value, maximum)
    return value


def _offset_pagination(
    params: dict[str, str],
    *,
    default_limit: int = DEFAULT_LIST_QUERY_LIMIT,
    max_limit: int = MAX_LIST_QUERY_LIMIT,
) -> OffsetPagination:
    return OffsetPagination(
        limit=_bounded_int_param(
            params,
            "limit",
            default=default_limit,
            minimum=0,
            maximum=max_limit,
        ),
        offset=_bounded_int_param(
            params,
            "offset",
            default=0,
            minimum=0,
        ),
    )


def _event_cursor(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        return max(int(raw), 0)
    except ValueError:
        return None


def _duration_seconds_param(
    params: dict[str, str],
    key: str,
    *,
    default: int,
    minimum: int = 1,
    maximum: int = MAX_DEX_CANDLE_INTERVAL_SECONDS,
) -> int:
    raw = params.get(key)
    if raw is None:
        return default

    value_text = raw.strip().lower()
    multiplier = 1
    for suffix, suffix_multiplier in (
        ("s", 1),
        ("m", 60),
        ("h", 3600),
        ("d", 86400),
        ("w", 604800),
    ):
        if value_text.endswith(suffix):
            value_text = value_text[: -len(suffix)]
            multiplier = suffix_multiplier
            break

    try:
        value = int(value_text) * multiplier
    except (TypeError, ValueError):
        value = default
    return min(max(value, minimum), maximum)


def _optional_timestamp_param(params: dict[str, str], key: str) -> datetime | None:
    raw = params.get(key)
    if raw is None:
        return None

    value = raw.strip()
    if not value:
        return None

    try:
        if value.replace(".", "", 1).isdigit():
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _keys_query_after_key(prefix: str, after: str | None) -> str | None:
    if not after:
        return None
    if after.startswith(prefix):
        return after
    delimiter = "" if prefix.endswith(":") else ":"
    return f"{prefix}{delimiter}{after}"


def _keys_query_seek(prefix: str, params: dict[str, str]) -> str | None:
    if "after_hex" not in params:
        return _keys_query_after_key(prefix, params.get("after"))
    if "after" in params:
        raise QueryContractFailure("Use either after or after_hex for a key scan.")
    encoded = params["after_hex"]
    if not 0 < len(encoded) <= 2 * MAX_STORAGE_KEY_BYTES:
        raise QueryContractFailure("after_hex must encode a bounded UTF-8 storage key.")
    try:
        key = unhexlify(encoded).decode("utf-8")
    except ValueError:
        raise QueryContractFailure("after_hex must encode a bounded UTF-8 storage key.") from None
    if not key.startswith(prefix):
        raise QueryContractFailure("The after_hex key must match the scan prefix.")
    return key


def _keys_query_suffix(prefix: str, full_key: str) -> str:
    delimiter = "" if prefix.endswith(":") else ":"
    prefix_with_delimiter = f"{prefix}{delimiter}"
    if full_key.startswith(prefix_with_delimiter):
        return full_key[len(prefix_with_delimiter) :]
    if full_key.startswith(prefix):
        return full_key[len(prefix) :].lstrip(":")
    return full_key


def _sort_contract_records(
    records: list[dict],
    *,
    sort_key: str,
    descending: bool,
) -> list[dict]:
    if sort_key == "name":
        return sorted(
            records,
            key=lambda record: (
                str(record.get("name", "")).lower(),
                str(record.get("submitted_at") or ""),
            ),
            reverse=descending,
        )

    return sorted(
        records,
        key=lambda record: (
            str(record.get("submitted_at") or ""),
            str(record.get("name", "")).lower(),
        ),
        reverse=descending,
    )


def _make_vm_query_environment(ctx: QueryContext) -> dict[str, Any]:
    block_meta = ctx.app.committed_block_meta()
    block_nanos = block_meta["nanos"]
    block_height = block_meta.get("height") or 0
    block_hash = block_meta.get("hash")
    if block_hash is None:
        block_hash = hashlib.sha3_256(
            (
                f"query:block:{getattr(ctx.app, 'chain_id', '')}:"
                f"{block_height}:{int(block_nanos or 0)}"
            ).encode("utf-8")
        ).hexdigest()
    now = Datetime._from_datetime(nanoseconds_to_utc_datetime(int(block_nanos or 0)))
    return {
        "block_hash": block_hash,
        "block_num": block_height,
        "__input_hash": hashlib.sha3_256(
            f"query:{ctx.route}:{ctx.key}:{int(block_nanos or 0)}".encode("utf-8")
        ).hexdigest(),
        "__xian_execution_mode__": "xian_vm_v2",
        "now": now,
        "chain_id": getattr(ctx.app, "chain_id", None),
    }


def _call_contract_view(
    ctx: QueryContext,
    contract_name: str,
    function_name: str,
    *,
    kwargs: dict[str, Any] | None = None,
) -> Any:
    if not _has_contract(ctx.raw_driver, contract_name):
        return None
    call = {
        "sender": ctx.key or "__query__",
        "contract_name": contract_name,
        "function_name": function_name,
        "kwargs": dict(kwargs or {}),
        "environment": _make_vm_query_environment(ctx),
    }
    run = _run_contract_view(ctx.raw_driver, call)
    if run.unprepared:
        raise ContractPreparationError(str(run.result))
    if run.status_code != 0:
        logger.bind(
            contract=contract_name,
            function=function_name,
            status=run.status_code,
            error_type=type(run.result).__name__,
        ).error("VM query failed")
        return None
    return run.result


def _has_contract(driver, contract_name: str) -> bool:
    has_contract = getattr(driver, "has_contract", None)
    if has_contract is not None:
        return has_contract(contract_name)
    get_contract_ir = getattr(driver, "get_contract_ir", None)
    contract_ir = get_contract_ir(contract_name) if get_contract_ir else None
    return driver.get_contract_source(contract_name) is not None or contract_ir is not None


def _run_contract_view(driver, call: dict[str, Any]):
    """A view in Rust: unmetered, without fees, on a fork of the pending
    state that is dropped afterwards."""
    environment, overlay = driver.committed_storage()
    try:
        protocol = next_protocol(driver)
    except ValueError as exc:
        raise QueryContractFailure(str(exc)) from exc
    return execute_tx(
        environment,
        overlay.snapshot(),
        sender=call["sender"],
        contract_name=call["contract_name"],
        function_name=call["function_name"],
        kwargs=call["kwargs"],
        context=vm_call_context(**call),
        meter=False,
        protected_keys=(EXECUTION_POLICY_KEY,),
        protocol=protocol,
    )


def _pending_validators_votes(
    raw_driver,
    *,
    limit: int = DEFAULT_LIST_QUERY_LIMIT,
    offset: int = 0,
) -> list[dict]:
    total_votes = raw_driver.get("validators.total_votes") or 0
    if total_votes > MAX_ARCHIVE_SCAN:
        raise QueryContractFailure(
            "Proposal archive exceeds one bounded lookup; use /validators_open_votes_page."
        )
    items = open_votes_page(raw_driver, limit=MAX_ARCHIVE_SCAN)["items"]
    return items[offset : offset + limit]


def _validators_vote(raw_driver, proposal_id: int) -> dict | None:
    record = raw_driver.get(f"validators.votes:{proposal_id}")
    if not isinstance(record, dict):
        return None
    entry = dict(record)
    entry["proposal_id"] = proposal_id
    return entry


def _validators_vote_records(raw_driver, proposal_id: int) -> list[dict]:
    record = _validators_vote(raw_driver, proposal_id)
    if not isinstance(record, dict):
        return []

    snapshot = record.get("member_snapshot")
    if not isinstance(snapshot, list):
        snapshot = []

    records: list[dict] = []
    for voter in snapshot:
        if not isinstance(voter, str):
            continue
        records.append(
            {
                "proposal_id": proposal_id,
                "voter": voter,
                "vote": raw_driver.get(f"validators.vote_records:{proposal_id}:{voter}"),
                "weight": raw_driver.get(f"validators.vote_weights:{proposal_id}:{voter}") or 0,
            }
        )
    return records


def _contract_ir_for_metadata(raw_driver, contract_name: str) -> dict[str, Any] | None:
    get_contract_ir = getattr(raw_driver, "get_contract_ir", None)
    if get_contract_ir is None:
        return None

    module_ir_json = get_contract_ir(contract_name)
    if not isinstance(module_ir_json, str) or not module_ir_json:
        return None

    try:
        module_ir = json.loads(module_ir_json)
    except json.JSONDecodeError:
        logger.warning(f"invalid contract IR metadata for {contract_name}")
        return None

    if not isinstance(module_ir, dict):
        return None
    return module_ir


def _methods_for_contract_ir(module_ir: dict[str, Any]) -> list[dict[str, Any]]:
    """The functions a transaction can call, with their arguments."""
    methods: list[dict[str, Any]] = []
    for function in module_ir.get("functions", []):
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str) or function.get("visibility") != "export":
            continue

        arguments: list[dict[str, Any]] = []
        for parameter in function.get("parameters", []):
            if not isinstance(parameter, dict):
                continue
            parameter_name = parameter.get("name")
            if not isinstance(parameter_name, str):
                continue
            argument = {"name": parameter_name}
            annotation = parameter.get("annotation")
            if isinstance(annotation, str):
                argument["type"] = annotation
            arguments.append(argument)

        methods.append({"name": name, "arguments": arguments})
    return methods


def _variables_for_contract_ir(module_ir: dict[str, Any]) -> dict[str, list[str]]:
    variables: list[str] = []
    hashes: list[str] = []

    for declaration in module_ir.get("global_declarations", []):
        if not isinstance(declaration, dict) or declaration.get("node") != "storage_decl":
            continue
        name = declaration.get("name")
        storage_type = declaration.get("storage_type")
        if not isinstance(name, str):
            continue
        if storage_type == "Variable":
            variables.append(name.removeprefix("__"))
        elif storage_type == "Hash":
            hashes.append(name.removeprefix("__"))

    return {"variables": variables, "hashes": hashes}


def _resolve_contract_info(ctx: QueryContext, contract_name: str) -> dict[str, Any]:
    return {
        "name": contract_name,
        "owner": ctx.raw_driver.get_owner(contract_name),
        "developer": ctx.raw_driver.get_contract_developer(contract_name),
        "deployer": ctx.raw_driver.get_contract_deployer(contract_name),
        "initiator": ctx.raw_driver.get_contract_initiator(contract_name),
        "submitted_at": _submission_iso(ctx.raw_driver.get_time_submitted(contract_name)),
        "has_source": ctx.raw_driver.get_contract_source(contract_name) is not None,
    }


def _resolve_contract_listing(ctx: QueryContext) -> dict[str, Any]:
    pagination = _offset_pagination(ctx.params)
    sort_key = ctx.params.get("sort", "submitted_at").strip().lower()
    if sort_key not in {"submitted_at", "created_at", "name"}:
        sort_key = "submitted_at"
    if sort_key == "created_at":
        sort_key = "submitted_at"
    descending = ctx.params.get("order", "desc").strip().lower() != "asc"

    names, following = contract_names_page(ctx.raw_driver, limit=MAX_LEGACY_CONTRACTS + 1)
    if following is not None or len(names) > MAX_LEGACY_CONTRACTS:
        raise QueryContractFailure(
            "Contract archive exceeds one bounded lookup; use /contracts_page."
        )
    records = _contract_listing_records(ctx, names)

    sorted_records = _sort_contract_records(
        records,
        sort_key=sort_key,
        descending=descending,
    )
    return {
        "items": sorted_records[pagination.offset : pagination.offset + pagination.limit],
        "total": len(sorted_records),
        "limit": pagination.limit,
        "offset": pagination.offset,
        "sort": sort_key,
        "order": "desc" if descending else "asc",
    }


def _contract_listing_records(ctx, names):
    return [
        {
            "name": name,
            "submitted_at": _submission_iso(ctx.raw_driver.get(f"{name}.__submitted__")),
            "developer": ctx.raw_driver.get(f"{name}.__developer__"),
            "has_source": has_source,
        }
        for name, has_source in names
    ]


def _resolve_contract_page(ctx):
    try:
        after = parse_contract_cursor(ctx.params.get("after"))
    except (ValueError, UnicodeError) as exc:
        raise QueryContractFailure(str(exc)) from None
    limit = _bounded_int_param(ctx.params, "limit", default=25, minimum=1, maximum=100)
    names, following = contract_names_page(ctx.raw_driver, limit=limit, after=after)
    return {
        "items": _contract_listing_records(ctx, names),
        "next_after": following,
        "limit": limit,
        "sort": "name",
        "order": "asc",
    }


def _resolve_perf_status(ctx: QueryContext) -> dict[str, Any]:
    return ctx.app.profiler.snapshot()


def _resolve_pending_unbonds(ctx: QueryContext) -> list[dict] | None:
    page = _pending_unbond_page(ctx)
    if page["next_cursor"] is not None:
        raise QueryContractFailure(
            "More than 100 pending unbonds; use /validators_pending_unbonds_page with its cursor."
        )
    return page["unbonds"]


def _pending_unbond_page(ctx: QueryContext, *, cursor=None, limit=MAX_UNBOND_PAGE_LIMIT) -> dict:
    page = _call_contract_view(
        ctx,
        "validators",
        "get_pending_unbond_page",
        kwargs={"owner": ctx.key, "cursor": cursor, "limit": limit},
    )
    if not isinstance(page, dict):
        raise QueryContractFailure("Unable to read pending unbonds; check the owner and cursor.")
    return page


def _archive_id_cursor(params: dict[str, str], *, kind="Pending-unbond") -> int | None:
    raw = params.get("cursor")
    if raw is None:
        return None
    try:
        cursor = int(raw)
    except ValueError:
        raise QueryContractFailure(f"{kind} cursor must be a positive integer.") from None
    if cursor <= 0:
        raise QueryContractFailure(f"{kind} cursor must be a positive integer.")
    return cursor


def _resolve_keys_query(ctx: QueryContext) -> QueryResult:
    prefix = ctx.key
    if not prefix:
        raise QueryContractFailure("A key scan requires a prefix.")
    params = ctx.params
    limit = _bounded_int_param(
        params,
        "limit",
        default=DEFAULT_KEYS_QUERY_LIMIT,
        minimum=1,
        maximum=MAX_KEYS_QUERY_LIMIT,
    )
    after = params.get("after")
    full_after_key = _keys_query_seek(prefix, params)
    list_of_keys, has_more = ctx.raw_driver.scan_keys_from_disk(
        prefix,
        limit=limit,
        after_key=full_after_key,
    )
    items = [_keys_query_suffix(prefix, full_key) for full_key in list_of_keys]
    next_after = None
    next_after_hex = None
    if has_more and items:
        last_key = list_of_keys[-1]
        next_after = items[-1]
        if _keys_query_after_key(prefix, next_after) != last_key:
            next_after = last_key
        next_after_hex = last_key.encode("utf-8").hex()
    return QueryResult(
        result={
            "prefix": prefix,
            "items": items,
            "limit": limit,
            "after": after if after else None,
            "next_after": next_after,
            "next_after_hex": next_after_hex,
            "has_more": has_more,
        },
        key=prefix,
    )


async def _handle_get(ctx: QueryContext) -> QueryResult:
    if ctx.key.startswith("_accounts."):
        return QueryResult(result=ctx.raw_driver.value_from_disk(ctx.key))
    return QueryResult(result=ctx.raw_driver.get(ctx.key))


async def _handle_health(_ctx: QueryContext) -> QueryResult:
    return QueryResult(result="OK")


async def _handle_evidence_policy(ctx: QueryContext) -> QueryResult:
    if len(ctx.path_parts) != 1:
        raise QueryContractFailure(f"{ctx.route} does not accept path arguments")
    try:
        result = committed_evidence_policy_response(
            ctx.raw_driver, include_block_hash=ctx.route == "retention_policy"
        )
    except ValueError as exc:
        raise QueryContractFailure(str(exc)) from exc
    if ctx.route == "evidence_policy":
        return QueryResult(result=result, key=ctx.route)

    async def include_index_watermark():
        # Only an explicitly disabled BDS removes the indexing constraint.
        indexed = None
        if ctx.app.bds_enabled is not False:
            bds = getattr(ctx.app, "bds", None)
            indexed = 0 if bds is None else await bds.retention_height(int(result["height"]))
        return {**result, "indexed_height": indexed}

    return QueryResult(result=None, key=ctx.route, deferred=include_index_watermark)


async def _handle_protocol_status(ctx: QueryContext) -> QueryResult:
    driver = ctx.raw_driver
    status = schedule_status(committed_schedule_text(driver), committed_height(driver))
    return QueryResult(result=status, key=ctx.route)


async def _handle_execution_schedule(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=ctx.raw_driver.value_from_disk(EXECUTION_POLICY_KEY), key=ctx.route)


async def _handle_get_next_nonce(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=ctx.app.nonce_storage.get_next_nonce(ctx.key))


async def _handle_contract_source(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=ctx.raw_driver.get_contract_source(ctx.key))


async def _handle_contract_ir(ctx: QueryContext) -> QueryResult:
    get_contract_ir = getattr(ctx.raw_driver, "get_contract_ir", None)
    if get_contract_ir is None:
        return QueryResult(result=None)
    return QueryResult(result=get_contract_ir(ctx.key))


async def _handle_contract_methods(ctx: QueryContext) -> QueryResult:
    module_ir = _contract_ir_for_metadata(ctx.raw_driver, ctx.key)
    if module_ir is not None:
        return QueryResult(result={"methods": _methods_for_contract_ir(module_ir)})

    contract_source = ctx.raw_driver.get_contract_source(ctx.key)
    if contract_source is None:
        return QueryResult(result=None)
    return QueryResult(result={"methods": parser.methods_for_contract(contract_source)})


async def _handle_contract_vars(ctx: QueryContext) -> QueryResult:
    module_ir = _contract_ir_for_metadata(ctx.raw_driver, ctx.key)
    if module_ir is not None:
        return QueryResult(result=_variables_for_contract_ir(module_ir))

    contract_source = ctx.raw_driver.get_contract_source(ctx.key)
    if contract_source is None:
        return QueryResult(result=None)
    return QueryResult(result=parser.variables_for_contract(contract_source))


async def _handle_contract_info(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=_resolve_contract_info(ctx, ctx.key))


async def _handle_contracts(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=_resolve_contract_listing(ctx))


async def _handle_contracts_page(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=_resolve_contract_page(ctx))


async def _handle_ping(_ctx: QueryContext) -> QueryResult:
    return QueryResult(result={"status": "online"})


async def _handle_perf_status(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=_resolve_perf_status(ctx))


def _validator_view(ctx: QueryContext, function: str) -> QueryResult:
    return QueryResult(result=_call_contract_view(ctx, "validators", function))


async def _handle_validators_policy(ctx: QueryContext) -> QueryResult:
    return _validator_view(ctx, "get_policy_config")


async def _handle_validators_active(ctx: QueryContext) -> QueryResult:
    return _validator_view(ctx, "get_active_validators")


async def _handle_validators_candidates(ctx: QueryContext) -> QueryResult:
    return _validator_view(ctx, "get_pending_candidates")


async def _handle_validators_validator(ctx: QueryContext) -> QueryResult:
    return QueryResult(
        result=_call_contract_view(
            ctx,
            "validators",
            "get_validator",
            kwargs={"account": ctx.key},
        )
    )


async def _handle_validators_pending_unbonds(
    ctx: QueryContext,
) -> QueryResult:
    return QueryResult(result=_resolve_pending_unbonds(ctx))


async def _handle_validators_pending_unbonds_page(ctx: QueryContext) -> QueryResult:
    return QueryResult(
        result=_pending_unbond_page(
            ctx,
            cursor=_archive_id_cursor(ctx.params),
            limit=_bounded_int_param(
                ctx.params,
                "limit",
                default=MAX_UNBOND_PAGE_LIMIT,
                minimum=1,
                maximum=MAX_UNBOND_PAGE_LIMIT,
            ),
        )
    )


async def _handle_validators_open_votes(ctx: QueryContext) -> QueryResult:
    pagination = _offset_pagination(ctx.params)
    return QueryResult(
        result=_pending_validators_votes(
            ctx.raw_driver,
            limit=pagination.limit,
            offset=pagination.offset,
        )
    )


async def _handle_validators_open_votes_page(ctx: QueryContext) -> QueryResult:
    cursor = _archive_id_cursor(ctx.params, kind="Proposal")
    limit = _bounded_int_param(ctx.params, "limit", default=25, minimum=1, maximum=100)
    try:
        page = open_votes_page(ctx.raw_driver, limit=limit, cursor=cursor)
    except ValueError as exc:
        raise QueryContractFailure(str(exc)) from None
    return QueryResult(result=page)


async def _handle_validators_vote(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=_validators_vote(ctx.raw_driver, int(ctx.path_parts[1])))


async def _handle_validators_vote_records(ctx: QueryContext) -> QueryResult:
    return QueryResult(
        result=_validators_vote_records(
            ctx.raw_driver,
            int(ctx.path_parts[1]),
        )
    )


async def _handle_simulate_tx(ctx: QueryContext) -> QueryResult:
    if len(ctx.path_parts) == 2 and not ctx.data:
        payload = ctx.path_parts[1]
    elif len(ctx.path_parts) == 1 and ctx.data:
        payload = ctx.data
    else:
        raise QueryContractFailure("supply a single simulation payload in data or path")
    prepared = ctx.app.simulator.prepare_encoded_transaction(payload)
    if isinstance(prepared, dict):
        return QueryResult(result=prepared)
    return QueryResult(result=None, deferred=prepared.run)


async def _handle_state_patch_bundles(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=ctx.app.state_patch_manager.get_local_bundle_inventory())


async def _handle_scheduled_state_patches(ctx: QueryContext) -> QueryResult:
    return QueryResult(
        result=ctx.app.state_patch_manager.get_scheduled_patch_inventory(int(ctx.path_parts[1]))
    )


async def _handle_keys(ctx: QueryContext) -> QueryResult:
    return _resolve_keys_query(ctx)


def _require_bds(ctx: QueryContext):
    if not hasattr(ctx.app, "bds"):
        raise RuntimeError("BDS service is not initialized")
    if ctx.route not in {"bds_status", "bds_spool"} and not ctx.app.bds.index_ready:
        raise QueryContractFailure("BDS has not verified its genesis and indexed history")
    return ctx.app.bds


async def _handle_blocks(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(result=await _require_bds(ctx).get_blocks(options.limit, options.offset))


async def _handle_bds_status(ctx: QueryContext) -> QueryResult:
    return QueryResult(
        result=await _require_bds(ctx).get_status(current_block_height=ctx.bds_block_height)
    )


async def _handle_bds_readiness(ctx: QueryContext) -> QueryResult:
    if len(ctx.path_parts) != 2 or not re.fullmatch("[0-9a-f]{32}", ctx.path_parts[1]):
        raise QueryContractFailure("Expected a 32-character lowercase hex probe")
    return QueryResult(
        result=await _require_bds(ctx).graphql_readiness(
            probe=ctx.path_parts[1], current_block_height=ctx.bds_block_height
        )
    )


async def _handle_bds_spool(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result=await _require_bds(ctx).get_spool_entries(
            options.limit,
            options.offset,
        )
    )


async def _handle_block(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_block(int(ctx.key)))


async def _handle_block_by_hash(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_block_by_hash(ctx.key))


async def _handle_tx(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_tx(ctx.key))


async def _handle_txs_for_block(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_txs_for_block(ctx.key))


async def _handle_txs_by_sender(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result=await _require_bds(ctx).get_txs_by_sender(
            ctx.key,
            options.limit,
            options.offset,
        )
    )


async def _handle_addresses(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result={
            "available": True,
            "items": await _require_bds(ctx).get_recent_addresses(
                options.limit,
                options.offset,
            ),
            "limit": options.limit,
            "offset": options.offset,
        }
    )


async def _handle_txs_by_contract(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result=await _require_bds(ctx).get_txs_by_contract(
            ctx.key,
            options.limit,
            options.offset,
        )
    )


async def _handle_events_for_tx(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_events_for_tx(ctx.key))


async def _handle_events(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result=await _require_bds(ctx).get_events(
            ctx.path_parts[1],
            ctx.path_parts[2],
            options.limit,
            options.offset,
            after_id=_event_cursor(ctx.params.get("after_id")),
        )
    )


def _decode_event_selector(encoded: str) -> list:
    # Hex keeps slashes, quotes and control characters out of the route grammar.
    if len(encoded) > 65536:
        raise QueryContractFailure("Event selector exceeds 32 KiB")
    try:
        selector = json.loads(unhexlify(encoded).decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise QueryContractFailure("Invalid event selector encoding") from exc
    if not isinstance(selector, list) or len(selector) != 3:
        raise QueryContractFailure("Expected [contract, event, filters]")
    return selector


def _event_selector(encoded: str) -> tuple[str, str, dict[str, str]]:
    contract, event, fields = _decode_event_selector(encoded)
    if not isinstance(fields, dict) or len(fields) > 3:
        raise QueryContractFailure("Expected up to three indexed parameters")
    if not all(isinstance(s, str) and s.strip() for s in (contract, event, *fields)):
        raise QueryContractFailure("Event names must be nonempty strings")
    if not all(isinstance(value, str) for value in fields.values()):
        raise QueryContractFailure("Expected exact event attribute text")
    return contract, event, fields


def _matches_indexed_fields(row: dict, fields: dict[str, str]) -> bool:
    if not fields:
        return True
    payload = row["data_indexed"]
    indexed = decode(payload) if isinstance(payload, str) else payload
    return all(
        key in indexed and event_attribute_text(indexed[key]) == text
        for key, text in fields.items()
    )


async def _handle_event_page(ctx: QueryContext) -> QueryResult:
    contract, event, fields = _event_selector(ctx.key)
    limit = _bounded_int_param(
        ctx.params,
        "limit",
        default=DEFAULT_LIST_QUERY_LIMIT,
        minimum=1,
        maximum=MAX_LIST_QUERY_LIMIT,
    )
    after = _event_cursor(ctx.params.get("after_id"))
    if "after_id" in ctx.params and after is None:
        raise QueryContractFailure("Invalid event cursor")
    rows = await _require_bds(ctx).get_events(contract, event, limit, 0, after_id=after)
    # Bound server work even on sparse streams. Advance past scanned nonmatches
    # only after the consumer has successfully handled all selected events.
    return QueryResult(
        result={
            "items": [row for row in rows if _matches_indexed_fields(row, fields)],
            "scanned_id": max((row["id"] for row in rows), default=after or 0),
            "full": len(rows) == limit,
        },
        key=contract,
    )


async def _handle_recent_events(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result={
            "available": True,
            "items": await _require_bds(ctx).get_recent_events(
                options.limit,
                options.offset,
            ),
            "limit": options.limit,
            "offset": options.offset,
        }
    )


async def _handle_dex_candles(ctx: QueryContext) -> QueryResult:
    try:
        offset = int(ctx.params.get("offset", "0"))
    except ValueError:
        offset = None
    if offset != 0:
        raise QueryContractFailure(
            "Candle queries accept only offset=0. Pass next_before as end for older candles."
        )
    limit = _bounded_int_param(
        ctx.params, "limit", default=DEFAULT_LIST_QUERY_LIMIT, maximum=MAX_LIST_QUERY_LIMIT
    )
    spec = get_candle_source_spec(ctx.params.get("source"))

    contract = ctx.params.get("contract")
    if contract is not None:
        spec = spec.with_contract(contract)

    market_id, _market_id_int = spec.normalize_market_id(ctx.key)
    interval_seconds = _duration_seconds_param(
        ctx.params,
        "interval",
        default=DEFAULT_DEX_CANDLE_INTERVAL_SECONDS,
    )
    return QueryResult(
        result=await _require_bds(ctx).get_dex_candles(
            market_id,
            source_spec=spec,
            interval_seconds=interval_seconds,
            limit=limit,
            start_time=_optional_timestamp_param(ctx.params, "start"),
            end_time=_optional_timestamp_param(ctx.params, "end"),
        )
    )


async def _handle_state(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result=await _require_bds(ctx).get_state(
            ctx.key,
            options.limit,
            options.offset,
        )
    )


async def _handle_token_balances(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    include_zero = ctx.params.get("include_zero", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    return QueryResult(
        result=await _require_bds(ctx).get_token_balances(
            ctx.key,
            options.limit,
            options.offset,
            include_zero=include_zero,
        )
    )


async def _handle_token_contracts(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result=await _require_bds(ctx).get_token_contracts(
            options.limit,
            options.offset,
        )
    )


async def _handle_state_history(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result=await _require_bds(ctx).get_state_history(
            ctx.key,
            options.limit,
            options.offset,
        )
    )


async def _handle_state_previous(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_state_previous(ctx.key))


async def _handle_state_for_tx(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_state_for_tx(ctx.key))


async def _handle_state_for_block(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_state_for_block(ctx.key))


async def _handle_state_patches(ctx: QueryContext) -> QueryResult:
    options = _offset_pagination(ctx.params)
    return QueryResult(
        result=await _require_bds(ctx).get_state_patches(
            options.limit,
            options.offset,
        )
    )


async def _handle_state_patches_for_block(ctx: QueryContext) -> QueryResult:
    return QueryResult(
        result=await _require_bds(ctx).get_state_patches_for_block(int(ctx.path_parts[1]))
    )


async def _handle_state_patch(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_state_patch_by_hash(ctx.key))


async def _handle_state_changes_for_patch(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_state_changes_for_patch(ctx.key))


async def _handle_developer_rewards(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_developer_rewards(ctx.key))


async def _handle_contract_summary(ctx: QueryContext) -> QueryResult:
    return QueryResult(result=await _require_bds(ctx).get_contract_summary(ctx.key))


async def _matrict_query(ctx):
    from xian.matrict import ledger_page

    return QueryResult(result=ledger_page(ctx))


CORE_QUERY_HANDLERS = {
    "matrict": _matrict_query,
    "get": _handle_get,
    "evidence_policy": _handle_evidence_policy,
    "retention_policy": _handle_evidence_policy,
    "health": _handle_health,
    "protocol_status": _handle_protocol_status,
    "execution_schedule": _handle_execution_schedule,
    "get_next_nonce": _handle_get_next_nonce,
    "contract_source": _handle_contract_source,
    "contract_ir": _handle_contract_ir,
    "contract_methods": _handle_contract_methods,
    "contract_vars": _handle_contract_vars,
    "contract_info": _handle_contract_info,
    "contracts": _handle_contracts,
    "contracts_page": _handle_contracts_page,
    "ping": _handle_ping,
    "perf_status": _handle_perf_status,
    "simulate_tx": _handle_simulate_tx,
    "state_patch_bundles": _handle_state_patch_bundles,
    "scheduled_state_patches": _handle_scheduled_state_patches,
    "keys": _handle_keys,
    "validators_policy": _handle_validators_policy,
    "validators_active": _handle_validators_active,
    "validators_candidates": _handle_validators_candidates,
    "validators_validator": _handle_validators_validator,
    "validators_pending_unbonds": _handle_validators_pending_unbonds,
    "validators_pending_unbonds_page": _handle_validators_pending_unbonds_page,
    "validators_open_votes": _handle_validators_open_votes,
    "validators_open_votes_page": _handle_validators_open_votes_page,
    "validators_vote": _handle_validators_vote,
    "validators_vote_records": _handle_validators_vote_records,
}


BDS_QUERY_HANDLERS = {
    "blocks": _handle_blocks,
    "bds_status": _handle_bds_status,
    "bds_readiness": _handle_bds_readiness,
    "bds_spool": _handle_bds_spool,
    "block": _handle_block,
    "block_by_hash": _handle_block_by_hash,
    "tx": _handle_tx,
    "txs_for_block": _handle_txs_for_block,
    "txs_by_sender": _handle_txs_by_sender,
    "addresses": _handle_addresses,
    "txs_by_contract": _handle_txs_by_contract,
    "events_for_tx": _handle_events_for_tx,
    "events": _handle_events,
    "event_page": _handle_event_page,
    "recent_events": _handle_recent_events,
    "dex_candles": _handle_dex_candles,
    "state": _handle_state,
    "token_contracts": _handle_token_contracts,
    "token_balances": _handle_token_balances,
    "state_history": _handle_state_history,
    "state_previous": _handle_state_previous,
    "state_for_tx": _handle_state_for_tx,
    "state_for_block": _handle_state_for_block,
    "state_patches": _handle_state_patches,
    "state_patches_for_block": _handle_state_patches_for_block,
    "state_patch": _handle_state_patch,
    "state_changes_for_patch": _handle_state_changes_for_patch,
    "developer_rewards": _handle_developer_rewards,
    "contract_summary": _handle_contract_summary,
}


async def _execute_query(ctx: QueryContext) -> QueryResult:
    handler = CORE_QUERY_HANDLERS.get(ctx.route)
    if handler is not None:
        return await handler(ctx)

    if ctx.app.bds_enabled:
        handler = BDS_QUERY_HANDLERS.get(ctx.route)
        if handler is not None:
            if ctx.route in {"bds_status", "bds_readiness"}:
                ctx = replace(ctx, bds_block_height=ctx.app.committed_block_meta()["height"])

            async def run_indexer_query():
                return (await handler(ctx)).result

            return QueryResult(result=None, deferred=run_indexer_query)

    raise UnknownQueryPath(f"Unknown query path: {ctx.route}")


def _encode_query_value(result: Any, *, telemetry: bool = False) -> tuple[bytes | None, str | None]:
    if telemetry:
        # Operator measurements include fractional durations and utilization ratios.
        raw = json.dumps(
            result, default=normalize_for_abci_json, separators=(",", ":"), allow_nan=False
        )
        return raw.encode("utf-8"), "json"
    if result is None:
        return None, None
    if is_wrapper_set(result):
        return encode_abci_json(result), "dict"
    if isinstance(result, bool):
        return encode_str("True" if result else "False"), "bool"
    if isinstance(result, str):
        return encode_str(result), "str"
    if isinstance(result, int):
        return encode_str(str(result)), "int"
    if isinstance(result, ContractingDecimal):
        return encode_str(canonical_fixed(result)), "decimal"
    if isinstance(result, dict):
        return encode_abci_json(result), "dict"
    if isinstance(result, list):
        return encode_abci_json(result), "list"
    return encode_str(str(result)), "str"


async def query(self, req) -> ResponseQuery:
    """
    Query the application state
    Request Ex. http://localhost:26657/abci_query?path="path"
    (Yes you need to quote the path)
    """

    async with self._state_transition_lock:
        try:
            prepared = await _query_locked_state(self, req)
        except (ValueError, TypeError) as err:
            logger.bind(**error_fields(err)).error("Invalid committed block metadata")
            return ResponseQuery(code=c.ErrorCode, log="Invalid committed block metadata")
    if isinstance(prepared, ResponseQuery):
        return prepared

    height, route, key, outcome = prepared
    try:
        result = outcome.result if outcome.deferred is None else await outcome.deferred()
        value, type_of_data = _encode_query_value(
            result, telemetry=route in {"perf_status", "bds_status", "bds_spool"}
        )
        if route == "get" and key.startswith("_accounts.") and result is None:
            # Empty protobuf bytes become JSON null at the RPC boundary.
            value = b"\x00"
    except QueryContractFailure as err:
        return ResponseQuery(code=c.ErrorCode, height=height, log=str(err))
    except Exception as err:
        logger.bind(**error_fields(err)).error("ABCI query failed")
        return ResponseQuery(code=c.ErrorCode, height=height)

    return ResponseQuery(
        code=c.OkCode,
        height=height,
        value=value,
        info=type_of_data,
        key=encode_str(outcome.key if outcome.key is not None else key),
    )


def _refused_request(req, height: int) -> str | None:
    if req.height not in (0, height):
        return (
            f"Unsupported query height {req.height}; only latest committed "
            f"height {height} is available (height=0 selects latest)"
        )
    if req.prove:
        return "Merkle proof queries are not supported; use prove=false"
    if len(req.path.encode()) > MAX_QUERY_PATH_BYTES:
        return f"Query path exceeds {MAX_QUERY_PATH_BYTES} bytes"
    return None


async def _query_locked_state(self, req) -> ResponseQuery | tuple[int, str, str, QueryResult]:
    # Use the LMDB marker: current_block_meta may describe an uncommitted block,
    # and the auxiliary JSON mirror can lag a successful commit.
    height = get_committed_latest_block(self.client.raw_driver)["height"]
    refusal = _refused_request(req, height)
    if refusal is not None:
        return ResponseQuery(code=c.ErrorCode, height=height, log=refusal)

    logger.debug("Processing ABCI query")
    path_parts, params = _query_path_parts(req.path)
    route = path_parts[0] if path_parts else ""
    key = path_parts[1] if len(path_parts) > 1 else ""
    ctx = QueryContext(
        app=self,
        path_parts=path_parts,
        params=params,
        route=route,
        key=key,
        data=req.data,
    )

    try:
        outcome = await _execute_query(ctx)
    except QueryContractFailure as err:
        return ResponseQuery(code=c.ErrorCode, height=height, log=str(err))
    except UnknownQueryPath as err:
        logger.bind(**error_fields(err)).warning("Unknown ABCI query route")
        return ResponseQuery(
            code=c.ErrorCode,
            height=height,
            value=b"\x00",
            info=None,
            log=str(err),
        )
    except Exception as err:
        logger.bind(**error_fields(err)).error("ABCI query failed")
        return ResponseQuery(code=c.ErrorCode, height=height)
    return height, route, key, outcome

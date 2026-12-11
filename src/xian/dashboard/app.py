from __future__ import annotations

import asyncio
import base64
import json
import re
import socket
import time
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import aiohttp
import xian_vm_core
from aiohttp import web
from loguru import logger

from xian.account_registry import COMPACT_PREFIX
from xian.config_values import finite_float
from xian.dashboard.pages import bounded_page, namespace_cursor, numeric_cursor
from xian.utils.cometbft import format_url_netloc, normalize_rpc_url
from xian.utils.encoding import hash_bytes
from xian.validator_keys import ADDRESS_PREFIX, ValidatorSuite, consensus_address

STATIC_DIR = Path(__file__).parent / "static"
LOCALNET_PORT_STRIDE = 100
DEFAULT_MAX_WS_CLIENTS = 100
DEFAULT_MAX_WS_CLIENTS_PER_CLIENT = 8
DEFAULT_MAX_STATE_SUBSCRIPTIONS_PER_CLIENT = 64
DEFAULT_MAX_EVENT_SUBSCRIPTIONS_PER_CLIENT = 32
DEFAULT_MAX_WS_MESSAGE_BYTES = 64 * 1024
DEFAULT_MAX_WS_OUTBOUND_QUEUE = 128
DEFAULT_REST_RATE_LIMIT_PER_SECOND = 30.0
DEFAULT_REST_RATE_LIMIT_BURST = 60
DEFAULT_EXPENSIVE_REST_RATE_LIMIT_PER_SECOND = 8.0
DEFAULT_EXPENSIVE_REST_RATE_LIMIT_BURST = 16
DEFAULT_MAX_REST_CONCURRENCY = 32
DEFAULT_RATE_LIMIT_MAX_KEYS = 4096

_EXPENSIVE_API_EXACT_PATHS = {
    "/api/addresses",
    "/api/blockchain",
    "/api/consensus",
    "/api/contracts",
    "/api/monitoring",
    "/api/net_info",
    "/api/recent_events",
    "/api/unconfirmed_txs",
    "/api/validator_dashboard",
    "/api/validators",
}
_EXPENSIVE_API_PREFIXES = (
    "/api/abci_query/",
    "/api/address/",
    "/api/block/",
    "/api/block_results/",
    "/api/contract/",
    "/api/tx/",
)


def _normalized_positive_int(value: int, *, minimum: int = 1) -> int:
    return max(int(value), minimum)


def _normalized_positive_float(
    value: float,
    *,
    minimum: float = 0.001,
) -> float:
    return max(finite_float(value, name="dashboard rate limit"), minimum)


@dataclass
class _DashboardWsClientState:
    outbound_queue: asyncio.Queue[str]
    sender_task: asyncio.Task[None]
    client_key: str


@dataclass
class _NodeFeedState:
    status: str = "offline"


_NODE_FEED = web.AppKey("node_feed", _NodeFeedState)


def _dashboard_client_key(request: web.Request) -> str:
    if request.remote:
        return request.remote

    transport = getattr(request, "transport", None)
    if transport is not None:
        peername = transport.get_extra_info("peername")
        if isinstance(peername, tuple) and peername:
            return str(peername[0])
        if peername:
            return str(peername)

    return "unknown"


@dataclass
class _DashboardTokenBucket:
    rate_per_second: float
    capacity: float
    tokens: float
    updated_at: float

    def consume(self, now: float, cost: float = 1.0) -> tuple[bool, float]:
        if now > self.updated_at:
            elapsed = now - self.updated_at
            self.tokens = min(
                self.capacity,
                self.tokens + elapsed * self.rate_per_second,
            )
            self.updated_at = now

        if self.tokens >= cost:
            self.tokens -= cost
            return True, 0.0

        retry_after = (cost - self.tokens) / self.rate_per_second
        return False, retry_after


class DashboardRateLimiter:
    """Small in-process token bucket limiter for the optional dashboard."""

    def __init__(
        self,
        *,
        rest_rate_limit_per_second: float = DEFAULT_REST_RATE_LIMIT_PER_SECOND,
        rest_rate_limit_burst: int = DEFAULT_REST_RATE_LIMIT_BURST,
        expensive_rest_rate_limit_per_second: float = (
            DEFAULT_EXPENSIVE_REST_RATE_LIMIT_PER_SECOND
        ),
        expensive_rest_rate_limit_burst: int = (DEFAULT_EXPENSIVE_REST_RATE_LIMIT_BURST),
        max_keys: int = DEFAULT_RATE_LIMIT_MAX_KEYS,
        clock=time.monotonic,
    ) -> None:
        self._rest_rate_limit_per_second = _normalized_positive_float(rest_rate_limit_per_second)
        self._rest_rate_limit_burst = _normalized_positive_int(rest_rate_limit_burst)
        self._expensive_rest_rate_limit_per_second = _normalized_positive_float(
            expensive_rest_rate_limit_per_second
        )
        self._expensive_rest_rate_limit_burst = _normalized_positive_int(
            expensive_rest_rate_limit_burst
        )
        self._max_keys = _normalized_positive_int(max_keys)
        self._clock = clock
        self._buckets: dict[tuple[str, str], _DashboardTokenBucket] = {}

    @property
    def bucket_count(self) -> int:
        return len(self._buckets)

    def check(self, request: web.Request) -> web.Response | None:
        group = self._route_group(request.path)
        if group is None:
            return None

        now = self._clock()
        key = (_dashboard_client_key(request), group)
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self._max_keys:
                self._prune(now)
            bucket = self._new_bucket(group, now)
            self._buckets[key] = bucket

        allowed, retry_after = bucket.consume(now)
        if allowed:
            return None

        retry_header = str(max(1, int(retry_after + 0.999)))
        return web.json_response(
            {
                "error": "dashboard rate limit exceeded",
                "retry_after": retry_after,
            },
            status=429,
            headers={"Retry-After": retry_header},
        )

    def _new_bucket(
        self,
        group: str,
        now: float,
    ) -> _DashboardTokenBucket:
        rate, burst = self._policy(group)
        return _DashboardTokenBucket(
            rate_per_second=rate,
            capacity=float(burst),
            tokens=float(burst),
            updated_at=now,
        )

    def _policy(self, group: str) -> tuple[float, int]:
        if group == "expensive":
            return (
                self._expensive_rest_rate_limit_per_second,
                self._expensive_rest_rate_limit_burst,
            )
        return self._rest_rate_limit_per_second, self._rest_rate_limit_burst

    @staticmethod
    def _route_group(path: str) -> str | None:
        if path == "/ws":
            return "websocket"
        if not path.startswith("/api/"):
            return None
        if path in _EXPENSIVE_API_EXACT_PATHS:
            return "expensive"
        if any(path.startswith(prefix) for prefix in _EXPENSIVE_API_PREFIXES):
            return "expensive"
        return "api"

    def _prune(self, now: float) -> None:
        stale_before = now - 3600
        stale_keys = [
            key for key, bucket in self._buckets.items() if bucket.updated_at < stale_before
        ]
        for key in stale_keys:
            self._buckets.pop(key, None)

        while len(self._buckets) >= self._max_keys and self._buckets:
            oldest_key = min(
                self._buckets,
                key=lambda key: self._buckets[key].updated_at,
            )
            self._buckets.pop(oldest_key, None)


class DashboardConcurrencyLimiter:
    def __init__(self, limit: int) -> None:
        self.limit = _normalized_positive_int(limit)
        self.active = 0

    def try_acquire(self) -> bool:
        if self.active >= self.limit:
            return False
        self.active += 1
        return True

    def release(self) -> None:
        if self.active > 0:
            self.active -= 1


@web.middleware
async def dashboard_security_middleware(
    request: web.Request,
    handler,
) -> web.StreamResponse:
    rate_limiter: DashboardRateLimiter | None = request.app.get("rate_limiter")
    if rate_limiter is not None:
        limited_response = rate_limiter.check(request)
        if limited_response is not None:
            return limited_response

    if request.path == "/ws" or not request.path.startswith("/api/"):
        return await handler(request)

    concurrency: DashboardConcurrencyLimiter | None = request.app.get("rest_concurrency_limiter")
    if concurrency is None:
        return await handler(request)

    if not concurrency.try_acquire():
        return web.json_response(
            {"error": "dashboard busy"},
            status=503,
            headers={"Retry-After": "1"},
        )

    try:
        return await handler(request)
    finally:
        concurrency.release()


def _build_ws_url(rpc_url: str) -> str:
    if rpc_url.startswith("https://"):
        return f"wss://{rpc_url.removeprefix('https://')}/websocket"
    return f"ws://{rpc_url.removeprefix('http://')}/websocket"


def _decode_b64(val: str) -> str:
    return base64.b64decode(val).decode("utf-8")


def _raw_tx_bytes(value: str) -> bytes | None:
    try:
        return base64.b64decode(value, validate=True)
    except (TypeError, ValueError):
        return None


def _decode_tx_bytes(raw: bytes, chain_id: str | None) -> dict | None:
    try:
        if raw.startswith(COMPACT_PREFIX):
            if not isinstance(chain_id, str):
                return None
            return xian_vm_core.decode_account_candidate(raw, chain_id)
        decoded = json.loads(bytes.fromhex(raw.decode("ascii")).decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if isinstance(decoded, dict) and isinstance(decoded.get("payload"), dict):
        return decoded
    return None


def _decode_block_tx_entry(b64: str, chain_id: str | None = None) -> dict:
    """Decode a block tx and attach the canonical tx hash when possible."""
    raw = _raw_tx_bytes(b64)
    if raw is None:
        return {"raw": b64}
    entry = _decode_tx_bytes(raw, chain_id) or {"raw": b64}
    entry["tx_hash"] = hash_bytes(raw).upper()
    return entry


def _decode_abci_value(b64: str, *, info: str | None = None) -> str | dict | list | None:
    """Decode a base64 ABCI response value."""
    try:
        raw = _decode_b64(b64)
        if info == "str":
            return raw
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    except Exception:
        return None


async def _local_validator_member(status, session, rpc) -> str | None:
    info = status.get("validator_info", {}) if isinstance(status, dict) else {}
    key = info.get("pub_key", {})
    if not isinstance(key, dict) or not key.get("value"):
        return None
    try:
        # Older status responses expose the value alone for Ed25519.
        suite = ValidatorSuite.from_json_key(
            {"type": key.get("type", ValidatorSuite.ED25519.json_name)}
        )
        raw = suite.decode_json({"type": suite.json_name, "value": key["value"]})
    except (ValueError, TypeError):
        return None
    if suite is ValidatorSuite.ED25519:
        return raw.hex()
    return await _abci_query(session, rpc, f"get/{ADDRESS_PREFIX}{consensus_address(raw).hex()}")


def _normalize_peer_rpc_url(peer: dict) -> str | None:
    node_info = peer.get("node_info", {}) if isinstance(peer, dict) else {}
    other = node_info.get("other", {}) if isinstance(node_info, dict) else {}
    rpc_address = other.get("rpc_address")
    if not isinstance(rpc_address, str) or not rpc_address.strip():
        return None

    normalized = normalize_rpc_url(rpc_address)
    parsed = urlsplit(normalized)
    host = parsed.hostname or ""
    if host in {"0.0.0.0", "::", "127.0.0.1", "localhost"}:
        remote_ip = peer.get("remote_ip")
        if isinstance(remote_ip, str) and remote_ip.strip():
            host = remote_ip.strip()

    if not host:
        return None

    port = parsed.port
    if port is None:
        return None

    return urlunsplit((parsed.scheme or "http", format_url_netloc(host, port), "", "", ""))


def _node_index_from_moniker(moniker: str | None) -> int | None:
    if not isinstance(moniker, str):
        return None
    match = re.fullmatch(r"node-(\d+)", moniker.strip())
    if match is None:
        return None
    return int(match.group(1))


def _loopback_host(host: str | None) -> bool:
    return host in {"127.0.0.1", "localhost", "::1"}


def _localnet_rpc_variants(
    base_rpc_url: str,
    current_moniker: str | None,
    peer_moniker: str | None,
) -> set[str]:
    parsed = urlsplit(base_rpc_url)
    base_host = parsed.hostname
    base_port = parsed.port
    current_index = _node_index_from_moniker(current_moniker)
    peer_index = _node_index_from_moniker(peer_moniker)

    if (
        not _loopback_host(base_host)
        or base_port is None
        or current_index is None
        or peer_index is None
    ):
        return set()

    port = base_port + (peer_index - current_index) * LOCALNET_PORT_STRIDE
    if port <= 0:
        return set()

    scheme = parsed.scheme or "http"
    hosts = ("::1", "localhost") if base_host == "::1" else ("127.0.0.1", "localhost")
    return {urlunsplit((scheme, format_url_netloc(host, port), "", "", "")) for host in hosts}


def _netloc_for_host_port(host: str, port: int) -> str:
    return format_url_netloc(host, port)


def _resolved_rpc_url_variants(rpc_url: str) -> set[str]:
    parsed = urlsplit(rpc_url)
    host = parsed.hostname
    port = parsed.port
    if not host or port is None:
        return set()

    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return set()

    scheme = parsed.scheme or "http"
    variants = set()
    for address in addresses:
        sockaddr = address[4]
        if not sockaddr:
            continue
        resolved_host = sockaddr[0]
        if not resolved_host or resolved_host == host:
            continue
        variants.add(
            urlunsplit(
                (
                    scheme,
                    _netloc_for_host_port(resolved_host, port),
                    "",
                    "",
                    "",
                )
            )
        )
    return variants


async def _allowed_rpc_urls(
    session: aiohttp.ClientSession,
    rpc_url: str,
) -> set[str]:
    allowed = {rpc_url}
    allowed.update(_resolved_rpc_url_variants(rpc_url))
    try:
        status = await _raw_rpc(session, rpc_url, "status")
        net_info = await _raw_rpc(session, rpc_url, "net_info")
    except Exception:
        return allowed

    node_info = status.get("node_info", {}) if isinstance(status, dict) else {}
    current_moniker = node_info.get("moniker")
    native = str(node_info.get("version", "")).startswith("xian-malachite/")

    for peer in net_info.get("peers", []) or []:
        peer_rpc_url = _normalize_peer_rpc_url(peer)
        if peer_rpc_url:
            allowed.add(peer_rpc_url)
        if not native and isinstance(peer, dict):
            peer_moniker = peer.get("node_info", {}).get("moniker")
            allowed.update(_localnet_rpc_variants(rpc_url, current_moniker, peer_moniker))

    return allowed


async def _request_rpc_url(request: web.Request) -> str:
    default_rpc_url = request.app["rpc_url"]
    requested_rpc_url = request.query.get("rpc")
    if not requested_rpc_url:
        return default_rpc_url

    normalized_requested_rpc_url = normalize_rpc_url(requested_rpc_url)
    if normalized_requested_rpc_url == default_rpc_url:
        return default_rpc_url

    allowed_rpc_urls = await _allowed_rpc_urls(request.app["session"], default_rpc_url)
    if normalized_requested_rpc_url not in allowed_rpc_urls:
        raise web.HTTPBadRequest(text=f"Unsupported rpc target: {normalized_requested_rpc_url}")

    return normalized_requested_rpc_url


def _request_int(request: web.Request, key: str, default: int) -> int:
    raw_value = request.query.get(key)
    if raw_value is None:
        return default
    try:
        parsed_value = int(raw_value)
    except (TypeError, ValueError):
        return default
    return max(0, parsed_value)


async def _raw_rpc(
    session: aiohttp.ClientSession,
    rpc_url: str,
    path: str,
    params: dict | None = None,
) -> dict:
    url = f"{rpc_url}/{path}"
    async with session.get(
        url,
        params=params,
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        data = await resp.json()
        return data.get("result", data)


async def _proxy(
    session: aiohttp.ClientSession,
    rpc_url: str,
    path: str,
    params: dict | None = None,
) -> web.Response:
    try:
        result = await _raw_rpc(session, rpc_url, path, params)
        return web.json_response(result)
    except aiohttp.ClientError as exc:
        return web.json_response({"error": f"Node RPC unavailable: {exc}"}, status=502)
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def _abci_query(
    session: aiohttp.ClientSession,
    rpc_url: str,
    query_path: str,
) -> str | dict | list | None:
    """Run an ABCI query and return the decoded value."""
    result = await _raw_rpc(
        session,
        rpc_url,
        "abci_query",
        {"path": json.dumps(f"/{query_path}")},
    )
    response = result.get("response", {})
    if int(response.get("code", 0)) != 0:
        raise RuntimeError(response.get("log") or "ABCI query failed")
    val = response.get("value")
    if not val:
        return None
    return _decode_abci_value(val)


async def _indexed_abci_query(session: aiohttp.ClientSession, rpc_url: str, path: str):
    """Treat an unregistered indexer route as unavailable on this node."""
    try:
        return await _abci_query(session, rpc_url, path)
    except RuntimeError as exc:
        route = path.split("/", 1)[0]
        if str(exc) != f"Unknown query path: {route}":
            raise
        return None


async def _query_cursor_page(
    session,
    rpc,
    path,
    *,
    limit,
    cursor=None,
    items_key="items",
    next_key="next_cursor",
    cursor_key="cursor",
    parse_cursor=numeric_cursor,
    descending=False,
):
    query_path = f"{path}/limit={limit}"
    if cursor is not None:
        query_path += f"/{cursor_key}={quote(str(cursor), safe='')}"
    payload = await _abci_query(session, rpc, query_path)
    return bounded_page(
        payload,
        items_key=items_key,
        next_key=next_key,
        limit=limit,
        cursor=cursor,
        parse_cursor=parse_cursor,
        descending=descending,
    )


# ── Subscription manager ──────────────────────────────────────


class SubscriptionManager:
    """Track per-client subscriptions for state changes and events.

    Clients send JSON messages to subscribe/unsubscribe:

        {"action": "subscribe", "type": "state", "key": "currency.balances:alice"}
        {"action": "subscribe", "type": "state", "key": "currency.balances:*"}
        {"action": "subscribe", "type": "state_v2", "key": "con_token.rows:", "match": "prefix"}
        {"action": "subscribe", "type": "event", "contract": "currency", "event": "Transfer"}
        {"action": "subscribe", "type": "event", "contract": "*"}
        {"action": "unsubscribe", "type": "state", "key": "currency.balances:alice"}
        {"action": "unsubscribe_all"}
        {"action": "list"}

    State subscriptions support glob patterns (fnmatch) on the key.
    Event subscriptions match on contract and optionally event name.
    """

    def __init__(
        self,
        *,
        max_state_subscriptions_per_client: int = DEFAULT_MAX_STATE_SUBSCRIPTIONS_PER_CLIENT,
        max_event_subscriptions_per_client: int = DEFAULT_MAX_EVENT_SUBSCRIPTIONS_PER_CLIENT,
    ):
        # ws -> set of state key patterns
        self._state_subs: dict[web.WebSocketResponse, set[str]] = {}
        # ws -> set of (match mode, literal receipt key or prefix)
        self._state_v2_subs: dict[web.WebSocketResponse, set[tuple[str, str]]] = {}
        # ws -> list of {"contract": pattern, "event": pattern | None}
        self._event_subs: dict[web.WebSocketResponse, list[dict]] = {}
        self._max_state_subscriptions_per_client = _normalized_positive_int(
            max_state_subscriptions_per_client
        )
        self._max_event_subscriptions_per_client = _normalized_positive_int(
            max_event_subscriptions_per_client
        )

    def add_client(self, ws: web.WebSocketResponse) -> None:
        self._state_subs[ws] = set()
        self._event_subs[ws] = []

    def remove_client(self, ws: web.WebSocketResponse) -> None:
        self._state_subs.pop(ws, None)
        self._state_v2_subs.pop(ws, None)
        self._event_subs.pop(ws, None)

    @property
    def has_state_v2_subscribers(self) -> bool:
        return bool(self._state_v2_subs)

    def _state_limit_reached(self, ws: web.WebSocketResponse) -> bool:
        return (
            len(self._state_subs.get(ws, ())) + len(self._state_v2_subs.get(ws, ()))
            >= self._max_state_subscriptions_per_client
        )

    def handle_message(self, ws: web.WebSocketResponse, data: dict) -> dict:
        """Process a subscription message and return a response dict."""
        action = data.get("action")

        if action == "subscribe":
            return self._subscribe(ws, data)
        elif action == "unsubscribe":
            return self._unsubscribe(ws, data)
        elif action == "unsubscribe_all":
            self._state_subs.get(ws, set()).clear()
            self._state_v2_subs.pop(ws, None)
            if ws in self._event_subs:
                self._event_subs[ws].clear()
            return {"status": "ok", "action": "unsubscribe_all"}
        elif action == "list":
            response = {
                "status": "ok",
                "action": "list",
                "state": sorted(self._state_subs.get(ws, set())),
                "events": self._event_subs.get(ws, []),
            }
            if filters := self._state_v2_subs.get(ws):
                response["state_v2"] = [
                    {"key": key, "match": mode} for mode, key in sorted(filters)
                ]
            return response
        else:
            return {"status": "error", "message": f"unknown action: {action}"}

    def _subscribe(self, ws: web.WebSocketResponse, data: dict) -> dict:
        sub_type = data.get("type")
        if sub_type == "state":
            key = data.get("key", "")
            if not key:
                return {"status": "error", "message": "missing key"}
            subs = self._state_subs.setdefault(ws, set())
            if key not in subs and self._state_limit_reached(ws):
                return {
                    "status": "error",
                    "message": "state subscription limit reached",
                }
            subs.add(key)
            return {
                "status": "ok",
                "action": "subscribe",
                "type": "state",
                "key": key,
            }
        elif sub_type == "state_v2":
            return self._update_state_v2(ws, data, subscribe=True)
        elif sub_type == "event":
            contract = data.get("contract", "*")
            event = data.get("event")
            entry = {"contract": contract, "event": event}
            subs = self._event_subs.setdefault(ws, [])
            if entry not in subs and len(subs) >= self._max_event_subscriptions_per_client:
                return {
                    "status": "error",
                    "message": "event subscription limit reached",
                }
            if entry not in subs:
                subs.append(entry)
            return {
                "status": "ok",
                "action": "subscribe",
                "type": "event",
                **entry,
            }
        else:
            return {"status": "error", "message": f"unknown type: {sub_type}"}

    def _unsubscribe(self, ws: web.WebSocketResponse, data: dict) -> dict:
        sub_type = data.get("type")
        if sub_type == "state":
            key = data.get("key", "")
            self._state_subs.get(ws, set()).discard(key)
            return {
                "status": "ok",
                "action": "unsubscribe",
                "type": "state",
                "key": key,
            }
        elif sub_type == "state_v2":
            return self._update_state_v2(ws, data, subscribe=False)
        elif sub_type == "event":
            contract = data.get("contract", "*")
            event = data.get("event")
            entry = {"contract": contract, "event": event}
            subs = self._event_subs.get(ws, [])
            if entry in subs:
                subs.remove(entry)
            return {
                "status": "ok",
                "action": "unsubscribe",
                "type": "event",
                **entry,
            }
        else:
            return {"status": "error", "message": f"unknown type: {sub_type}"}

    def _update_state_v2(self, ws: web.WebSocketResponse, data: dict, *, subscribe: bool) -> dict:
        key = data.get("key")
        mode = data.get("match", "exact")
        if not isinstance(key, str) or not key:
            return {"status": "error", "message": "key must be a non-empty string"}
        if mode not in ("exact", "prefix"):
            return {"status": "error", "message": "match must be exact or prefix"}

        entry = (mode, key)
        filters = self._state_v2_subs.get(ws, set())
        if subscribe:
            if entry not in filters and self._state_limit_reached(ws):
                return {"status": "error", "message": "state subscription limit reached"}
            filters.add(entry)
            self._state_v2_subs[ws] = filters
        else:
            filters.discard(entry)
            if not filters:
                self._state_v2_subs.pop(ws, None)
        return {
            "status": "ok",
            "action": "subscribe" if subscribe else "unsubscribe",
            "type": "state_v2",
            "key": key,
            "match": mode,
        }

    def match_state(self, key: str) -> list[web.WebSocketResponse]:
        """Return all WS clients subscribed to this state key."""
        matched = []
        for ws, patterns in self._state_subs.items():
            for pattern in patterns:
                if fnmatch(key, pattern):
                    matched.append(ws)
                    break
        return matched

    def match_state_v2(self, key: str) -> list[web.WebSocketResponse]:
        return [
            ws
            for ws, filters in self._state_v2_subs.items()
            if any(
                key == pattern if mode == "exact" else key.startswith(pattern)
                for mode, pattern in filters
            )
        ]

    def match_event(self, contract: str, event: str) -> list[web.WebSocketResponse]:
        """Return all WS clients subscribed to this contract event."""
        matched = []
        for ws, subs in self._event_subs.items():
            for sub in subs:
                if fnmatch(contract, sub["contract"]) and (
                    sub["event"] is None or fnmatch(event, sub["event"])
                ):
                    matched.append(ws)
                    break
        return matched


# ── WebSocket: node event subscriber ─────────────────────────

_SUBSCRIBE_NEW_BLOCK = json.dumps(
    {
        "jsonrpc": "2.0",
        "method": "subscribe",
        "id": 0,
        "params": {"query": "tm.event='NewBlock'"},
    }
)

_SUBSCRIBE_TX = json.dumps(
    {
        "jsonrpc": "2.0",
        "method": "subscribe",
        "id": 1,
        "params": {"query": "tm.event='Tx'"},
    }
)

_RECONNECT_DELAYS = [1, 2, 4, 8, 16, 30]


async def _node_event_subscriber(app: web.Application) -> None:
    """Maintain the node event connection and fan out committed events."""
    ws_url = app["ws_url"]
    session = app["session"]
    delay_idx = 0

    while True:
        try:
            logger.info("Connecting to node event WebSocket")
            async with session.ws_connect(ws_url, heartbeat=20.0) as ws:
                await _read_node_events(app, ws)

        except asyncio.CancelledError:
            logger.info("Node event subscriber task cancelled")
            return
        except Exception:
            logger.exception("Node event WebSocket connection failed")

        if app[_NODE_FEED].status == "online":
            delay_idx = 0
        await _broadcast_status(app, "offline")
        delay = _RECONNECT_DELAYS[min(delay_idx, len(_RECONNECT_DELAYS) - 1)]
        delay_idx += 1
        logger.info(f"Reconnecting to node event WebSocket in {delay}s")
        await asyncio.sleep(delay)


async def _read_node_events(app: web.Application, ws: aiohttp.ClientWebSocketResponse) -> None:
    pending = {0, 1}
    await ws.send_str(_SUBSCRIBE_NEW_BLOCK)
    await ws.send_str(_SUBSCRIBE_TX)
    async for msg in ws:
        if msg.type == aiohttp.WSMsgType.ERROR:
            return
        if msg.type != aiohttp.WSMsgType.TEXT:
            continue
        try:
            data = json.loads(msg.data)
        except ValueError:
            logger.exception("Invalid node event message")
            continue
        if not isinstance(data, dict):
            continue
        reply_id = data.get("id")
        if type(reply_id) is int and reply_id in pending:
            if data.get("error"):
                logger.warning("Node refused an event subscription")
                return
            pending.remove(reply_id)
            if not pending:
                await _broadcast_status(app, "online")
        try:
            await _handle_cometbft_event(app, data)
        except Exception:
            logger.exception("Error handling node event")


async def _handle_cometbft_event(app: web.Application, data: dict) -> None:
    """Route node events in the Tendermint JSON-RPC envelope."""
    result = data.get("result", {})
    event_data = result.get("data", {})
    event_type = event_data.get("type")

    if event_type == "tendermint/event/NewBlock":
        await _handle_new_block(app, event_data)
    elif event_type == "tendermint/event/Tx":
        await _handle_tx_event(app, event_data)


async def _handle_new_block(app: web.Application, event_data: dict) -> None:
    """Broadcast new block summary to all connected clients."""
    value = event_data.get("value", {})
    block = value.get("block", {})
    header = block.get("header", {})
    txs_raw = (block.get("data") or {}).get("txs") or []

    decoded_txs = []
    for raw_tx in txs_raw:
        tx = _decode_block_tx_entry(raw_tx, header.get("chain_id"))
        payload = tx.get("payload", {})
        if payload:
            decoded_txs.append(
                {
                    "tx_hash": tx.get("tx_hash"),
                    "contract": payload.get("contract"),
                    "function": payload.get("function"),
                    "sender": payload.get("sender"),
                    "chi_supplied": payload.get("chi_supplied"),
                }
            )

    block_id = value.get("block_id", {})

    message = json.dumps(
        {
            "type": "new_block",
            "height": int(header.get("height", 0)),
            "hash": block_id.get("hash", ""),
            "time": header.get("time", ""),
            "num_txs": len(txs_raw),
            "proposer": header.get("proposer_address", ""),
            "txs": decoded_txs,
        }
    )

    await _broadcast(app, message)


def _receipt_state(encoded: object) -> list:
    if not isinstance(encoded, str):
        return []
    try:
        receipt = json.loads(base64.b64decode(encoded, validate=True).decode("utf-8"))
    except (ValueError, RecursionError):
        return []
    state = receipt.get("state") if isinstance(receipt, dict) else None
    return state if isinstance(state, list) else []


def _publish_receipt_state(app: web.Application, encoded: object) -> None:
    subs: SubscriptionManager = app["subscriptions"]
    if not subs.has_state_v2_subscribers:
        return
    for write in _receipt_state(encoded):
        if (
            not isinstance(write, dict)
            or not isinstance(key := write.get("key"), str)
            or "value" not in write
        ):
            continue
        matched = subs.match_state_v2(key)
        if matched:
            try:
                msg = json.dumps(
                    {"type": "state_change_v2", "key": key, "value": write["value"]},
                    allow_nan=False,
                )
            except (ValueError, RecursionError):
                continue
            for ws in matched:
                _queue_dashboard_ws_message(app, ws, msg)


async def _handle_tx_event(app: web.Application, event_data: dict) -> None:
    """Route per-tx state changes and contract events to subscribers."""
    subs: SubscriptionManager = app["subscriptions"]
    value = event_data.get("value", {})
    tx_result = value.get("TxResult", {})
    result = tx_result.get("result", {})

    # Parse ABCI events from the tx result
    events = result.get("events", [])

    for event in events:
        event_type = event.get("type", "")
        attributes = event.get("attributes", [])

        if event_type == "StateChange":
            for attr in attributes:
                # Reverse the key translation: __ → : then _ → .
                state_key = attr.get("key", "").replace("__", ":").replace("_", ".")

                matched = subs.match_state(state_key)
                if matched:
                    msg = json.dumps(
                        {
                            "type": "state_change",
                            "key": state_key,
                            "value": attr.get("value", ""),
                        }
                    )
                    for ws in matched:
                        _queue_dashboard_ws_message(app, ws, msg)
        else:
            attrs = {attr.get("key", ""): attr.get("value", "") for attr in attributes}
            contract = attrs.get("contract", "")

            matched = subs.match_event(contract, event_type)
            if matched:
                msg = json.dumps(
                    {
                        "type": "contract_event",
                        "event": event_type,
                        "contract": contract,
                        "data": {
                            k: v
                            for k, v in attrs.items()
                            if k not in ("contract", "signer", "caller")
                        },
                        "signer": attrs.get("signer", ""),
                        "caller": attrs.get("caller", ""),
                    }
                )
                for ws in matched:
                    _queue_dashboard_ws_message(app, ws, msg)

    _publish_receipt_state(app, result.get("data"))


async def _close_dashboard_ws_client(
    app: web.Application,
    ws: web.WebSocketResponse,
    *,
    close_code: int | None = None,
    message: str = "",
) -> None:
    state = app.get("ws_client_states", {}).pop(ws, None)
    subs: SubscriptionManager | None = app.get("subscriptions")
    if subs is not None:
        subs.remove_client(ws)
    app.get("ws_clients", set()).discard(ws)

    if state is not None:
        ws_client_counts = app.get("ws_client_counts", {})
        client_count = ws_client_counts.get(state.client_key, 0)
        if client_count <= 1:
            ws_client_counts.pop(state.client_key, None)
        else:
            ws_client_counts[state.client_key] = client_count - 1

        sender_task = state.sender_task
        if sender_task is not asyncio.current_task() and not sender_task.done():
            sender_task.cancel()
            try:
                await sender_task
            except asyncio.CancelledError:
                pass

    if close_code is not None and not ws.closed:
        try:
            encoded_message = message.encode("utf-8") if message else b""
            await ws.close(code=close_code, message=encoded_message)
        except Exception:
            pass


async def _prune_closed_dashboard_ws_clients(app: web.Application) -> None:
    for ws in set(app.get("ws_clients", set())):
        if getattr(ws, "closed", False):
            await _close_dashboard_ws_client(app, ws)


async def _dashboard_ws_sender(
    app: web.Application,
    ws: web.WebSocketResponse,
    outbound_queue: asyncio.Queue[str],
) -> None:
    try:
        while True:
            message = await outbound_queue.get()
            await ws.send_str(message)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("Dashboard WS sender closed")
        await _close_dashboard_ws_client(
            app,
            ws,
            close_code=web.WSCloseCode.GOING_AWAY,
            message="send failed",
        )


def _queue_dashboard_ws_message(
    app: web.Application,
    ws: web.WebSocketResponse,
    message: str,
) -> bool:
    state: _DashboardWsClientState | None = app.get("ws_client_states", {}).get(ws)
    if state is None:
        return False

    try:
        state.outbound_queue.put_nowait(message)
        return True
    except asyncio.QueueFull:
        logger.warning("Disconnecting dashboard WS client with full queue")
        asyncio.create_task(
            _close_dashboard_ws_client(
                app,
                ws,
                close_code=web.WSCloseCode.TRY_AGAIN_LATER,
                message="client backlog exceeded",
            )
        )
        return False


async def _broadcast(app: web.Application, message: str) -> None:
    """Send a message to all connected browser WS clients."""
    for ws in set(app["ws_clients"]):
        _queue_dashboard_ws_message(app, ws, message)


async def _broadcast_status(app: web.Application, status: str) -> None:
    """Publish the upstream event connection status to browsers."""
    app[_NODE_FEED].status = status
    await _broadcast(app, _node_status_message(status))


def _node_status_message(status: str) -> str:
    return json.dumps({"type": "node_status", "status": status})


# ── WebSocket: browser handler ─────────────────────────────────


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    await _prune_closed_dashboard_ws_clients(request.app)

    if len(request.app["ws_clients"]) >= request.app["max_ws_clients"]:
        raise web.HTTPServiceUnavailable(text="dashboard websocket client limit reached")

    client_key = _dashboard_client_key(request)
    client_count = request.app["ws_client_counts"].get(client_key, 0)
    if client_count >= request.app["max_ws_clients_per_client"]:
        raise web.HTTPServiceUnavailable(text="dashboard websocket client limit reached for client")

    ws = web.WebSocketResponse(
        heartbeat=25.0,
        max_msg_size=request.app["max_ws_message_bytes"],
    )
    await ws.prepare(request)

    subs: SubscriptionManager = request.app["subscriptions"]
    request.app["ws_clients"].add(ws)
    subs.add_client(ws)
    request.app["ws_client_counts"][client_key] = client_count + 1
    state = _DashboardWsClientState(
        outbound_queue=asyncio.Queue(maxsize=request.app["max_ws_outbound_queue"]),
        sender_task=None,
        client_key=client_key,
    )
    state.sender_task = asyncio.create_task(
        _dashboard_ws_sender(request.app, ws, state.outbound_queue)
    )
    request.app["ws_client_states"][ws] = state
    _queue_dashboard_ws_message(
        request.app, ws, _node_status_message(request.app[_NODE_FEED].status)
    )
    logger.debug(f"Browser WS connected ({len(request.app['ws_clients'])} total)")

    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    if "action" in data:
                        response = subs.handle_message(ws, data)
                        if not _queue_dashboard_ws_message(request.app, ws, json.dumps(response)):
                            break
                except json.JSONDecodeError:
                    if not _queue_dashboard_ws_message(
                        request.app,
                        ws,
                        json.dumps({"status": "error", "message": "invalid JSON"}),
                    ):
                        break
                except Exception as exc:
                    if not _queue_dashboard_ws_message(
                        request.app,
                        ws,
                        json.dumps({"status": "error", "message": str(exc)}),
                    ):
                        break
            elif msg.type == aiohttp.WSMsgType.ERROR:
                break
    finally:
        await _close_dashboard_ws_client(request.app, ws)
        logger.debug(f"Browser WS disconnected ({len(request.app['ws_clients'])} total)")

    return ws


# ── route handlers ──────────────────────────────────────────────


async def handle_index(request: web.Request) -> web.Response:
    return web.FileResponse(
        STATIC_DIR / "index.html",
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


async def handle_favicon(request: web.Request) -> web.Response:
    return web.FileResponse(
        STATIC_DIR / "favicon.png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def handle_status(request: web.Request) -> web.Response:
    return await _proxy(
        request.app["session"],
        await _request_rpc_url(request),
        "status",
    )


async def handle_config(request: web.Request) -> web.Response:
    return web.json_response({"default_rpc_url": request.app["rpc_url"]})


async def handle_net_info(request: web.Request) -> web.Response:
    return await _proxy(
        request.app["session"],
        await _request_rpc_url(request),
        "net_info",
    )


async def handle_validators(request: web.Request) -> web.Response:
    return await _proxy(
        request.app["session"],
        await _request_rpc_url(request),
        "validators",
    )


async def handle_validator_dashboard(request: web.Request) -> web.Response:
    session = request.app["session"]
    rpc = await _request_rpc_url(request)
    try:
        votes_cursor = numeric_cursor(request.query.get("open_votes_cursor"))
        unbonds_cursor = numeric_cursor(request.query.get("pending_unbonds_cursor"))
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc

    try:
        status = await _raw_rpc(session, rpc, "status")
        local_account = await _local_validator_member(status, session, rpc)

        (
            policy,
            active_validators,
            pending_candidates,
            (open_votes, votes_next),
        ) = await asyncio.gather(
            _abci_query(session, rpc, "validators_policy"),
            _abci_query(session, rpc, "validators_active"),
            _abci_query(session, rpc, "validators_candidates"),
            _query_cursor_page(
                session,
                rpc,
                "validators_open_votes_page",
                limit=25,
                cursor=votes_cursor,
                descending=True,
            ),
        )

        local_validator = None
        local_pending_unbonds = []
        unbonds_next = None
        if local_account:
            local_validator, (local_pending_unbonds, unbonds_next) = await asyncio.gather(
                _abci_query(
                    session,
                    rpc,
                    f"validators_validator/{local_account}",
                ),
                _query_cursor_page(
                    session,
                    rpc,
                    f"validators_pending_unbonds_page/{local_account}",
                    limit=100,
                    cursor=unbonds_cursor,
                    items_key="unbonds",
                ),
            )

        return web.json_response(
            {
                "local_account": local_account,
                "policy": policy if isinstance(policy, dict) else None,
                "active_validators": (
                    active_validators if isinstance(active_validators, list) else []
                ),
                "pending_candidates": (
                    pending_candidates if isinstance(pending_candidates, list) else []
                ),
                "open_votes": open_votes,
                "open_votes_next_cursor": votes_next,
                "local_validator": (local_validator if isinstance(local_validator, dict) else None),
                "local_pending_unbonds": local_pending_unbonds,
                "local_pending_unbonds_next_cursor": unbonds_next,
            }
        )
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def handle_consensus(request: web.Request) -> web.Response:
    return await _proxy(
        request.app["session"],
        await _request_rpc_url(request),
        "consensus_state",
    )


async def handle_blockchain(request: web.Request) -> web.Response:
    params = {}
    if "min_height" in request.query:
        params["minHeight"] = request.query["min_height"]
    if "max_height" in request.query:
        params["maxHeight"] = request.query["max_height"]
    return await _proxy(
        request.app["session"],
        await _request_rpc_url(request),
        "blockchain",
        params or None,
    )


async def handle_block(request: web.Request) -> web.Response:
    height = request.match_info["height"]
    session = request.app["session"]
    rpc = await _request_rpc_url(request)

    try:
        result = await _raw_rpc(session, rpc, "block", {"height": height})
        block = result.get("block", {})
        chain_id = (block.get("header") or {}).get("chain_id")
        txs_raw = (block.get("data") or {}).get("txs") or []

        decoded_txs = [_decode_block_tx_entry(raw_tx, chain_id) for raw_tx in txs_raw]

        result["decoded_txs"] = decoded_txs
        return web.json_response(result)
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def handle_block_results(
    request: web.Request,
) -> web.Response:
    height = request.match_info["height"]
    session = request.app["session"]
    rpc = await _request_rpc_url(request)

    try:
        result = await _raw_rpc(session, rpc, "block_results", {"height": height})
        root = _execution_root_hex(result.get("app_hash"))
        if root is not None:
            result["app_hash_hex"] = root
        for tx_res in result.get("txs_results") or []:
            if tx_res.get("data"):
                decoded = _decode_abci_value(tx_res["data"])
                if decoded is not None:
                    tx_res["data_decoded"] = decoded
        return web.json_response(result)
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


def _execution_root_hex(encoded: object) -> str | None:
    if not isinstance(encoded, str):
        return None
    try:
        root = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    return root.hex().upper() if len(root) == 32 else None


async def _rpc_chain_id(session: aiohttp.ClientSession, rpc: str) -> str | None:
    try:
        status = await _raw_rpc(session, rpc, "status")
        chain_id = status["node_info"]["network"]
        return chain_id if isinstance(chain_id, str) else None
    except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, KeyError):
        return None


async def _decode_rpc_tx(session: aiohttp.ClientSession, rpc: str, encoded: str) -> dict | None:
    raw = _raw_tx_bytes(encoded)
    if raw is None:
        return None
    chain_id = await _rpc_chain_id(session, rpc) if raw.startswith(COMPACT_PREFIX) else None
    return _decode_tx_bytes(raw, chain_id)


async def handle_tx(request: web.Request) -> web.Response:
    tx_hash = request.match_info["hash"]
    if not tx_hash.startswith("0x"):
        tx_hash = f"0x{tx_hash}"
    session = request.app["session"]
    rpc = await _request_rpc_url(request)

    try:
        result = await _raw_rpc(session, rpc, "tx", {"hash": tx_hash})

        if result.get("tx"):
            decoded = await _decode_rpc_tx(session, rpc, result["tx"])
            if decoded:
                result["tx_decoded"] = decoded

        tx_result = result.get("tx_result", {})
        if tx_result.get("data"):
            decoded = _decode_abci_value(tx_result["data"])
            if decoded is not None:
                tx_result["data_decoded"] = decoded

        return web.json_response(result)
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def handle_unconfirmed(
    request: web.Request,
) -> web.Response:
    return await _proxy(
        request.app["session"],
        await _request_rpc_url(request),
        "unconfirmed_txs",
    )


async def handle_contract(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    session = request.app["session"]
    rpc = await _request_rpc_url(request)

    try:
        source = await _abci_query(session, rpc, f"contract_source/{name}")
        methods = await _abci_query(session, rpc, f"contract_methods/{name}")
        variables = await _abci_query(session, rpc, f"contract_vars/{name}")
        metadata = await _abci_query(session, rpc, f"contract_info/{name}")
        summary = await _indexed_abci_query(session, rpc, f"contract_summary/{name}")

        return web.json_response(
            {
                "name": name,
                "source": source,
                "has_original_source": source is not None,
                "metadata": metadata or {},
                "summary": summary,
                "methods": (
                    methods.get("methods", methods) if isinstance(methods, dict) else methods
                ),
                "variables": variables,
            }
        )
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def handle_address(request: web.Request) -> web.Response:
    address = request.match_info["address"]
    session = request.app["session"]
    rpc = await _request_rpc_url(request)
    limit = min(_request_int(request, "limit", 50), 500)
    offset = _request_int(request, "offset", 0)

    try:
        transactions = await _indexed_abci_query(
            session,
            rpc,
            f"txs_by_sender/{address}/limit={limit}/offset={offset}",
        )
        rewards = await _indexed_abci_query(session, rpc, f"developer_rewards/{address}")
        available = isinstance(transactions, list)

        return web.json_response(
            {
                "address": address,
                "available": available,
                "transactions": transactions if available else [],
                "limit": limit,
                "offset": offset,
                "has_more": bool(available and len(transactions) >= limit and limit > 0),
                "developer_rewards": rewards if isinstance(rewards, dict) else None,
            }
        )
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def handle_addresses(request: web.Request) -> web.Response:
    session = request.app["session"]
    rpc = await _request_rpc_url(request)
    limit = min(_request_int(request, "limit", 50), 500)
    offset = _request_int(request, "offset", 0)

    try:
        payload = await _indexed_abci_query(
            session,
            rpc,
            f"addresses/limit={limit}/offset={offset}",
        )
        if not isinstance(payload, dict):
            return web.json_response(
                {
                    "available": False,
                    "items": [],
                    "limit": limit,
                    "offset": offset,
                    "has_more": False,
                }
            )

        items = payload.get("items", [])
        return web.json_response(
            {
                "available": bool(payload.get("available", True)),
                "items": items,
                "limit": limit,
                "offset": offset,
                "has_more": len(items) >= limit and limit > 0,
            }
        )
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def handle_contracts(request: web.Request) -> web.Response:
    session = request.app["session"]
    rpc = await _request_rpc_url(request)
    limit = max(1, min(_request_int(request, "limit", 100), 100))
    try:
        after = namespace_cursor(request.query.get("after"))
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    if _request_int(request, "offset", 0):
        raise web.HTTPBadRequest(text="Use the returned after cursor to continue contract pages.")

    try:
        items, following = await _query_cursor_page(
            session,
            rpc,
            "contracts_page",
            limit=limit,
            cursor=after,
            next_key="next_after",
            cursor_key="after",
            parse_cursor=namespace_cursor,
        )
        return web.json_response(
            {
                "items": items,
                "next_after": following,
                "limit": limit,
                "sort": "name",
                "order": "asc",
            }
        )
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def handle_recent_events(request: web.Request) -> web.Response:
    session = request.app["session"]
    rpc = await _request_rpc_url(request)
    limit = min(_request_int(request, "limit", 50), 500)
    offset = _request_int(request, "offset", 0)

    try:
        payload = await _indexed_abci_query(
            session,
            rpc,
            f"recent_events/limit={limit}/offset={offset}",
        )
        if not isinstance(payload, dict):
            payload = {
                "available": False,
                "items": [],
                "limit": limit,
                "offset": offset,
            }
        return web.json_response(payload)
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def handle_abci_query(
    request: web.Request,
) -> web.Response:
    query_path = request.match_info["path"]
    session = request.app["session"]
    rpc = await _request_rpc_url(request)

    try:
        result = await _raw_rpc(
            session,
            rpc,
            "abci_query",
            {"path": f'"/{query_path}"'},
        )

        response = result.get("response", {})
        value = response.get("value")
        info = response.get("info")
        if value == "AA==" and not info:
            response["value"] = None
        elif isinstance(value, str):
            decoded = _decode_abci_value(value, info=info)
            if decoded is not None:
                response["value"] = decoded

        if response.get("key"):
            try:
                response["key"] = _decode_b64(response["key"])
            except Exception:
                pass

        return web.json_response(result)
    except aiohttp.ClientError as exc:
        return web.json_response(
            {"error": f"Node RPC unavailable: {exc}"},
            status=502,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)


async def handle_monitoring(request: web.Request) -> web.Response:
    session = request.app["session"]
    rpc = await _request_rpc_url(request)

    async def fetch_decoded_query(path: str) -> dict:
        result = await _raw_rpc(
            session,
            rpc,
            "abci_query",
            {"path": f'"/{path}"'},
        )
        response = result.get("response", {})
        decoded = None
        if response.get("value"):
            decoded = _decode_abci_value(response["value"])
        return {"code": response.get("code"), "value": decoded}

    async def fetch_perf() -> dict:
        try:
            perf_query = await fetch_decoded_query("perf_status")
            if perf_query["code"] != 0 or perf_query["value"] is None:
                return {"enabled": False}
            snapshot = perf_query["value"]
            return {
                "enabled": bool(snapshot.get("enabled", False)),
                "snapshot": snapshot,
            }
        except Exception as exc:
            return {"enabled": False, "error": str(exc)}

    async def fetch_bds() -> dict:
        try:
            bds_query = await fetch_decoded_query("bds_status")
            if bds_query["code"] != 0 or not isinstance(bds_query["value"], dict):
                return {"enabled": False}
            return {"enabled": True, "status": bds_query["value"]}
        except Exception:
            return {"enabled": False}

    async def fetch_unconfirmed() -> dict:
        try:
            return await _raw_rpc(session, rpc, "unconfirmed_txs")
        except Exception as exc:
            return {"error": str(exc)}

    perf, bds, unconfirmed = await asyncio.gather(
        fetch_perf(),
        fetch_bds(),
        fetch_unconfirmed(),
    )
    return web.json_response(
        {
            "perf": perf,
            "bds": bds,
            "unconfirmed_txs": unconfirmed,
        }
    )


# ── app lifecycle ───────────────────────────────────────────────


async def _on_startup(app: web.Application) -> None:
    app["session"] = aiohttp.ClientSession()
    app["ws_clients"] = set()
    app["ws_client_counts"] = {}
    app["ws_client_states"] = {}
    app["subscriptions"] = SubscriptionManager(
        max_state_subscriptions_per_client=app["max_state_subscriptions_per_client"],
        max_event_subscriptions_per_client=app["max_event_subscriptions_per_client"],
    )
    app[_NODE_FEED] = _NodeFeedState()
    app["_subscriber_task"] = asyncio.create_task(_node_event_subscriber(app))


async def _on_cleanup(app: web.Application) -> None:
    task = app.get("_subscriber_task")
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    for ws in set(app.get("ws_clients", set())):
        await _close_dashboard_ws_client(
            app,
            ws,
            close_code=web.WSCloseCode.GOING_AWAY,
            message="dashboard shutdown",
        )

    await app["session"].close()


def create_app(
    cometbft_rpc_url: str = "http://127.0.0.1:26657",
    *,
    max_ws_clients: int = DEFAULT_MAX_WS_CLIENTS,
    max_ws_clients_per_client: int = DEFAULT_MAX_WS_CLIENTS_PER_CLIENT,
    max_state_subscriptions_per_client: int = DEFAULT_MAX_STATE_SUBSCRIPTIONS_PER_CLIENT,
    max_event_subscriptions_per_client: int = DEFAULT_MAX_EVENT_SUBSCRIPTIONS_PER_CLIENT,
    max_ws_message_bytes: int = DEFAULT_MAX_WS_MESSAGE_BYTES,
    max_ws_outbound_queue: int = DEFAULT_MAX_WS_OUTBOUND_QUEUE,
    rest_rate_limit_per_second: float = DEFAULT_REST_RATE_LIMIT_PER_SECOND,
    rest_rate_limit_burst: int = DEFAULT_REST_RATE_LIMIT_BURST,
    expensive_rest_rate_limit_per_second: float = (DEFAULT_EXPENSIVE_REST_RATE_LIMIT_PER_SECOND),
    expensive_rest_rate_limit_burst: int = (DEFAULT_EXPENSIVE_REST_RATE_LIMIT_BURST),
    max_rest_concurrency: int = DEFAULT_MAX_REST_CONCURRENCY,
    rate_limit_max_keys: int = DEFAULT_RATE_LIMIT_MAX_KEYS,
) -> web.Application:
    normalized_rpc_url = normalize_rpc_url(cometbft_rpc_url)
    app = web.Application(middlewares=[dashboard_security_middleware])
    app["rpc_url"] = normalized_rpc_url
    app["ws_url"] = _build_ws_url(normalized_rpc_url)
    app["max_ws_clients"] = _normalized_positive_int(max_ws_clients)
    app["max_ws_clients_per_client"] = _normalized_positive_int(max_ws_clients_per_client)
    app["max_state_subscriptions_per_client"] = _normalized_positive_int(
        max_state_subscriptions_per_client
    )
    app["max_event_subscriptions_per_client"] = _normalized_positive_int(
        max_event_subscriptions_per_client
    )
    app["max_ws_message_bytes"] = _normalized_positive_int(
        max_ws_message_bytes,
        minimum=1024,
    )
    app["max_ws_outbound_queue"] = _normalized_positive_int(max_ws_outbound_queue)
    app["rate_limiter"] = DashboardRateLimiter(
        rest_rate_limit_per_second=rest_rate_limit_per_second,
        rest_rate_limit_burst=rest_rate_limit_burst,
        expensive_rest_rate_limit_per_second=(expensive_rest_rate_limit_per_second),
        expensive_rest_rate_limit_burst=expensive_rest_rate_limit_burst,
        max_keys=rate_limit_max_keys,
    )
    app["rest_concurrency_limiter"] = DashboardConcurrencyLimiter(max_rest_concurrency)

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    app.router.add_get("/", handle_index)
    app.router.add_get("/favicon.png", handle_favicon)
    app.router.add_get("/explorer", handle_index)
    app.router.add_get("/explorer/{_path:.+}", handle_index)
    app.router.add_get("/ws", handle_ws)
    app.router.add_get("/api/config", handle_config)
    app.router.add_get("/api/status", handle_status)
    app.router.add_get("/api/net_info", handle_net_info)
    app.router.add_get("/api/validators", handle_validators)
    app.router.add_get("/api/validator_dashboard", handle_validator_dashboard)
    app.router.add_get("/api/consensus", handle_consensus)
    app.router.add_get("/api/blockchain", handle_blockchain)
    app.router.add_get("/api/block/{height}", handle_block)
    app.router.add_get("/api/block_results/{height}", handle_block_results)
    app.router.add_get("/api/tx/{hash}", handle_tx)
    app.router.add_get("/api/unconfirmed_txs", handle_unconfirmed)
    app.router.add_get("/api/monitoring", handle_monitoring)
    app.router.add_get("/api/contract/{name}", handle_contract)
    app.router.add_get("/api/address/{address}", handle_address)
    app.router.add_get("/api/addresses", handle_addresses)
    app.router.add_get("/api/contracts", handle_contracts)
    app.router.add_get("/api/recent_events", handle_recent_events)
    app.router.add_get("/api/abci_query/{path:.+}", handle_abci_query)

    return app


def _dashboard_listen_url(host: str, port: int) -> str:
    return f"http://{format_url_netloc(host, port)}"


async def start_dashboard(
    host: str = "127.0.0.1",
    port: int = 8080,
    cometbft_rpc_url: str = "http://127.0.0.1:26657",
    *,
    max_ws_clients: int = DEFAULT_MAX_WS_CLIENTS,
    max_ws_clients_per_client: int = DEFAULT_MAX_WS_CLIENTS_PER_CLIENT,
    max_state_subscriptions_per_client: int = DEFAULT_MAX_STATE_SUBSCRIPTIONS_PER_CLIENT,
    max_event_subscriptions_per_client: int = DEFAULT_MAX_EVENT_SUBSCRIPTIONS_PER_CLIENT,
    max_ws_message_bytes: int = DEFAULT_MAX_WS_MESSAGE_BYTES,
    max_ws_outbound_queue: int = DEFAULT_MAX_WS_OUTBOUND_QUEUE,
    rest_rate_limit_per_second: float = DEFAULT_REST_RATE_LIMIT_PER_SECOND,
    rest_rate_limit_burst: int = DEFAULT_REST_RATE_LIMIT_BURST,
    expensive_rest_rate_limit_per_second: float = (DEFAULT_EXPENSIVE_REST_RATE_LIMIT_PER_SECOND),
    expensive_rest_rate_limit_burst: int = (DEFAULT_EXPENSIVE_REST_RATE_LIMIT_BURST),
    max_rest_concurrency: int = DEFAULT_MAX_REST_CONCURRENCY,
    rate_limit_max_keys: int = DEFAULT_RATE_LIMIT_MAX_KEYS,
) -> web.AppRunner:
    app = create_app(
        cometbft_rpc_url,
        max_ws_clients=max_ws_clients,
        max_ws_clients_per_client=max_ws_clients_per_client,
        max_state_subscriptions_per_client=max_state_subscriptions_per_client,
        max_event_subscriptions_per_client=max_event_subscriptions_per_client,
        max_ws_message_bytes=max_ws_message_bytes,
        max_ws_outbound_queue=max_ws_outbound_queue,
        rest_rate_limit_per_second=rest_rate_limit_per_second,
        rest_rate_limit_burst=rest_rate_limit_burst,
        expensive_rest_rate_limit_per_second=(expensive_rest_rate_limit_per_second),
        expensive_rest_rate_limit_burst=expensive_rest_rate_limit_burst,
        max_rest_concurrency=max_rest_concurrency,
        rate_limit_max_keys=rate_limit_max_keys,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    logger.info(f"Dashboard running on {_dashboard_listen_url(host, port)}")
    return runner

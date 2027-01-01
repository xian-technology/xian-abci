import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientError, web
from aiohttp.test_utils import TestClient, TestServer
from google.protobuf.json_format import MessageToDict
from nacl.signing import SigningKey
from xian_accounts import hybrid

from abci.malachite.v1.types_pb2 import Event, EventAttribute, ExecTxResult
from xian.dashboard import cli
from xian.dashboard.app import (
    DashboardConcurrencyLimiter,
    DashboardRateLimiter,
    SubscriptionManager,
    _decode_block_tx_entry,
    _handle_node_event,
    _prune_closed_dashboard_ws_clients,
    _request_rpc_url,
    _resolved_rpc_url_variants,
    create_app,
    dashboard_security_middleware,
    handle_abci_query,
    handle_address,
    handle_addresses,
    handle_block,
    handle_block_results,
    handle_contract,
    handle_index,
    handle_monitoring,
    handle_recent_events,
    handle_tx,
    handle_validator_dashboard,
    handle_validators,
    handle_ws,
    normalize_rpc_url,
)
from xian.utils.encoding import canonical_json_text


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def dashboard_request(
    path: str,
    *,
    remote: str = "203.0.113.10",
    app: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        path=path,
        remote=remote,
        transport=None,
        app=app if app is not None else {},
    )


class DashboardTests(unittest.TestCase):
    def test_receipt_state_filters_share_the_legacy_limit_and_can_be_removed(self) -> None:
        manager = SubscriptionManager(max_state_subscriptions_per_client=2)
        client = object()
        manager.add_client(client)
        legacy = {"type": "state", "key": "con.token.*"}
        exact = {"type": "state_v2", "key": "con_token.rows:[]?*"}
        prefix = {"type": "state_v2", "key": "con_token.rows:", "match": "prefix"}

        def send(action, **data):
            return manager.handle_message(client, {"action": action, **data})

        self.assertEqual(send("subscribe", **legacy)["status"], "ok")
        self.assertEqual(send("subscribe", **exact)["status"], "ok")
        self.assertEqual(send("subscribe", **exact)["status"], "ok")
        self.assertEqual(send("subscribe", **prefix)["status"], "error")
        self.assertEqual(send("list")["state_v2"], [{"key": exact["key"], "match": "exact"}])
        self.assertEqual(send("unsubscribe", **legacy)["status"], "ok")
        self.assertEqual(send("subscribe", **prefix)["status"], "ok")
        self.assertEqual(send("unsubscribe", **prefix)["status"], "ok")
        self.assertEqual(send("list")["state_v2"], [{"key": exact["key"], "match": "exact"}])
        self.assertEqual(send("unsubscribe_all")["status"], "ok")
        self.assertEqual(
            send("list"), {"status": "ok", "action": "list", "state": [], "events": []}
        )
        self.assertEqual(send("subscribe", **(exact | {"key": []}))["status"], "error")
        self.assertEqual(send("subscribe", **(exact | {"match": "glob"}))["status"], "error")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard render tests")
    def test_transaction_reward_rendering(self) -> None:
        result = subprocess.run(
            ["node", "--test", str(Path(__file__).with_name("dashboard_rewards.test.cjs"))],
            capture_output=True,
            text=True,
            timeout=15,
            env=os.environ | {"LC_ALL": "de_DE.UTF-8"},  # The numbers stay English.
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_normalize_rpc_url_accepts_http_and_laddr(self) -> None:
        self.assertEqual(
            normalize_rpc_url("http://127.0.0.1:26657/"),
            "http://127.0.0.1:26657",
        )
        self.assertEqual(
            normalize_rpc_url("tcp://127.0.0.1:26657"),
            "http://127.0.0.1:26657",
        )
        self.assertEqual(
            normalize_rpc_url("tcp://::1:26657"),
            "http://[::1]:26657",
        )
        self.assertEqual(
            normalize_rpc_url("http://::1:8080"),
            "http://[::1]:8080",
        )

    def test_subscription_manager_matches_state_and_event_filters(self) -> None:
        manager = SubscriptionManager()
        state_client = object()
        event_client = object()
        wildcard_client = object()

        manager.add_client(state_client)
        manager.add_client(event_client)
        manager.add_client(wildcard_client)

        manager.handle_message(
            state_client,
            {
                "action": "subscribe",
                "type": "state",
                "key": "currency.balances:*",
            },
        )
        manager.handle_message(
            event_client,
            {
                "action": "subscribe",
                "type": "event",
                "contract": "currency",
                "event": "Transfer",
            },
        )
        manager.handle_message(
            wildcard_client,
            {
                "action": "subscribe",
                "type": "event",
                "contract": "*",
            },
        )

        self.assertEqual(
            manager.match_state("currency.balances:alice"),
            [state_client],
        )
        self.assertEqual(
            set(manager.match_event("currency", "Transfer")),
            {event_client, wildcard_client},
        )

    def test_subscription_manager_enforces_per_client_limits(self) -> None:
        manager = SubscriptionManager(
            max_state_subscriptions_per_client=1,
            max_event_subscriptions_per_client=1,
        )
        client = object()
        manager.add_client(client)

        first_state = manager.handle_message(
            client,
            {
                "action": "subscribe",
                "type": "state",
                "key": "currency.balances:*",
            },
        )
        second_state = manager.handle_message(
            client,
            {
                "action": "subscribe",
                "type": "state",
                "key": "currency.balances:bob",
            },
        )
        first_event = manager.handle_message(
            client,
            {
                "action": "subscribe",
                "type": "event",
                "contract": "currency",
            },
        )
        second_event = manager.handle_message(
            client,
            {
                "action": "subscribe",
                "type": "event",
                "contract": "rewards",
            },
        )

        self.assertEqual(first_state["status"], "ok")
        self.assertEqual(second_state["status"], "error")
        self.assertIn("limit reached", second_state["message"])
        self.assertEqual(first_event["status"], "ok")
        self.assertEqual(second_event["status"], "error")
        self.assertIn("limit reached", second_event["message"])

    def test_dashboard_rate_limiter_limits_default_api_by_client(self) -> None:
        clock = FakeClock()
        limiter = DashboardRateLimiter(
            rest_rate_limit_per_second=1,
            rest_rate_limit_burst=1,
            clock=clock,
        )
        request = dashboard_request("/api/status")

        self.assertIsNone(limiter.check(request))
        limited = limiter.check(request)

        self.assertIsNotNone(limited)
        self.assertEqual(limited.status, 429)
        self.assertEqual(limited.headers["Retry-After"], "1")
        self.assertEqual(
            json.loads(limited.text)["error"],
            "dashboard rate limit exceeded",
        )
        self.assertIsNone(limiter.check(dashboard_request("/api/status", remote="203.0.113.11")))

        clock.advance(1.0)
        self.assertIsNone(limiter.check(request))

    def test_dashboard_rate_limiter_shares_expensive_route_bucket(self) -> None:
        clock = FakeClock()
        limiter = DashboardRateLimiter(
            rest_rate_limit_per_second=100,
            rest_rate_limit_burst=100,
            expensive_rest_rate_limit_per_second=1,
            expensive_rest_rate_limit_burst=1,
            clock=clock,
        )

        self.assertIsNone(limiter.check(dashboard_request("/api/contracts")))
        limited = limiter.check(dashboard_request("/api/abci_query/foo"))

        self.assertIsNotNone(limited)
        self.assertEqual(limited.status, 429)
        self.assertIsNone(limiter.check(dashboard_request("/api/config")))

    def test_dashboard_rate_limiter_ignores_static_routes(self) -> None:
        limiter = DashboardRateLimiter(
            rest_rate_limit_per_second=1,
            rest_rate_limit_burst=1,
        )

        self.assertIsNone(limiter.check(dashboard_request("/")))
        self.assertEqual(limiter.bucket_count, 0)

    def test_dashboard_rate_limiter_prunes_stale_keys(self) -> None:
        clock = FakeClock()
        limiter = DashboardRateLimiter(
            rest_rate_limit_per_second=1,
            rest_rate_limit_burst=1,
            max_keys=2,
            clock=clock,
        )

        self.assertIsNone(limiter.check(dashboard_request("/api/status", remote="203.0.113.1")))
        self.assertIsNone(limiter.check(dashboard_request("/api/status", remote="203.0.113.2")))
        self.assertEqual(limiter.bucket_count, 2)

        clock.advance(3601)
        self.assertIsNone(limiter.check(dashboard_request("/api/status", remote="203.0.113.3")))
        self.assertEqual(limiter.bucket_count, 1)

    def test_dashboard_concurrency_limiter_rejects_above_limit(self) -> None:
        limiter = DashboardConcurrencyLimiter(1)

        self.assertTrue(limiter.try_acquire())
        self.assertFalse(limiter.try_acquire())
        limiter.release()
        self.assertTrue(limiter.try_acquire())

    def test_create_app_installs_security_controls(self) -> None:
        app = create_app(
            "http://127.0.0.1:26657",
            max_ws_clients_per_client=6,
            max_rest_concurrency=7,
            rest_rate_limit_per_second=11,
            rest_rate_limit_burst=12,
            expensive_rest_rate_limit_per_second=3,
            expensive_rest_rate_limit_burst=4,
            rate_limit_max_keys=5,
        )

        self.assertIn(dashboard_security_middleware, app.middlewares)
        self.assertEqual(app["max_ws_clients_per_client"], 6)
        self.assertIsInstance(app["rate_limiter"], DashboardRateLimiter)
        self.assertIsInstance(
            app["rest_concurrency_limiter"],
            DashboardConcurrencyLimiter,
        )
        self.assertEqual(app["rest_concurrency_limiter"].limit, 7)

    def test_create_app_routes_favicon_png(self) -> None:
        app = create_app("http://127.0.0.1:26657")

        paths = {route.resource.canonical for route in app.router.routes()}

        self.assertIn("/favicon.png", paths)
        self.assertNotIn("/favicon.svg", paths)

    def test_decode_block_tx_entry_attaches_canonical_tx_hash(self) -> None:
        tx = {
            "payload": {
                "sender": "alice",
                "contract": "currency",
                "function": "transfer",
                "kwargs": {"amount": 1},
            },
            "metadata": {"signature": "deadbeef"},
        }
        raw_json = json.dumps(tx, separators=(",", ":")).encode("utf-8")
        raw_hex = raw_json.hex().encode("utf-8")
        raw_b64 = base64.b64encode(raw_hex).decode("utf-8")

        decoded = _decode_block_tx_entry(raw_b64)

        self.assertEqual(decoded["payload"]["contract"], "currency")
        self.assertEqual(
            decoded["tx_hash"],
            hashlib.sha256(base64.b64decode(raw_b64)).hexdigest().upper(),
        )

    def test_decode_block_tx_entry_preserves_undecodable_transactions(self) -> None:
        invalid_base64 = "T0s=!"
        self.assertEqual(_decode_block_tx_entry(invalid_base64), {"raw": invalid_base64})
        for raw in (b"XIAN\x01", b"5b5d", b'{"payload": 1}'.hex().encode()):
            with self.subTest(raw=raw):
                encoded = base64.b64encode(raw).decode()
                self.assertEqual(
                    _decode_block_tx_entry(encoded, "dashboard-local"),
                    {"raw": encoded, "tx_hash": hashlib.sha256(raw).hexdigest().upper()},
                )

    def test_resolved_rpc_url_variants_include_dns_aliases(self) -> None:
        with patch(
            "xian.dashboard.app.socket.getaddrinfo",
            return_value=[(0, 0, 0, "", ("172.20.0.7", 26657))],
        ):
            variants = _resolved_rpc_url_variants("http://node-0:26657")

        self.assertEqual(variants, {"http://172.20.0.7:26657"})

    def test_resolved_rpc_url_variants_bracket_ipv6_dns_aliases(self) -> None:
        with patch(
            "xian.dashboard.app.socket.getaddrinfo",
            return_value=[(0, 0, 0, "", ("2001:db8::7", 26657, 0, 0))],
        ):
            variants = _resolved_rpc_url_variants("http://node-0:26657")

        self.assertEqual(variants, {"http://[2001:db8::7]:26657"})

    def test_cli_main_runs_dashboard_app(self) -> None:
        with (
            patch("xian.dashboard.cli.create_app", return_value=object()) as create_app,
            patch("xian.dashboard.cli.web.run_app") as run_app,
        ):
            exit_code = cli.main(
                [
                    "--rpc-url",
                    "http://127.0.0.1:26657",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "18080",
                    "--max-ws-clients",
                    "24",
                    "--max-ws-clients-per-client",
                    "6",
                    "--max-state-subs-per-client",
                    "10",
                    "--max-event-subs-per-client",
                    "8",
                    "--max-ws-message-bytes",
                    "4096",
                    "--max-ws-outbound-queue",
                    "32",
                    "--rest-rate-limit-per-second",
                    "11.5",
                    "--rest-rate-limit-burst",
                    "12",
                    "--expensive-rest-rate-limit-per-second",
                    "3.5",
                    "--expensive-rest-rate-limit-burst",
                    "4",
                    "--max-rest-concurrency",
                    "5",
                    "--rate-limit-max-keys",
                    "6",
                ]
            )

        self.assertEqual(exit_code, 0)
        create_app.assert_called_once_with(
            "http://127.0.0.1:26657",
            max_ws_clients=24,
            max_ws_clients_per_client=6,
            max_state_subscriptions_per_client=10,
            max_event_subscriptions_per_client=8,
            max_ws_message_bytes=4096,
            max_ws_outbound_queue=32,
            rest_rate_limit_per_second=11.5,
            rest_rate_limit_burst=12,
            expensive_rest_rate_limit_per_second=3.5,
            expensive_rest_rate_limit_burst=4,
            max_rest_concurrency=5,
            rate_limit_max_keys=6,
        )
        run_app.assert_called_once()


class DashboardRouteTests(unittest.IsolatedAsyncioTestCase):
    def node_request(self):
        return SimpleNamespace(query={}, app={"session": object(), "rpc_url": "http://node:26657"})

    async def test_consensus_proxies_native_readiness(self):
        app = create_app("http://node:26657")
        app.on_startup.clear()
        app.on_cleanup.clear()
        app["session"] = object()
        async with TestClient(TestServer(app)) as client:
            with patch("xian.dashboard.app._raw_rpc", return_value={"height": "21"}) as rpc:
                response = await client.get("/api/consensus")
                self.assertEqual(await response.json(), {"height": "21"})
                rpc.assert_awaited_once_with(app["session"], app["rpc_url"], "ready", None)

    async def test_full_validator_set_uses_one_height(self):
        validators = [{"address": str(i), "voting_power": "2"} for i in range(256)]

        async def page(_session, _rpc, path, params):
            self.assertEqual(path, "validators")
            number = params.get("page", 1)
            self.assertEqual(params.get("height"), None if number == 1 else "81")
            size = params["per_page"]
            items = validators[(number - 1) * size : number * size]
            return {
                "validators": items,
                "block_height": "81",
                "total": "256",
                "count": str(len(items)),
            }

        with patch("xian.dashboard.app._raw_rpc", side_effect=page):
            result = json.loads((await handle_validators(self.node_request())).text)
        self.assertEqual(
            result, {"validators": validators, "block_height": "81", "total": "256", "count": "256"}
        )

    async def test_incomplete_validator_sets_are_unavailable(self):
        first = {"validators": [{}] * 100, "total": "101", "block_height": "9"}
        for last in [
            {"error": "pruned"},
            {**first, "validators": []},
            {**first, "validators": [{}], "block_height": "10"},
            {**first, "validators": [{}], "total": "102"},
        ]:
            with (
                self.subTest(last=last),
                patch("xian.dashboard.app._raw_rpc", side_effect=[first, last]),
            ):
                response = await handle_validators(self.node_request())
                self.assertIn("error", json.loads(response.text))

    async def test_monitoring_uses_totals_and_distinguishes_indexer_failure(self):
        bds_log = "Unknown query path: bds_status"

        async def rpc(_session, _rpc, path, params=None):
            if path == "num_unconfirmed_txs":
                return {"total": "45", "total_bytes": "7400"}
            if params["path"] == '"/bds_status"':
                return {"response": {"code": 1, "log": bds_log}}
            return {"response": {"code": 1, "log": "unavailable"}}

        with patch("xian.dashboard.app._raw_rpc", side_effect=rpc):
            result = json.loads((await handle_monitoring(self.node_request())).text)
            self.assertEqual(result["unconfirmed_txs"], {"total": "45", "total_bytes": "7400"})
            self.assertEqual(result["bds"], {"enabled": False})
            self.assertEqual(result["perf"]["enabled"], False)
            self.assertIn("error", result["perf"])
            bds_log = "timeout"
            result = json.loads((await handle_monitoring(self.node_request())).text)
            self.assertIn("error", result["bds"])

    async def test_monitoring_preserves_independent_telemetry(self):
        for perf in ({"enabled": False}, {"enabled": True, "recent_blocks": []}, None):
            with (
                patch("xian.dashboard.app._abci_query", side_effect=[perf, {"height_lag": 5}]),
                patch("xian.dashboard.app._raw_rpc", side_effect=TimeoutError("timeout")),
            ):
                result = json.loads((await handle_monitoring(self.node_request())).text)
            self.assertEqual(result["bds"], {"enabled": True, "status": {"height_lag": 5}})
            self.assertEqual(result["unconfirmed_txs"], {"error": "timeout"})
            if perf is None:
                self.assertIn("error", result["perf"])
            else:
                self.assertEqual(result["perf"], {"enabled": perf["enabled"], "snapshot": perf})

    async def test_validator_count_bounds(self):
        for total in (0, 1, 100, 257):
            with patch(
                "xian.dashboard.app._raw_rpc",
                return_value={"block_height": "9", "validators": [{}] * total, "total": str(total)},
            ) as rpc:
                response = await handle_validators(self.node_request())
                self.assertEqual(response.status, 200 if total in (1, 100) else 502)
                rpc.assert_awaited_once()

    async def test_replica_can_load_policy_without_a_validator(self):
        for info in (None, {"address": "A"}, {"pub_key": {}}, {"pub_key": {"value": "!"}}):
            with (
                patch("xian.dashboard.app._raw_rpc", return_value={"validator_info": info}),
                patch(
                    "xian.dashboard.app._abci_query",
                    side_effect=[{"max_validators": 7}, [], [], {"items": [], "next_cursor": None}],
                ),
            ):
                response = await handle_validator_dashboard(self.node_request())
            payload = json.loads(response.text)
            self.assertEqual(response.status, 200, payload)
            self.assertIsNone(payload["local_account"])
            self.assertEqual(payload["policy"]["max_validators"], 7)

    async def test_abci_query_preserves_typed_strings_and_handles_missing_values(self) -> None:
        request = SimpleNamespace(
            app={"session": object()}, match_info={"path": "get/con_settings.value"}
        )
        cases = [("str", text.encode(), text) for text in ("true", "123", "null", "[]", "", "\0")]
        cases += [("bool", b"True", True), ("bool", b"False", False), ("bool", b"true", True)]
        cases.extend(
            [("", None, None), ("", b"\x00", None), ("dict", b'{"ready":true}', {"ready": True})]
        )
        # A browser rounds numbers with more than about 16 digits.
        exact = "123456789.123456789012345678901234567890"
        cases += [("decimal", exact.encode(), exact), ("decimal", b"5", "5"), ("int", b"-7", -7)]
        cases += [("int", str(n).encode(), n) for n in (2**53 - 1, 1 - 2**53)]
        cases += [("int", str(n).encode(), str(n)) for n in (2**53, -(2**53), 10**60)]
        for info, raw, expected in cases:
            value = None if raw is None else base64.b64encode(raw).decode()
            with (
                self.subTest(info=info, value=value),
                patch("xian.dashboard.app._request_rpc_url", return_value="http://node:26657"),
                patch(
                    "xian.dashboard.app._raw_rpc",
                    return_value={"response": {"code": 0, "info": info, "value": value}},
                ),
            ):
                response = await handle_abci_query(request)
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.text)["response"]["value"], expected)

    async def test_abci_query_sends_every_state_key_as_the_node_reads_it(self):
        for key in ("con_a.names:plain", 'con_a.names:a"b', r"con_a.names:a\b", "con_a.names:ü/é"):
            request = SimpleNamespace(app={"session": object()}, match_info={"path": f"get/{key}"})
            with (
                self.subTest(key=key),
                patch("xian.dashboard.app._request_rpc_url", return_value="http://node:26657"),
                patch("xian.dashboard.app._raw_rpc", return_value={"response": {}}) as rpc,
            ):
                await handle_abci_query(request)
                # The node decodes a quoted path as JSON.
                self.assertEqual(json.loads(rpc.call_args.args[3]["path"]), f"/get/{key}")

    async def test_abci_query_shows_the_key_as_text_and_reports_failures(self):
        request = SimpleNamespace(app={"session": object()}, match_info={"path": "get/con_a.x"})
        key = base64.b64encode(b"con_a.x").decode()
        for answer, status, expected in (
            ({"response": {"key": key}}, 200, {"response": {"key": "con_a.x"}}),
            (RuntimeError("no answer"), 500, {"error": "no answer"}),
            (ClientError("down"), 502, {"error": "Node RPC unavailable: down"}),
        ):
            with (
                self.subTest(status=status),
                patch("xian.dashboard.app._request_rpc_url", return_value="http://node:26657"),
                patch("xian.dashboard.app._raw_rpc", side_effect=[answer]),
            ):
                response = await handle_abci_query(request)
                self.assertEqual(response.status, status)
                self.assertEqual(json.loads(response.text), expected)

    async def test_only_configured_rpc_and_its_dns_aliases_are_allowed(self):
        request = self.node_request()
        request.query["rpc"] = "http://172.20.0.7:26657"
        with patch(
            "xian.dashboard.app.socket.getaddrinfo",
            return_value=[(0, 0, 0, "", ("172.20.0.7", 26657))],
        ):
            self.assertEqual(await _request_rpc_url(request), request.query["rpc"])
            request.query["rpc"] = "http://peer:26657"
            with self.assertRaises(web.HTTPBadRequest):
                await _request_rpc_url(request)

    async def test_block_results_offer_a_hex_execution_root(self) -> None:
        request = SimpleNamespace(app={"session": object()}, match_info={"height": "12"})
        root = bytes(range(32))
        result = {"height": "12", "app_hash": base64.b64encode(root).decode()}
        with (
            patch("xian.dashboard.app._request_rpc_url", return_value="http://node:26657"),
            patch("xian.dashboard.app._raw_rpc", return_value=result),
        ):
            response = await handle_block_results(request)

        decoded = json.loads(response.text)
        self.assertEqual(decoded["app_hash"], result["app_hash"])
        self.assertEqual(decoded["app_hash_hex"], root.hex().upper())

    async def test_block_results_omit_execution_root_when_it_cannot_be_decoded(self) -> None:
        request = SimpleNamespace(app={"session": object()}, match_info={"height": "12"})
        for app_hash in (None, "invalid+", base64.b64encode(bytes(31)).decode()):
            with (
                self.subTest(app_hash=app_hash),
                patch("xian.dashboard.app._request_rpc_url", return_value="http://node:26657"),
                patch(
                    "xian.dashboard.app._raw_rpc",
                    return_value={"height": "12", "app_hash": app_hash},
                ),
            ):
                response = await handle_block_results(request)
                self.assertNotIn("app_hash_hex", json.loads(response.text))

    async def test_browser_joining_live_feed_receives_current_upstream_status(self) -> None:
        allow_handshake = asyncio.Event()
        sockets = []

        async def upstream_socket(request):
            await allow_handshake.wait()
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            sockets.append(socket)
            async for message in socket:
                await socket.send_json({"id": message.json()["id"], "result": {}})
            return socket

        upstream = web.Application()
        upstream.router.add_get("/websocket", upstream_socket)
        async with TestServer(upstream) as node:
            dashboard = create_app(str(node.make_url("/")))
            async with TestClient(TestServer(dashboard)) as client:
                async with client.ws_connect("/ws") as first:
                    allow_handshake.set()
                    for _ in range(2):
                        if (await first.receive_json(timeout=1))["status"] == "online":
                            break
                    else:
                        self.fail("dashboard did not report the active node feed")

                async with client.ws_connect("/ws") as joined:
                    self.assertEqual(
                        await joined.receive_json(timeout=1),
                        {
                            "type": "node_status",
                            "status": "online",
                        },
                    )
                    await sockets[0].close()
                    self.assertEqual(
                        await joined.receive_json(timeout=1),
                        {
                            "type": "node_status",
                            "status": "offline",
                        },
                    )

    async def test_browser_reports_live_only_after_both_subscriptions_are_accepted(self) -> None:
        accept_one = asyncio.Event()
        rejected = asyncio.Event()

        async def upstream_socket(request):
            await accept_one.wait()
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            first = (await socket.receive_json())["id"]
            second = (await socket.receive_json())["id"]
            await socket.send_json({"id": first, "result": {}})
            await socket.send_json({"id": second, "error": {"message": "capacity"}})
            await socket.receive(timeout=1)
            rejected.set()
            return socket

        upstream = web.Application()
        upstream.router.add_get("/websocket", upstream_socket)
        async with TestServer(upstream) as node:
            dashboard = create_app(str(node.make_url("/")))
            async with TestClient(TestServer(dashboard)) as client:
                async with client.ws_connect("/ws") as browser:
                    self.assertEqual((await browser.receive_json(timeout=1))["status"], "offline")
                    accept_one.set()
                    await asyncio.wait_for(rejected.wait(), timeout=1)
                    self.assertEqual((await browser.receive_json(timeout=1))["status"], "offline")

    async def test_a_full_block_reaches_the_browser_over_the_live_feed(self) -> None:
        # The largest block of a chain has 8 MiB of transactions, sent as base64.
        block = {
            "header": {"height": "7", "time": "2026-12-27T00:00:00Z"},
            "data": {"txs": [base64.b64encode(b"x" * 8 * 2**20).decode()]},
        }
        value = {"block_id": {"hash": "AB"}, "block": block}

        async def upstream_socket(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            for _ in range(2):
                await socket.send_json({"id": (await socket.receive_json())["id"], "result": {}})
            data = {"type": "xian/event/NewBlock", "value": value}
            await socket.send_json({"id": 0, "result": {"data": data}})
            await socket.receive()
            return socket

        upstream = web.Application()
        upstream.router.add_get("/websocket", upstream_socket)
        async with TestServer(upstream) as node:
            dashboard = create_app(str(node.make_url("/")))
            async with TestClient(TestServer(dashboard)) as client:
                async with client.ws_connect("/ws") as browser:
                    while (message := await browser.receive_json(timeout=5)).get(
                        "status"
                    ) != "online":
                        pass
                    message = await browser.receive_json(timeout=5)
                    self.assertEqual((message.get("height"), message.get("num_txs")), (7, 1))

    async def test_malformed_filters_of_one_client_do_not_stop_the_others(self) -> None:
        subscriptions = SubscriptionManager()
        hostile, viewer = object(), object()
        subscriptions.add_client(hostile)
        subscriptions.add_client(viewer)
        for client, request in [
            (hostile, {"type": "state"}),
            (hostile, {"type": "state", "key": ""}),
            (hostile, {"type": "state", "key": 5}),
            (hostile, {"type": "state", "key": ["currency.*"]}),
            (hostile, {"type": "event", "contract": 5}),
            (hostile, {"type": "event", "contract": None}),
            (hostile, {"type": "event", "contract": "*", "event": 5}),
            (viewer, {"type": "state", "key": "currency.*"}),
            (viewer, {"type": "event", "contract": "currency"}),
        ]:
            reply = subscriptions.handle_message(client, {"action": "subscribe", **request})
            self.assertEqual(reply["status"], "ok" if client is viewer else "error")
        attribute = {"key": "currency_balances__alice", "value": "1"}
        events = [
            {"type": "StateChange", "attributes": [attribute]},
            {"type": "Transfer", "attributes": [{"key": "contract", "value": "currency"}]},
        ]
        value = {"TxResult": {"result": {"events": events}}}
        with patch("xian.dashboard.app._queue_dashboard_ws_message") as queue:
            await _handle_node_event(
                {"subscriptions": subscriptions},
                {"result": {"data": {"type": "xian/event/Tx", "value": value}}},
            )
        sent = [(call.args[1], json.loads(call.args[2])["type"]) for call in queue.call_args_list]
        self.assertEqual(sent, [(viewer, "state_change"), (viewer, "contract_event")])

    async def test_dashboard_state_v2_uses_exact_receipt_keys_and_values(self) -> None:
        key = "con_token.rows:[]?*"
        other_key = "con_token.rows:other_key"
        tagged_value = {"amount": {"__fixed__": "0.000000000000000000000000000001"}}
        receipt = canonical_json_text(
            {"state": [{"key": key, "value": tagged_value}, {"key": other_key, "value": None}]}
        ).encode()
        result = MessageToDict(
            ExecTxResult(
                data=receipt,
                events=[
                    Event(
                        type="StateChange",
                        attributes=[
                            EventAttribute(key="con_token_rows__other_key", value="legacy")
                        ],
                    )
                ],
            )
        )
        subscriptions = SubscriptionManager()
        exact, prefix, legacy, nonmatch = (object() for _ in range(4))
        for client, request in [
            (exact, {"type": "state_v2", "key": key}),
            (prefix, {"type": "state_v2", "key": "con_token.rows:", "match": "prefix"}),
            (legacy, {"type": "state", "key": "con.token.rows:*"}),
            (nonmatch, {"type": "state_v2", "key": "con_token.rows:*"}),
        ]:
            subscriptions.add_client(client)
            subscriptions.handle_message(client, {"action": "subscribe", **request})
        app = {"subscriptions": subscriptions}

        def event(payload):
            return {
                "result": {
                    "data": {
                        "type": "xian/event/Tx",
                        "value": {"TxResult": {"result": payload}},
                    }
                }
            }

        with patch("xian.dashboard.app._queue_dashboard_ws_message") as queue:
            await _handle_node_event(app, event(result))
            messages = [(call.args[1], json.loads(call.args[2])) for call in queue.call_args_list]
            self.assertCountEqual(
                messages,
                [
                    (
                        legacy,
                        {
                            "type": "state_change",
                            "key": "con.token.rows:other.key",
                            "value": "legacy",
                        },
                    ),
                    (exact, {"type": "state_change_v2", "key": key, "value": tagged_value}),
                    (prefix, {"type": "state_change_v2", "key": key, "value": tagged_value}),
                    (prefix, {"type": "state_change_v2", "key": other_key, "value": None}),
                ],
            )

            queue.reset_mock()
            await _handle_node_event(app, event(result | {"data": "invalid!"}))
            self.assertEqual([call.args[1] for call in queue.call_args_list], [legacy])

    async def test_dashboard_state_v2_reads_committed_fee_writes_on_failure(self) -> None:
        key = "currency.balances:fee_payer"
        receipt = canonical_json_text(
            {"status": 1, "state": [{"key": key, "value": {"__fixed__": "1.25"}}]}
        ).encode()
        result = MessageToDict(ExecTxResult(code=1, data=receipt))
        subscriptions = SubscriptionManager()
        client = object()
        subscriptions.add_client(client)
        subscriptions.handle_message(
            client, {"action": "subscribe", "type": "state_v2", "key": key}
        )
        with patch("xian.dashboard.app._queue_dashboard_ws_message") as queue:
            await _handle_node_event(
                {"subscriptions": subscriptions},
                {
                    "result": {
                        "data": {
                            "type": "xian/event/Tx",
                            "value": {"TxResult": {"result": result}},
                        }
                    }
                },
            )
        self.assertEqual(
            json.loads(queue.call_args.args[2]),
            {
                "type": "state_change_v2",
                "key": key,
                "value": {"__fixed__": "1.25"},
            },
        )

    async def test_dashboard_subscribers_receive_plain_node_event_strings(self) -> None:
        client = object()
        subscriptions = SubscriptionManager()
        subscriptions.add_client(client)
        subscriptions.handle_message(
            client,
            {"action": "subscribe", "type": "state", "key": "currency.balances:alice"},
        )
        subscriptions.handle_message(
            client,
            {"action": "subscribe", "type": "event", "contract": "currency", "event": "Transfer"},
        )
        result = MessageToDict(
            ExecTxResult(
                events=[
                    Event(
                        type="StateChange",
                        attributes=[EventAttribute(key="currency_balances__alice", value="YWJj")],
                    ),
                    Event(
                        type="Transfer",
                        attributes=[
                            EventAttribute(key="contract", value="currency"),
                            EventAttribute(key="dGVz", value="YWJj"),
                        ],
                    ),
                ]
            )
        )
        app = {"subscriptions": subscriptions}
        with patch("xian.dashboard.app._queue_dashboard_ws_message") as queue:
            await _handle_node_event(
                app,
                {
                    "result": {
                        "data": {
                            "type": "xian/event/Tx",
                            "value": {"TxResult": {"result": result}},
                        }
                    }
                },
            )

        messages = [json.loads(call.args[2]) for call in queue.call_args_list]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["key"], "currency.balances:alice")
        self.assertEqual(messages[0]["value"], "YWJj")
        self.assertEqual(messages[1]["event"], "Transfer")
        self.assertEqual(messages[1]["data"], {"dGVz": "YWJj"})

    async def test_explorer_displays_compact_account_transactions(self) -> None:
        def pair():
            signer = SigningKey.generate()
            public, secret = hybrid.backend().generate_keypair()
            return hybrid.PublicKeys(bytes(signer.verify_key), public), (bytes(signer), secret)

        (active, secrets), (recovery, _) = pair(), pair()
        record = hybrid.AccountRecord(0, active, recovery)
        payload = {
            "sender": hybrid.account_address(record),
            "chain_id": "dashboard-local",
            "contract": "currency",
            "function": "transfer",
            "kwargs": {"amount": 2, "to": "bob"},
            "nonce": 1,
            "chi_supplied": 1000,
        }
        message = canonical_json_text(payload).encode()

        def signature(role):
            return hybrid.sign(
                active, 0, message, ed_seed=secrets[0], pq_secret=secrets[1], role=role
            )

        for raw in (
            hybrid.compact_transaction(message, signature("transaction")),
            hybrid.opening_transaction(record, message, signature("opening")),
        ):
            with self.subTest(tag=raw[:5]):
                await self._explorer_displays(raw, payload)

    async def _explorer_displays(self, raw, payload) -> None:
        chain_id = payload["chain_id"]
        encoded = base64.b64encode(raw).decode()
        tx_hash = hashlib.sha256(raw).hexdigest().upper()
        block = {
            "block": {
                "header": {"chain_id": chain_id, "height": "12"},
                "data": {"txs": [encoded]},
            }
        }
        request = SimpleNamespace(
            app={"session": object()},
            match_info={"height": "12", "hash": tx_hash},
        )
        with (
            patch("xian.dashboard.app._request_rpc_url", return_value="http://node:26657"),
            patch(
                "xian.dashboard.app._raw_rpc",
                side_effect=[
                    block,
                    {"tx": encoded},
                    {"node_info": {"network": chain_id}},
                    {"tx": encoded},
                    TimeoutError(),
                ],
            ),
            patch("xian.dashboard.app._broadcast") as broadcast,
        ):
            block_response = await handle_block(request)
            tx_response = await handle_tx(request)
            unavailable_status_response = await handle_tx(request)
            await _handle_node_event(
                request.app,
                {"result": {"data": {"type": "xian/event/NewBlock", "value": block}}},
            )

        entry = json.loads(block_response.text)["decoded_txs"][0]
        self.assertEqual(entry["payload"], payload)
        self.assertEqual(entry["tx_hash"], tx_hash)
        self.assertEqual(json.loads(tx_response.text)["tx_decoded"]["payload"], payload)
        self.assertEqual(json.loads(unavailable_status_response.text), {"tx": encoded})
        broadcast.assert_awaited_once()
        live_entry = json.loads(broadcast.await_args.args[1])["txs"][0]
        self.assertEqual(live_entry["tx_hash"], tx_hash)
        self.assertEqual(live_entry["sender"], payload["sender"])

    async def test_handle_tx_decodes_hex_json_without_a_status_request(self) -> None:
        envelope = {"payload": {"contract": "currency"}, "metadata": {"signature": "test"}}
        encoded = base64.b64encode(json.dumps(envelope).encode().hex().encode()).decode()
        receipt = {"status": 0, "chi_used": 9}
        rpc_data = base64.b64encode(json.dumps(receipt).encode()).decode()
        request = SimpleNamespace(app={"session": object()}, match_info={"hash": "ABCD"})
        with (
            patch("xian.dashboard.app._request_rpc_url", return_value="http://node:26657"),
            patch(
                "xian.dashboard.app._raw_rpc",
                return_value={"tx": encoded, "tx_result": {"data": rpc_data}},
            ) as rpc,
        ):
            response = await handle_tx(request)

        decoded = json.loads(response.text)
        self.assertEqual(decoded["tx_decoded"], envelope)
        self.assertEqual(decoded["tx_result"]["data_decoded"], receipt)
        rpc.assert_awaited_once_with(
            request.app["session"], "http://node:26657", "tx", {"hash": "0xABCD"}
        )

    async def test_handle_index_disables_browser_cache(self) -> None:
        response = await handle_index(dashboard_request("/"))

        self.assertEqual(response.headers["Cache-Control"], "no-store, max-age=0")
        self.assertEqual(response.headers["Pragma"], "no-cache")
        self.assertEqual(response.headers["Expires"], "0")

    async def test_security_middleware_rejects_rate_limited_request(
        self,
    ) -> None:
        clock = FakeClock()
        limiter = DashboardRateLimiter(
            rest_rate_limit_per_second=1,
            rest_rate_limit_burst=1,
            clock=clock,
        )
        request = dashboard_request(
            "/api/status",
            app={"rate_limiter": limiter},
        )
        calls = 0

        async def handler(_request):
            nonlocal calls
            calls += 1
            return web.Response(text="ok")

        allowed = await dashboard_security_middleware(request, handler)
        limited = await dashboard_security_middleware(request, handler)

        self.assertEqual(allowed.status, 200)
        self.assertEqual(limited.status, 429)
        self.assertEqual(calls, 1)

    async def test_security_middleware_rejects_when_rest_concurrency_full(
        self,
    ) -> None:
        concurrency = DashboardConcurrencyLimiter(1)
        self.assertTrue(concurrency.try_acquire())
        request = dashboard_request(
            "/api/status",
            app={
                "rate_limiter": None,
                "rest_concurrency_limiter": concurrency,
            },
        )
        calls = 0

        async def handler(_request):
            nonlocal calls
            calls += 1
            return web.Response(text="ok")

        response = await dashboard_security_middleware(request, handler)

        self.assertEqual(response.status, 503)
        self.assertEqual(response.headers["Retry-After"], "1")
        self.assertEqual(calls, 0)
        concurrency.release()

    async def test_security_middleware_releases_rest_concurrency(
        self,
    ) -> None:
        concurrency = DashboardConcurrencyLimiter(1)
        request = dashboard_request(
            "/api/status",
            app={
                "rate_limiter": None,
                "rest_concurrency_limiter": concurrency,
            },
        )

        async def handler(_request):
            self.assertEqual(concurrency.active, 1)
            return web.Response(text="ok")

        response = await dashboard_security_middleware(request, handler)

        self.assertEqual(response.status, 200)
        self.assertEqual(concurrency.active, 0)
        self.assertTrue(concurrency.try_acquire())

    async def test_security_middleware_does_not_gate_websocket_concurrency(
        self,
    ) -> None:
        concurrency = DashboardConcurrencyLimiter(1)
        self.assertTrue(concurrency.try_acquire())
        request = dashboard_request(
            "/ws",
            app={
                "rate_limiter": None,
                "rest_concurrency_limiter": concurrency,
            },
        )

        async def handler(_request):
            return web.Response(text="ok")

        response = await dashboard_security_middleware(request, handler)

        self.assertEqual(response.status, 200)
        concurrency.release()

    async def test_handle_ws_rejects_connections_when_client_limit_reached(
        self,
    ) -> None:
        request = SimpleNamespace(
            app={
                "ws_clients": {object()},
                "max_ws_clients": 1,
            }
        )

        with self.assertRaises(web.HTTPServiceUnavailable):
            await handle_ws(request)

    async def test_handle_ws_rejects_connections_when_per_client_limit_reached(
        self,
    ) -> None:
        request = dashboard_request(
            "/ws",
            app={
                "ws_clients": set(),
                "ws_client_counts": {"203.0.113.10": 1},
                "max_ws_clients": 10,
                "max_ws_clients_per_client": 1,
            },
        )

        with self.assertRaises(web.HTTPServiceUnavailable):
            await handle_ws(request)

    async def test_prune_closed_dashboard_ws_clients_releases_client_slot(
        self,
    ) -> None:
        class FakeWebSocket:
            def __init__(self, *, closed: bool):
                self.closed = closed

        closed_ws = FakeWebSocket(closed=True)
        open_ws = FakeWebSocket(closed=False)
        sender_task = asyncio.create_task(asyncio.sleep(0))
        await sender_task
        app = {
            "ws_clients": {closed_ws, open_ws},
            "ws_client_counts": {"203.0.113.10": 2},
            "ws_client_states": {
                closed_ws: SimpleNamespace(
                    client_key="203.0.113.10",
                    sender_task=sender_task,
                )
            },
            "subscriptions": SubscriptionManager(),
        }
        app["subscriptions"].add_client(closed_ws)
        app["subscriptions"].add_client(open_ws)

        await _prune_closed_dashboard_ws_clients(app)

        self.assertEqual(app["ws_clients"], {open_ws})
        self.assertEqual(app["ws_client_counts"], {"203.0.113.10": 1})
        self.assertNotIn(closed_ws, app["ws_client_states"])

    async def test_handle_contract_returns_source_only(
        self,
    ) -> None:
        request = SimpleNamespace(
            match_info={"name": "currency"},
            query={},
            app={"session": object(), "rpc_url": "http://127.0.0.1:26657"},
        )

        async def fake_abci_query(_session, _rpc, path):
            responses = {
                "contract_source/currency": "@export\ndef ping():\n    return 'pong'\n",
                "contract_methods/currency": [{"name": "ping"}],
                "contract_vars/currency": {"variables": ["owner"], "hashes": ["balances"]},
                "contract_info/currency": {"developer": "alice"},
                "contract_summary/currency": {"tx_count": 1},
            }
            return responses.get(path)

        with patch(
            "xian.dashboard.app._abci_query",
            side_effect=fake_abci_query,
        ):
            response = await handle_contract(request)

        payload = json.loads(response.text)
        self.assertEqual(
            payload["source"],
            "@export\ndef ping():\n    return 'pong'\n",
        )
        self.assertNotIn("runtime_code", payload)
        self.assertNotIn("code", payload)
        self.assertTrue(payload["has_original_source"])
        self.assertEqual(payload["variables"], {"variables": ["owner"], "hashes": ["balances"]})

    async def test_handle_addresses_requires_indexed_address_query(self) -> None:
        request = SimpleNamespace(
            query={"limit": "10", "offset": "0"},
            app={"session": object(), "rpc_url": "http://127.0.0.1:26657"},
        )

        async def fake_abci_query(_session, _rpc, path):
            self.assertEqual(path, "addresses/limit=10/offset=0")
            return None

        with patch(
            "xian.dashboard.app._abci_query",
            side_effect=fake_abci_query,
        ):
            response = await handle_addresses(request)

        payload = json.loads(response.text)
        self.assertFalse(payload["available"])
        self.assertEqual(payload["items"], [])
        self.assertFalse(payload["has_more"])

    async def test_explorer_can_browse_contracts_and_addresses_without_bds(self) -> None:
        async def raw_rpc(_session, _rpc, method, params):
            self.assertEqual(method, "abci_query")
            route = json.loads(params["path"]).split("/")[1]
            if route == "contract_source":
                return {
                    "response": {"value": base64.b64encode(b"@export\ndef ping(): pass").decode()}
                }
            if route in {"contract_methods", "contract_vars", "contract_info"}:
                return {"response": {}}
            return {"response": {"code": 1, "log": f"Unknown query path: {route}"}}

        request = SimpleNamespace(
            match_info={"name": "currency", "address": "alice"},
            query={},
            app={"session": object(), "rpc_url": "http://127.0.0.1:26657"},
        )
        with patch("xian.dashboard.app._raw_rpc", side_effect=raw_rpc):
            contract = await handle_contract(request)
            self.assertEqual(contract.status, 200)
            self.assertTrue(json.loads(contract.text)["has_original_source"])
            self.assertIsNone(json.loads(contract.text)["summary"])
            for handler in (handle_address, handle_addresses, handle_recent_events):
                with self.subTest(handler=handler.__name__):
                    response = await handler(request)
                    self.assertEqual(response.status, 200)
                    self.assertFalse(json.loads(response.text)["available"])

    async def test_explorer_reports_indexer_query_errors(self) -> None:
        request = SimpleNamespace(
            query={}, app={"session": object(), "rpc_url": "http://127.0.0.1:26657"}
        )
        with patch(
            "xian.dashboard.app._raw_rpc",
            return_value={"response": {"code": 1, "log": "Indexer query failed"}},
        ):
            response = await handle_addresses(request)
        self.assertEqual(response.status, 500)
        self.assertEqual(json.loads(response.text)["error"], "Indexer query failed")

    async def test_explorer_distinguishes_rpc_failure_from_an_unindexed_node(self) -> None:
        failure = {"code": -32603, "message": "Internal error"}
        for error, expected in (
            (failure | {"data": "node backend request failed"}, "node backend request failed"),
            (failure, "Internal error"),
            ({"code": -32603}, "RPC request failed"),
            ("Timeout", "Timeout"),
        ):
            with (
                self.subTest(error=error),
                patch("xian.dashboard.app._raw_rpc", return_value={"error": error}),
            ):
                response = await handle_addresses(self.node_request())
                self.assertEqual(response.status, 500)
                self.assertEqual(json.loads(response.text)["error"], expected)

    async def test_handle_validator_dashboard_combines_validator_queries(
        self,
    ) -> None:
        validator_pubkey_hex = "ee06a34cf08bf72ce592d26d36b90c79daba2829ba9634992d034318160d49f9"
        request = SimpleNamespace(
            query={},
            app={"session": object(), "rpc_url": "http://127.0.0.1:26657"},
        )

        async def fake_raw_rpc(_session, _rpc, path, params=None):
            del params
            self.assertEqual(path, "status")
            return {
                "validator_info": {
                    "pub_key": {
                        "value": base64.b64encode(bytes.fromhex(validator_pubkey_hex)).decode(
                            "ascii"
                        )
                    }
                }
            }

        async def fake_abci_query(_session, _rpc, path):
            responses = {
                "validators_policy": {"selection_mode": "manual"},
                "validators_active": [{"account": validator_pubkey_hex}],
                "validators_candidates": [{"account": "candidate-1"}],
                "validators_open_votes_page/limit=25": {
                    "items": [
                        {"proposal_id": 7, "type": "update_policy"},
                        {"proposal_id": 6, "type": "topic_vote"},
                    ],
                    "next_cursor": None,
                },
                f"get/validators.vote_records:7:{validator_pubkey_hex}": "no",
                f"validators_validator/{validator_pubkey_hex}": {
                    "account": validator_pubkey_hex,
                    "status": "active",
                    "total_bond": 150,
                },
                f"validators_pending_unbonds_page/{validator_pubkey_hex}/limit=100": {
                    "unbonds": [{"unbond_id": 4, "amount": 25}],
                    "next_cursor": None,
                },
            }
            return responses.get(path)

        with (
            patch("xian.dashboard.app._raw_rpc", side_effect=fake_raw_rpc),
            patch(
                "xian.dashboard.app._abci_query",
                side_effect=fake_abci_query,
            ),
        ):
            response = await handle_validator_dashboard(request)

        payload = json.loads(response.text)
        self.assertEqual(payload["local_account"], validator_pubkey_hex)
        self.assertEqual(payload["policy"]["selection_mode"], "manual")
        self.assertEqual(payload["active_validators"][0]["account"], validator_pubkey_hex)
        self.assertEqual(payload["pending_candidates"][0]["account"], "candidate-1")
        self.assertEqual(
            payload["open_votes"],
            [
                {"proposal_id": 7, "type": "update_policy", "local_vote": "no"},
                {"proposal_id": 6, "type": "topic_vote", "local_vote": None},
            ],
        )
        self.assertEqual(payload["local_validator"]["status"], "active")
        self.assertEqual(payload["local_pending_unbonds"][0]["unbond_id"], 4)

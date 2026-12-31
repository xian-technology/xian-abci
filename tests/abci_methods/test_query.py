import asyncio
import json
import logging
import os
import threading
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from contracting.storage.driver import SOURCE_KEY, XIAN_VM_V1_IR_KEY
from xian_runtime_types.decimal import ContractingDecimal
from xian_runtime_types.time import Datetime

from abci.malachite.v1.types_pb2 import RequestQuery
from xian.simulator import PreparedSimulation
from xian.utils.block import stage_latest_block, write_latest_block
from xian.xian_abci import Xian

logging.disable(logging.CRITICAL)

CONTRACT_CODE = """
balances = Hash(default_value=0)


@construct
def seed(vk: str):
    balances[vk] = 100


@export
def balance_of(account: str):
    return balances[account]
""".strip()

MASTERNODES_CODE = """
policy = Variable()
active = Variable()
candidates = Variable()
validators = Hash(default_value=None)
pending_unbond_owner_ids = Hash(default_value=None)
pending_unbonds = Hash(default_value=None)


@construct
def seed():
    policy.set({"selection_mode": "manual", "max_validators": 5})
    active.set([{"account": "alice", "status": "active"}])
    candidates.set([{"account": "candidate-1", "status": "approved"}])
    validators["alice"] = {
        "account": "alice",
        "status": "active",
        "total_bond": 150,
    }
    pending_unbond_owner_ids["alice"] = [4]
    pending_unbonds[4] = {
        "owner": "alice",
        "amount": 25,
    }


@export
def get_policy_config():
    return policy.get()


@export
def get_active_validators():
    return active.get()


@export
def get_pending_candidates():
    return candidates.get()


@export
def get_validator(account: str):
    return validators[account]


@export
def get_pending_unbond_ids(owner: str):
    return pending_unbond_owner_ids[owner] or []


@export
def get_pending_unbond(unbond_id: int):
    return pending_unbonds[unbond_id]


@export
def get_pending_unbond_page(owner: str, cursor: int = None, limit: int = 100):
    ids = pending_unbond_owner_ids[owner] or []
    start = 0
    if cursor is not None:
        assert cursor in ids, 'invalid cursor'
        start = ids.index(cursor)
    page = []
    for unbond_id in ids[start:start + limit]:
        item = dict(pending_unbonds[unbond_id])
        item['unbond_id'] = unbond_id
        page.append(item)
    next_cursor = None
    if start + limit < len(ids):
        next_cursor = ids[start + limit]
    return {'unbonds': page, 'next_cursor': next_cursor}
""".strip()

ANNOTATION_METADATA_CODE = """
owner = Variable()
routes = Hash(default_value=None)


@construct
def seed():
    owner.set(ctx.caller)


def leg_count(metadata: dict):
    return len(metadata["legs"])


@export(typecheck=True)
def typed_route(
    active: bool,
    amount: decimal,
    label: str,
    amounts: list[decimal],
    path: list[int],
    metadata: dict[str, list[int]],
    tags: set[int],
    frozen: frozenset[str],
    timestamp: datetime.datetime,
    delay: datetime.timedelta,
) -> dict[str, int]:
    routes[label] = path
    return {"path": len(path), "legs": leg_count(metadata)}
""".strip()

ACCOUNT = "c93dee52d7dc6cc43af44007c3b1dae5b730ccf18a9e6fb43521f8e4064561e6"


class _FakeBDS:
    index_ready = True

    async def close(self):
        pass

    async def get_status(self, current_block_height=None):
        return {
            "worker_running": True,
            "spool_dir": "/tmp/xian-bds-spool",
            "spool_pending_count": 2,
            "spool_oldest_pending": {
                "block_height": 11,
                "block_hash": "BLOCK-11",
            },
            "spool_newest_pending": {
                "block_height": 12,
                "block_hash": "BLOCK-12",
            },
            "db_status": "ok",
            "db_error": None,
            "indexed": {
                "indexed_block_count": 12,
                "indexed_height": 10,
                "indexed_block_hash": "BLOCK-10",
                "indexed_block_time": datetime(2026, 1, 1, 0, 0, 10, tzinfo=UTC),
                "indexed_block_time_iso": "2026-01-01T00:00:10+00:00",
                "indexed_tx_count": 3,
                "indexed_app_hash": "APP-10",
            },
            "current_block_height": current_block_height,
            "height_lag": (
                current_block_height - 10 if isinstance(current_block_height, int) else None
            ),
            "catching_up": True,
        }

    async def get_spool_entries(self, limit, offset):
        return [
            {
                "file": "00000000000000000011-BLOCK-11.json",
                "size_bytes": 128,
                "block_height": 11,
                "block_hash": "BLOCK-11",
                "block_time": "2026-01-01T00:00:11+00:00",
                "tx_count": 2,
                "state_patch_count": 0,
                "app_hash": "APP-11",
            }
        ]

    async def get_blocks(self, limit, offset):
        return [{"height": 12, "block_hash": "BLOCK-12", "tx_count": 3}]

    async def get_block(self, block_height):
        return {"height": block_height, "block_hash": f"BLOCK-{block_height}"}

    async def get_block_by_hash(self, block_hash):
        return {"height": 12, "block_hash": block_hash}

    async def get_tx(self, tx_hash):
        return {"tx_hash": tx_hash, "block_height": 12, "sender": "alice"}

    async def get_txs_for_block(self, block_ref):
        return [{"tx_hash": f"TX-{block_ref}", "block_height": 12, "tx_index": 0}]

    async def get_txs_by_sender(self, sender, limit, offset):
        return [{"tx_hash": "TX-SENDER", "sender": sender}]

    async def get_recent_addresses(self, limit, offset):
        return [
            {
                "address": "alice",
                "tx_count": 5,
                "last_block_height": 12,
                "last_tx_hash": "TX-ADDR",
            }
        ]

    async def get_txs_by_contract(self, contract, limit, offset):
        return [{"tx_hash": "TX-CONTRACT", "contract": contract}]

    async def get_events_for_tx(self, tx_hash):
        return [{"tx_hash": tx_hash, "event": "Transfer"}]

    async def get_events(self, contract, event, limit, offset, *, after_id=None):
        return [
            {
                "id": (after_id if after_id is not None else offset) + 1,
                "contract": contract,
                "event": event,
            }
        ]

    async def get_recent_events(self, limit, offset):
        return [
            {
                "id": 8,
                "contract": "currency",
                "event": "Transfer",
                "tx_hash": "TX-RECENT",
            }
        ]

    async def get_dex_candles(
        self,
        market_id,
        *,
        source_spec=None,
        interval_seconds=60,
        limit=100,
        start_time=None,
        end_time=None,
    ):
        pair_id = int(market_id) if str(market_id).isdigit() else None
        self.dex_candle_call = {
            "market_id": market_id,
            "source": source_spec.source,
            "contract": source_spec.contract,
            "interval_seconds": interval_seconds,
            "limit": limit,
            "start_time": start_time,
            "end_time": end_time,
        }
        return {
            "available": True,
            "source": source_spec.source,
            "contract": source_spec.contract,
            "market_id": str(market_id),
            "pair_id": pair_id,
            "interval_seconds": interval_seconds,
            "items": [
                {
                    "source": source_spec.source,
                    "market_id": str(market_id),
                    "pair_id": pair_id,
                    "bucket_start": "2026-01-01T00:00:00+00:00",
                    "bucket_end": "2026-01-01T00:05:00+00:00",
                    "open": "1.0",
                    "high": "1.2",
                    "low": "0.9",
                    "close": "1.1",
                    "volume_token0": "42",
                    "volume_token1": "46.2",
                    "trade_count": 3,
                }
            ],
            "limit": limit,
            "offset": 0,
        }

    async def get_token_balances(self, address, limit, offset, *, include_zero=False):
        return {
            "available": True,
            "address": address,
            "items": [
                {
                    "contract": "currency",
                    "balance": "42",
                    "name": "Xian",
                    "symbol": "XIAN",
                    "logo_url": "https://example.com/xian.svg",
                    "last_tx_hash": "TX-BALANCE",
                    "last_block_height": 12,
                    "updated_at": "2026-01-01T00:00:12+00:00",
                }
            ],
            "total": 1,
            "limit": limit,
            "offset": offset,
            "include_zero": include_zero,
        }

    async def get_token_contracts(self, limit, offset):
        return {
            "available": True,
            "items": [
                {
                    "contract": "currency",
                    "name": "Xian",
                    "symbol": "XIAN",
                    "logo_url": "https://example.com/xian.svg",
                    "last_tx_hash": "GENESIS",
                    "submitted_at_block": 0,
                }
            ],
            "total": 1,
            "limit": limit,
            "offset": offset,
        }

    async def get_state(self, key, limit, offset):
        return [{"key": f"{key}.balances:alice", "value": "42"}]

    async def get_state_history(self, key, limit, offset):
        return [
            {
                "key": key,
                "value": "42",
                "previous_change_id": 6,
                "block_height": 12,
            }
        ]

    async def get_state_previous(self, key):
        return {
            "key": key,
            "current_value": "42",
            "previous_value": "40",
            "last_tx_hash": "TX-CURRENT",
            "previous_tx_hash": "TX-PREVIOUS",
        }

    async def get_state_for_tx(self, tx_hash):
        return [{"key": "currency.balances:alice", "tx_hash": tx_hash}]

    async def get_state_for_block(self, block_ref):
        return [{"key": "currency.balances:alice", "block_height": int(block_ref)}]

    async def get_state_patches(self, limit, offset):
        return [
            {
                "hash": "PATCH-1",
                "block_height": 12,
                "patch_count": 2,
                "patches": [
                    {
                        "key": "currency.balances:alice",
                        "value": {"__fixed__": "12.5"},
                        "comment": "repair",
                    }
                ],
            }
        ]

    async def get_state_patches_for_block(self, block_height):
        return [{"hash": f"PATCH-{block_height}", "block_height": block_height}]

    async def get_state_patch_by_hash(self, patch_hash):
        return {"hash": patch_hash, "block_height": 12, "patch_count": 2}

    async def get_state_changes_for_patch(self, patch_hash):
        return [
            {
                "key": "currency.balances:alice",
                "value": {"__fixed__": "12.5"},
                "block_height": 12,
                "write_index": 0,
            }
        ]

    async def get_developer_rewards(self, recipient_key):
        return {
            "recipient_key": recipient_key,
            "total_rewards": "42.5",
            "reward_count": 6,
            "tx_count": 4,
            "contract_count": 3,
            "first_block_height": 7,
            "last_block_height": 12,
            "first_reward_at": "2026-01-01T00:00:07+00:00",
            "last_reward_at": "2026-01-01T00:00:12+00:00",
        }

    async def get_contract_summary(self, contract_name):
        return {
            "name": contract_name,
            "last_tx_hash": "TX-CONTRACT-CREATE",
            "submitted_at_block": 12,
            "submitted_at": "2026-01-01T00:00:12+00:00",
            "creator": "alice",
            "tx_count": 5,
            "total_rewards": "18.25",
            "reward_count": 3,
            "first_block_height": 12,
            "last_block_height": 18,
            "first_reward_at": "2026-01-01T00:00:12+00:00",
            "last_reward_at": "2026-01-01T00:00:18+00:00",
        }


@pytest.mark.usefixtures("node_fixture")
class TestQuery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._perf_env = patch.dict(
            os.environ,
            {
                "XIAN_PERF_ENABLED": "false",
            },
        )
        self._perf_env.start()
        self.app = await Xian.create(constants=self.constants)
        self.addCleanup(self.app.client.close)
        self.addAsyncCleanup(self.app.close)
        self.app.current_block_meta = {
            "height": 0,
            "nanos": 0,
            "chain_id": "test_chain",
        }
        self.app.client.submit(
            CONTRACT_CODE,
            name="currency",
            constructor_args={"vk": "alice"},
        )
        self.app.client.submit(
            MASTERNODES_CODE,
            name="validators",
        )
        self.app.client.raw_driver.set(
            f"currency.balances:{ACCOUNT}",
            ContractingDecimal("123.45"),
        )
        self.app.client.raw_driver.set("chi_cost.S:value", 20)

    async def asyncTearDown(self):
        self._perf_env.stop()

    async def test_get_query(self):
        response = await self.app.query(RequestQuery(path=f"/get/currency.balances:{ACCOUNT}"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "decimal")
        self.assertEqual(
            response.key,
            f"currency.balances:{ACCOUNT}".encode("utf-8"),
        )
        self.assertEqual(response.value, b"123.45")

    async def test_get_uses_the_entire_state_key_including_slashes(self):
        key = f"currency.balances:{ACCOUNT}/savings//2026/"
        self.app.client.raw_driver.set(key, 17)
        self.app.client.raw_driver.commit()
        response = await self.app.query(RequestQuery(path=f"/get/{key}"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.value, b"17")
        self.assertEqual(response.key, key.encode())

    async def test_query_height_uses_durable_marker_not_mirror_or_pending_block(self):
        driver = self.app.client.raw_driver
        stage_latest_block(driver, block_hash=b"\x11" * 32, height=12, nanos=1200)
        driver.commit()
        write_latest_block({"hash": "22" * 32, "height": 9, "nanos": 900}, driver.storage_home)
        stage_latest_block(driver, block_hash=b"\x33" * 32, height=13, nanos=1300)
        self.app.current_block_meta["height"] = 13

        for requested_height in (0, 12):
            with self.subTest(height=requested_height):
                response = await self.app.query(
                    RequestQuery(
                        path=f"/get/currency.balances:{ACCOUNT}",
                        height=requested_height,
                    )
                )
                self.assertEqual(response.code, self.constants.OkCode)
                self.assertEqual(response.height, 12)
                self.assertEqual(response.value, b"123.45")

    async def test_query_rejects_unavailable_heights_and_proofs_before_dispatch(self):
        driver = self.app.client.raw_driver
        stage_latest_block(driver, block_hash=b"\x11" * 32, height=12, nanos=1200)
        driver.commit()
        for requested_height, prove, message in [
            (-1, False, "Unsupported query height -1"),
            (11, False, "Unsupported query height 11"),
            (13, False, "Unsupported query height 13"),
            (0, True, "Merkle proof queries are not supported"),
        ]:
            with self.subTest(height=requested_height, prove=prove):
                with patch("xian.methods.query._execute_query", new_callable=AsyncMock) as dispatch:
                    response = await self.app.query(
                        RequestQuery(
                            path=f"/get/currency.balances:{ACCOUNT}",
                            height=requested_height,
                            prove=prove,
                        )
                    )
                dispatch.assert_not_awaited()
                self.assertEqual(response.code, self.constants.ErrorCode)
                self.assertEqual(response.height, 12)
                self.assertEqual(response.value, b"")
                self.assertIn(message, response.log)

    async def test_query_errors_include_committed_height(self):
        driver = self.app.client.raw_driver
        stage_latest_block(driver, block_hash=b"\x11" * 32, height=12, nanos=1200)
        driver.commit()
        for path in ("/unknown_route", "/get"):
            with self.subTest(path=path):
                response = await self.app.query(RequestQuery(path=path))
                self.assertEqual(response.code, self.constants.ErrorCode)
                self.assertEqual(response.height, 12)

    async def test_query_initial_height_is_zero(self):
        response = await self.app.query(RequestQuery(path="/health"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.height, 0)

    async def test_get_query_preserves_boolean_type(self):
        self.app.client.raw_driver.set(
            f"currency.signers:{ACCOUNT}",
            True,
        )

        response = await self.app.query(RequestQuery(path=f"/get/currency.signers:{ACCOUNT}"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "bool")
        self.assertEqual(
            response.key,
            f"currency.signers:{ACCOUNT}".encode("utf-8"),
        )
        self.assertEqual(response.value, b"True")

    async def test_keys_query_paginates_and_caps_results(self):
        prefix = "paging.hash"
        for account in ("alice", "bob", "carol"):
            self.app.client.raw_driver.set(
                f"{prefix}:{account}",
                1,
            )
        self.app.client.raw_driver.commit()

        first_page = await self.app.query(RequestQuery(path=f"/keys/{prefix}/limit=2"))
        second_page = await self.app.query(RequestQuery(path=f"/keys/{prefix}/limit=2/after=bob"))

        first_payload = json.loads(first_page.value)
        second_payload = json.loads(second_page.value)

        self.assertEqual(first_page.code, self.constants.OkCode)
        self.assertEqual(first_page.info, "dict")
        self.assertEqual(first_payload["prefix"], prefix)
        self.assertEqual(first_payload["items"], ["alice", "bob"])
        self.assertEqual(first_payload["next_after"], "bob")
        self.assertTrue(first_payload["has_more"])
        self.assertEqual(second_payload["items"], ["carol"])
        self.assertFalse(second_payload["has_more"])
        self.assertIsNone(second_payload["next_after"])

    async def test_keys_query_cursor_advances_over_exact_and_overlapping_prefixes(self):
        prefix = "paging.hash"
        driver = self.app.client.raw_driver
        for key in (
            prefix,
            f"{prefix}: padded ",
            f"{prefix}:{prefix}",
            f"{prefix}set:other",
            f"{prefix}z:final",
        ):
            driver.set(key, 1)
        driver.commit()

        after = ""
        items = []
        for limit in (1, 1, 2, 1):
            path = f"/keys/{prefix}/limit={limit}{after}"
            response = await self.app.query(RequestQuery(path=path))
            self.assertEqual(response.code, self.constants.OkCode)
            payload = json.loads(response.value)
            items.extend(payload["items"])
            after = f"/after={payload['next_after']}"

        self.assertEqual(items, ["", " padded ", prefix, "set:other", "z:final"])
        self.assertFalse(payload["has_more"])

    async def test_keys_query_only_scans_the_requested_slash_prefix(self):
        prefix = "paging.hash:tag//雪/limit=9"
        driver = self.app.client.raw_driver
        driver.set(f"{prefix}:a", 1)
        driver.set(f"{prefix}:b", 2)
        driver.set("paging.hash:tag/other", 3)
        driver.commit()
        for after, expected in (("", ["a"]), ("a", ["b"])):
            path = f"/keys/{prefix}/after={after}/limit=1"
            response = await self.app.query(RequestQuery(path=path))
            payload = json.loads(response.value)
            self.assertEqual(payload["prefix"], prefix)
            self.assertEqual(payload["items"], expected)

    async def test_keys_query_requires_a_prefix(self):
        response = await self.app.query(RequestQuery(path="/keys//limit=1"))
        self.assertEqual(response.code, self.constants.ErrorCode)
        self.assertIn("requires a prefix", response.log)

    async def test_keys_query_hex_cursor_round_trips_path_characters(self):
        prefix = "paging.hash"
        suffixes = ["a%2Fb", "a/b", "a/雪/", "done"]
        for suffix in suffixes:
            self.app.client.raw_driver.set(f"{prefix}:{suffix}", 1)
        self.app.client.raw_driver.commit()

        path = f"/keys/{prefix}/limit=1"
        items = []
        for _ in suffixes:
            result = await self.app.query(RequestQuery(path=path))
            self.assertEqual(result.code, self.constants.OkCode)
            page = json.loads(result.value)
            items.extend(page["items"])
            path = f"/keys/{prefix}/limit=1/after_hex={page['next_after_hex']}"
        self.assertEqual(items, suffixes)
        self.assertIsNone(page["next_after_hex"])

        legacy = await self.app.query(RequestQuery(path=f"/keys/{prefix}/limit=1/after=a%2Fb"))
        self.assertEqual(json.loads(legacy.value)["items"], ["a/b"])

        for invalid in (
            "after_hex=",
            "after_hex=ff",
            "after_hex=6",
            "after_hex=646f6e65",
            f"after=a%2Fb/after_hex={f'{prefix}:a/b'.encode().hex()}",
        ):
            rejected = await self.app.query(RequestQuery(path=f"/keys/{prefix}/{invalid}"))
            self.assertEqual(rejected.code, self.constants.ErrorCode)

    async def test_unbond_queries_use_one_bounded_page_and_report_legacy_overflow(self):
        from xian_vm_core import execute_tx

        driver = self.app.client.raw_driver
        driver.set("validators.pending_unbond_owner_ids:alice", list(range(1, 102)))
        for unbond_id in range(1, 102):
            driver.set(f"validators.pending_unbonds:{unbond_id}", {"owner": "alice", "amount": 1})
        with patch("xian.methods.query.execute_tx", wraps=execute_tx) as run:
            legacy = await self.app.query(RequestQuery(path="/validators_pending_unbonds/alice"))
            self.assertEqual(legacy.code, self.constants.ErrorCode)
            self.assertIn("validators_pending_unbonds_page", legacy.log)
            self.assertEqual(run.call_count, 1)

            first = await self.app.query(
                RequestQuery(path="/validators_pending_unbonds_page/alice/limit=100")
            )
            page = json.loads(first.value)
            self.assertEqual(first.code, self.constants.OkCode)
            self.assertEqual(len(page["unbonds"]), 100)
            self.assertEqual(page["next_cursor"], 101)
            self.assertEqual(run.call_count, 2)

            second = await self.app.query(
                RequestQuery(path="/validators_pending_unbonds_page/alice/cursor=101")
            )
            page = json.loads(second.value)
            self.assertEqual([item["unbond_id"] for item in page["unbonds"]], [101])
            self.assertIsNone(page["next_cursor"])
            self.assertEqual(run.call_count, 3)

            smallest = await self.app.query(
                RequestQuery(path="/validators_pending_unbonds_page/alice/cursor=1/limit=0")
            )
            self.assertEqual(
                [item["unbond_id"] for item in json.loads(smallest.value)["unbonds"]], [1]
            )
            self.assertEqual(run.call_count, 4)

    async def test_unbond_page_rejects_invalid_cursor_instead_of_silent_empty_result(self):
        for cursor in (0, -1, "bogus", 999):
            with self.subTest(cursor=cursor):
                response = await self.app.query(
                    RequestQuery(path=f"/validators_pending_unbonds_page/alice/cursor={cursor}")
                )
                self.assertEqual(response.code, self.constants.ErrorCode)
                self.assertIn("cursor", response.log)
                if cursor != 999:
                    self.assertIn("positive integer", response.log)

    async def test_simulate_tx_query(self):
        payload = {
            "sender": "alice",
            "contract": "currency",
            "function": "balance_of",
            "kwargs": {"account": ACCOUNT},
        }
        encoded_payload = json.dumps(payload).encode("utf-8").hex()

        response = await self.app.query(RequestQuery(path=f"/simulate_tx/{encoded_payload}"))
        result = json.loads(response.value)

        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "dict")
        self.assertEqual(response.key, encoded_payload.encode("utf-8"))
        self.assertEqual(result["status"], self.constants.OkCode)
        self.assertEqual(result["payload"], payload)
        self.assertEqual(result["result"], {"__fixed__": "123.45"})
        self.assertEqual(
            result["state"],
            [{"key": "currency.balances:alice", "value": {"__fixed__": "99.1"}}],
        )
        self.assertEqual(
            self.app.client.raw_driver.get("currency.balances:alice"),
            100,
        )

    async def test_idle_simulation_uses_durable_height_and_time_instead_of_stale_mirror(self):
        self.app.client.submit(
            "@export\ndef gated():\n    assert block_num >= 101, 'too early'\n"
            "    return {'height': block_num, 'year': now.year}\n",
            name="con_height",
        )
        driver = self.app.client.raw_driver
        stage_latest_block(
            driver, block_hash=b"1" * 32, height=100, nanos=1_710_000_000_000_000_000
        )
        driver.commit()
        write_latest_block({"hash": "30" * 32, "height": 4, "nanos": 0}, driver.storage_home)
        self.app.current_block_meta = None
        payload = {"sender": "alice", "contract": "con_height", "function": "gated", "kwargs": {}}
        encoded = json.dumps(payload).encode().hex()

        response = await self.app.query(RequestQuery(path=f"/simulate_tx/{encoded}"))
        result = json.loads(response.value)

        self.assertEqual(response.height, 100)
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["result"], {"height": 101, "year": 2024})

    async def test_simulate_tx_query_releases_state_lock_while_worker_runs(self):
        # A simulation may run until simulation_timeout_ms. Untrusted RPC
        # simulations must not hold FinalizeBlock, Commit or CheckTx for that.
        worker_started = threading.Event()
        release_worker = threading.Event()
        captured = []

        def slow_run(prepared):
            captured.append(prepared)
            worker_started.set()
            release_worker.wait(timeout=5)
            return {"status": 0, "result": "done"}

        payload = {
            "sender": "alice",
            "contract": "currency",
            "function": "balance_of",
            "kwargs": {"account": ACCOUNT},
        }
        encoded_payload = json.dumps(payload).encode("utf-8").hex()
        with patch.object(PreparedSimulation, "run_in_rust", slow_run):
            query_task = asyncio.create_task(
                self.app.query(RequestQuery(path=f"/simulate_tx/{encoded_payload}"))
            )
            await asyncio.wait_for(asyncio.to_thread(worker_started.wait, 5), timeout=5)
            try:
                await asyncio.wait_for(self.app._state_transition_lock.acquire(), timeout=1)
                self.app._state_transition_lock.release()
            finally:
                release_worker.set()
            response = await query_task

        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value), {"status": 0, "result": "done"})
        committed = self.app.committed_block_meta()
        self.assertEqual(captured[0].block_meta, {**committed, "height": committed["height"] + 1})

    async def test_simulation_keeps_committed_epoch_and_values_when_next_block_commits(self):
        self.app.client.submit(
            "value = Variable()\n@export\ndef read():\n"
            "    return {'epoch': block_num // 100, 'value': value.get(), 'year': now.year}\n",
            name="con_epoch",
        )
        driver = self.app.client.raw_driver
        driver.set("con_epoch.value", 99)
        stage_latest_block(driver, block_hash=b"1" * 32, height=98, nanos=1_710_000_000_000_000_000)
        driver.commit()
        started, release = threading.Event(), threading.Event()
        run = PreparedSimulation.run_in_rust

        def delayed(prepared):
            started.set()
            release.wait(timeout=5)
            return run(prepared)

        payload = {"sender": "alice", "contract": "con_epoch", "function": "read", "kwargs": {}}
        encoded = json.dumps(payload).encode().hex()
        with patch.object(PreparedSimulation, "run_in_rust", delayed):
            task = asyncio.create_task(self.app.query(RequestQuery(path=f"/simulate_tx/{encoded}")))
            await asyncio.wait_for(asyncio.to_thread(started.wait, 5), timeout=5)
            try:
                async with self.app._state_transition_lock:
                    driver.set("con_epoch.value", 100)
                    stage_latest_block(
                        driver, block_hash=b"2" * 32, height=99, nanos=1_740_000_000_000_000_000
                    )
                    driver.commit()
            finally:
                release.set()
            response = await task

        result = json.loads(response.value)
        self.assertEqual(response.height, 98)
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["result"], {"epoch": 0, "value": 99, "year": 2024})
        self.assertEqual(self.app.committed_block_meta()["height"], 99)

    async def test_simulate_tx_query_returns_structured_failure_when_disabled(
        self,
    ):
        self.app.simulator.enabled = False
        payload = {
            "sender": "alice",
            "contract": "currency",
            "function": "balance_of",
            "kwargs": {"account": ACCOUNT},
        }
        encoded_payload = json.dumps(payload).encode("utf-8").hex()

        response = await self.app.query(RequestQuery(path=f"/simulate_tx/{encoded_payload}"))
        result = json.loads(response.value)

        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(result["status"], self.constants.ErrorCode)
        self.assertIn("disabled", result["result"])

    async def test_health_query(self):
        response = await self.app.query(RequestQuery(path="/health"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "str")
        self.assertEqual(response.key, b"")
        self.assertEqual(response.value, b"OK")

    async def test_perf_status_query(self):
        response = await self.app.query(RequestQuery(path="/perf_status"))
        payload = json.loads(response.value)

        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "json")
        self.assertEqual(payload["enabled"], False)
        self.assertEqual(payload["recent_blocks"], [])
        self.assertFalse([key for key in payload if key.startswith("parallel_")])

    async def test_validators_dashboard_queries(self):
        self.app.client.raw_driver.set("validators.total_votes", 2)
        self.app.client.raw_driver.set(
            "validators.votes:1",
            {
                "type": "update_policy",
                "status": "pending",
                "finalized": False,
                "member_snapshot": ["alice", "bob"],
            },
        )
        self.app.client.raw_driver.set(
            "validators.vote_records:1:alice",
            "yes",
        )
        self.app.client.raw_driver.set(
            "validators.vote_records:1:bob",
            "no",
        )
        self.app.client.raw_driver.set(
            "validators.vote_weights:1:alice",
            10,
        )
        self.app.client.raw_driver.set(
            "validators.vote_weights:1:bob",
            20,
        )
        self.app.client.raw_driver.set(
            "validators.votes:2",
            {
                "type": "jail_member",
                "status": "approved",
                "finalized": True,
            },
        )

        policy_response = await self.app.query(RequestQuery(path="/validators_policy"))
        active_response = await self.app.query(RequestQuery(path="/validators_active"))
        validator_response = await self.app.query(RequestQuery(path="/validators_validator/alice"))
        unbonds_response = await self.app.query(
            RequestQuery(path="/validators_pending_unbonds/alice")
        )
        votes_response = await self.app.query(
            RequestQuery(path="/validators_open_votes/limit=25/offset=0")
        )
        vote_response = await self.app.query(RequestQuery(path="/validators_vote/1"))
        vote_records_response = await self.app.query(
            RequestQuery(path="/validators_vote_records/1")
        )

        self.assertEqual(policy_response.info, "dict")
        self.assertEqual(
            json.loads(policy_response.value)["selection_mode"],
            "manual",
        )
        self.assertEqual(active_response.info, "list")
        self.assertEqual(
            json.loads(active_response.value)[0]["account"],
            "alice",
        )
        self.assertEqual(validator_response.info, "dict")
        self.assertEqual(
            json.loads(validator_response.value)["total_bond"],
            150,
        )
        self.assertEqual(unbonds_response.info, "list")
        self.assertEqual(
            json.loads(unbonds_response.value)[0]["unbond_id"],
            4,
        )
        self.assertEqual(votes_response.info, "list")
        self.assertEqual(vote_response.info, "dict")
        self.assertEqual(json.loads(vote_response.value)["proposal_id"], 1)
        self.assertEqual(vote_records_response.info, "list")
        self.assertEqual(
            json.loads(vote_records_response.value),
            [
                {
                    "proposal_id": 1,
                    "voter": "alice",
                    "vote": "yes",
                    "weight": 10,
                },
                {
                    "proposal_id": 1,
                    "voter": "bob",
                    "vote": "no",
                    "weight": 20,
                },
            ],
        )
        self.assertEqual(
            json.loads(votes_response.value),
            [
                {
                    "proposal_id": 1,
                    "type": "update_policy",
                    "status": "pending",
                    "finalized": False,
                    "member_snapshot": ["alice", "bob"],
                }
            ],
        )

    async def test_get_next_nonce_query(self):
        response = await self.app.query(RequestQuery(path=f"/get_next_nonce/{ACCOUNT}"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "int")
        self.assertEqual(response.key, ACCOUNT.encode("utf-8"))
        self.assertEqual(response.value, b"0")

    async def test_get_next_nonce_query_uses_committed_nonce(self):
        self.app.nonce_storage.set_nonce(ACCOUNT, 9)
        self.app.client.raw_driver.commit()

        response = await self.app.query(RequestQuery(path=f"/get_next_nonce/{ACCOUNT}"))

        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.value, b"10")

    async def test_contract_source_query(self):
        response = await self.app.query(RequestQuery(path="/contract_source/currency"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "str")
        source = response.value.decode("utf-8")
        self.assertIn("@export", source)
        self.assertNotIn("@__export", source)

    async def test_contract_info_query_returns_runtime_metadata(self):
        driver = self.app.client.raw_driver
        driver.set("currency.__submitted__", Datetime(2026, 1, 2, 3, 4, 5))
        driver.commit()
        response = await self.app.query(RequestQuery(path="/contract_info/currency"))

        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "dict")
        payload = json.loads(response.value)
        self.assertEqual(payload["name"], "currency")
        self.assertEqual(payload["developer"], "sys")
        self.assertTrue(payload["has_source"])
        self.assertEqual(payload["submitted_at"], "2026-01-02T03:04:05Z")

    async def test_contract_listing_sorts_by_committed_submission_time(self):
        driver = self.app.client.raw_driver
        driver.set("currency.__submitted__", Datetime(2026, 1, 2))
        driver.set("validators.__submitted__", Datetime(2026, 1, 1))
        driver.commit()
        response = await self.app.query(RequestQuery(path="/contracts"))
        items = json.loads(response.value)["items"]
        names = [item["name"] for item in items]
        self.assertLess(names.index("currency"), names.index("validators"))

    async def test_contract_code_query_is_removed(self):
        response = await self.app.query(RequestQuery(path="/contract_code/currency"))
        self.assertEqual(response.code, self.constants.ErrorCode)

    async def test_contract_query_alias_is_removed(self):
        response = await self.app.query(RequestQuery(path="/contract/currency"))
        self.assertEqual(response.code, self.constants.ErrorCode)

    async def test_contract_ir_query(self):
        response = await self.app.query(RequestQuery(path="/contract_ir/currency"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "str")
        vm_ir = json.loads(response.value.decode("utf-8"))
        self.assertEqual(vm_ir["vm_profile"], "xian_vm_v2")

    async def test_contract_methods_query(self):
        self.app.client.raw_driver.set_var(
            "currency",
            SOURCE_KEY,
            value="@export\ndef fake_method(value: str):\n    return value\n",
        )

        response = await self.app.query(RequestQuery(path="/contract_methods/currency"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "dict")
        self.assertEqual(
            json.loads(response.value),
            {
                "methods": [
                    {
                        "name": "balance_of",
                        "arguments": [{"name": "account", "type": "str"}],
                    },
                ]
            },
        )

    async def test_contract_vars_query(self):
        self.app.client.raw_driver.set_var(
            "currency",
            SOURCE_KEY,
            value="fake_variable = Variable()\n",
        )

        response = await self.app.query(RequestQuery(path="/contract_vars/currency"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "dict")
        self.assertEqual(
            json.loads(response.value),
            {
                "variables": [],
                "hashes": ["balances"],
            },
        )

    async def test_contract_metadata_queries_fall_back_to_source_without_ir(self):
        self.app.client.raw_driver.delete(
            self.app.client.raw_driver.make_key("currency", XIAN_VM_V1_IR_KEY)
        )
        self.app.client.raw_driver.set_var(
            "currency",
            SOURCE_KEY,
            value="""
owner = Variable()
balances = Hash()

@export
def fallback(value: list[int]):
    return value
""".strip(),
        )

        methods_response = await self.app.query(RequestQuery(path="/contract_methods/currency"))
        vars_response = await self.app.query(RequestQuery(path="/contract_vars/currency"))

        self.assertEqual(methods_response.code, self.constants.OkCode)
        self.assertEqual(methods_response.info, "dict")
        self.assertEqual(
            json.loads(methods_response.value),
            {
                "methods": [
                    {
                        "name": "fallback",
                        "arguments": [{"name": "value", "type": "list[int]"}],
                    }
                ]
            },
        )
        self.assertEqual(vars_response.code, self.constants.OkCode)
        self.assertEqual(vars_response.info, "dict")
        self.assertEqual(
            json.loads(vars_response.value),
            {
                "variables": ["owner"],
                "hashes": ["balances"],
            },
        )

    async def test_contract_metadata_queries_keep_ir_and_source_fallback_in_parity(self):
        self.app.client.submit(
            ANNOTATION_METADATA_CODE,
            name="con_metadata_matrix",
        )
        expected_methods = {
            "methods": [
                {
                    "name": "typed_route",
                    "arguments": [
                        {"name": "active", "type": "bool"},
                        {"name": "amount", "type": "decimal"},
                        {"name": "label", "type": "str"},
                        {"name": "amounts", "type": "list[decimal]"},
                        {"name": "path", "type": "list[int]"},
                        {
                            "name": "metadata",
                            "type": "dict[str, list[int]]",
                        },
                        {"name": "tags", "type": "set[int]"},
                        {"name": "frozen", "type": "frozenset[str]"},
                        {
                            "name": "timestamp",
                            "type": "datetime.datetime",
                        },
                        {"name": "delay", "type": "datetime.timedelta"},
                    ],
                }
            ]
        }
        expected_vars = {
            "variables": ["owner"],
            "hashes": ["routes"],
        }

        ir_methods_response = await self.app.query(
            RequestQuery(path="/contract_methods/con_metadata_matrix")
        )
        ir_vars_response = await self.app.query(
            RequestQuery(path="/contract_vars/con_metadata_matrix")
        )

        self.app.client.raw_driver.delete(
            self.app.client.raw_driver.make_key(
                "con_metadata_matrix",
                XIAN_VM_V1_IR_KEY,
            )
        )
        source_methods_response = await self.app.query(
            RequestQuery(path="/contract_methods/con_metadata_matrix")
        )
        source_vars_response = await self.app.query(
            RequestQuery(path="/contract_vars/con_metadata_matrix")
        )

        for response in (
            ir_methods_response,
            ir_vars_response,
            source_methods_response,
            source_vars_response,
        ):
            self.assertEqual(response.code, self.constants.OkCode)
            self.assertEqual(response.info, "dict")

        self.assertEqual(
            json.loads(ir_methods_response.value),
            expected_methods,
        )
        self.assertEqual(
            json.loads(source_methods_response.value),
            expected_methods,
        )
        self.assertEqual(
            json.loads(ir_vars_response.value),
            expected_vars,
        )
        self.assertEqual(
            json.loads(source_vars_response.value),
            expected_vars,
        )

    async def test_state_patches_query_uses_bds(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()
        response = await self.app.query(RequestQuery(path="/state_patches"))

        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "list")

        result = json.loads(response.value)
        self.assertIsInstance(result, list)
        self.assertEqual(result[0]["hash"], "PATCH-1")
        self.assertEqual(result[0]["block_height"], 12)

    async def test_graphql_readiness_uses_committed_height_and_validates_probe(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()
        self.app.bds.graphql_readiness = AsyncMock(return_value={"ready": False})
        self.app.current_block_meta = {"height": 13, "nanos": 0}
        driver = self.app.client.raw_driver
        stage_latest_block(driver, block_hash=b"1" * 32, height=12, nanos=1)
        driver.commit()
        for suffix in ("", "/bad", "/" + "f" * 33, "/" + "G" * 32, "/" + "d" * 32 + "/extra"):
            response = await self.app.query(RequestQuery(path="/bds_readiness" + suffix))
            self.assertEqual(response.code, self.constants.ErrorCode)
        self.app.bds.graphql_readiness.assert_not_awaited()
        probe = "d" * 32
        response = await self.app.query(RequestQuery(path="/bds_readiness/" + probe))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value), {"ready": False})
        self.app.bds.graphql_readiness.assert_awaited_once_with(
            probe=probe, current_block_height=12
        )

    async def test_bds_status_and_spool_queries_use_bds(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()
        self.app.current_block_meta = {"height": 13, "nanos": 0}
        driver = self.app.client.raw_driver
        stage_latest_block(driver, block_hash=b"1" * 32, height=12, nanos=1)
        driver.commit()

        response = await self.app.query(RequestQuery(path="/bds_status"))
        self.assertEqual(response.code, self.constants.OkCode)

        status = json.loads(response.value)
        self.assertTrue(status["worker_running"])
        self.assertEqual(status["spool_pending_count"], 2)
        self.assertEqual(status["height_lag"], 2)
        self.assertEqual(status["indexed"]["indexed_height"], 10)
        self.assertEqual(
            status["indexed"]["indexed_block_time"],
            "2026-01-01T00:00:10+00:00",
        )

        response = await self.app.query(RequestQuery(path="/bds_spool/limit=10/offset=0"))
        self.assertEqual(response.code, self.constants.OkCode)

    async def test_slow_indexer_query_does_not_block_consensus_check_tx(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()
        started, release = asyncio.Event(), asyncio.Event()

        async def blocked(*args):
            started.set()
            await release.wait()
            return []

        self.app.bds.get_blocks = blocked
        task = asyncio.create_task(self.app.query(RequestQuery(path="/blocks")))
        await asyncio.wait_for(started.wait(), timeout=1)
        try:
            response = await asyncio.wait_for(
                self.app.check_tx(b"invalid transaction"), timeout=0.1
            )
            self.assertNotEqual(response.code, self.constants.OkCode)
        finally:
            release.set()
            await task

    async def test_bds_status_falls_back_to_latest_committed_height(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()
        self.app.current_block_meta = None

        driver = self.app.client.raw_driver
        stage_latest_block(driver, block_hash=b"1" * 32, height=14, nanos=1)
        driver.commit()
        write_latest_block({"hash": "30" * 32, "height": 4, "nanos": 0}, driver.storage_home)
        response = await self.app.query(RequestQuery(path="/bds_status"))

        self.assertEqual(response.code, self.constants.OkCode)
        status = json.loads(response.value)
        self.assertEqual(status["current_block_height"], 14)
        self.assertEqual(status["height_lag"], 4)

    async def test_block_and_transaction_queries_use_bds(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()

        response = await self.app.query(RequestQuery(path="/blocks/limit=5/offset=0"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["height"], 12)

        response = await self.app.query(RequestQuery(path="/block/12"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)["block_hash"], "BLOCK-12")

        response = await self.app.query(RequestQuery(path="/block_by_hash/BLOCK-12"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)["height"], 12)

        response = await self.app.query(RequestQuery(path="/tx/TX-1"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)["tx_hash"], "TX-1")

        response = await self.app.query(RequestQuery(path="/txs_for_block/12"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["tx_hash"], "TX-12")

        response = await self.app.query(RequestQuery(path="/txs_by_sender/alice"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["sender"], "alice")

        response = await self.app.query(RequestQuery(path="/addresses/limit=10/offset=0"))
        self.assertEqual(response.code, self.constants.OkCode)
        payload = json.loads(response.value)
        self.assertTrue(payload["available"])
        self.assertEqual(payload["items"][0]["address"], "alice")

        response = await self.app.query(RequestQuery(path="/txs_by_contract/currency"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["contract"], "currency")

        response = await self.app.query(
            RequestQuery(path="/token_balances/alice/limit=10/offset=0/include_zero=true")
        )
        self.assertEqual(response.code, self.constants.OkCode)
        payload = json.loads(response.value)
        self.assertTrue(payload["available"])
        self.assertEqual(payload["address"], "alice")
        self.assertEqual(payload["items"][0]["contract"], "currency")
        self.assertEqual(payload["items"][0]["balance"], "42")

        response = await self.app.query(RequestQuery(path="/token_contracts/limit=10/offset=0"))
        self.assertEqual(response.code, self.constants.OkCode)
        payload = json.loads(response.value)
        self.assertTrue(payload["available"])
        self.assertEqual(payload["items"][0]["contract"], "currency")
        self.assertEqual(payload["items"][0]["symbol"], "XIAN")

    async def test_indexed_balances_wait_for_bds_startup_checks(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()
        self.app.bds.index_ready = False
        response = await self.app.query(RequestQuery(path="/token_balances/alice"))
        self.assertEqual(response.code, self.constants.ErrorCode)
        self.assertIn("BDS", response.log)
        self.assertFalse(response.value)
        status = await self.app.query(RequestQuery(path="/bds_status"))
        self.assertEqual(status.code, self.constants.OkCode)

    async def test_token_balance_accounts_are_opaque_before_options(self):
        self.app.bds_enabled = True
        bds = self.app.bds = _FakeBDS()
        for account, suffix, limit, offset, include_zero in (
            ("team/treasury", "", 100, 0, False),
            ("include_zero=yes", "", 100, 0, False),
            ("team//treasury/", "/limit=3", 3, 0, False),
            ("/team", "/offset=2", 100, 2, False),
            ("team/treasury", "/include_zero=yes", 100, 0, True),
            ("team/treasury", "/include_zero=1/offset=2/limit=3", 3, 2, True),
            ("team/limit=8/offset=9", "/limit=3/offset=2/include_zero=true", 3, 2, True),
            ("team/include_zero=true", "/limit=3/offset=2/include_zero=false", 3, 2, False),
        ):
            with self.subTest(account=account, suffix=suffix):
                bds.get_token_balances = AsyncMock(return_value={"address": account})
                path = f"/token_balances/{account}{suffix}"
                response = await self.app.query(RequestQuery(path=path))
                self.assertEqual(response.code, self.constants.OkCode)
                self.assertEqual(response.key.decode(), account)
                bds.get_token_balances.assert_awaited_once_with(
                    account, limit, offset, include_zero=include_zero
                )

    async def test_sender_history_uses_the_whole_address_before_pagination(self):
        self.app.bds_enabled = True
        self.app.bds = bds = _FakeBDS()
        for account, suffix, page in (
            ("sys/treasury", "", (100, 0)),
            ("/sys//treasury/", "/limit=3", (3, 0)),
            ("sys/limit=9", "/offset=1/limit=3", (3, 1)),
            ("sys/offset=2", "/limit=3/offset=1", (3, 1)),
        ):
            with self.subTest(account=account):
                bds.get_txs_by_sender = AsyncMock(return_value=[])
                path = f"/txs_by_sender/{account}{suffix}"
                response = await self.app.query(RequestQuery(path=path))
                self.assertEqual(response.code, self.constants.OkCode)
                self.assertEqual(response.key.decode(), account)
                bds.get_txs_by_sender.assert_awaited_once_with(account, *page)

    async def test_developer_rewards_preserve_the_whole_recipient_key(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()
        for account in ("team/treasury", "/team//treasury/", "team/limit=3"):
            with self.subTest(account=account):
                response = await self.app.query(RequestQuery(path=f"/developer_rewards/{account}"))
                self.assertEqual(response.code, self.constants.OkCode)
                self.assertEqual(json.loads(response.value)["recipient_key"], account)

    async def test_state_queries_use_bds(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()

        response = await self.app.query(RequestQuery(path="/state/currency/limit=10/offset=0"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["value"], "42")

        response = await self.app.query(RequestQuery(path="/state_history/currency.balances:alice"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["previous_change_id"], 6)

        response = await self.app.query(
            RequestQuery(path="/state_previous/currency.balances:alice")
        )
        self.assertEqual(response.code, self.constants.OkCode)
        payload = json.loads(response.value)
        self.assertEqual(payload["current_value"], "42")
        self.assertEqual(payload["previous_value"], "40")

        response = await self.app.query(RequestQuery(path="/state_for_tx/TX-CURRENT"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["tx_hash"], "TX-CURRENT")

        response = await self.app.query(RequestQuery(path="/state_for_block/12"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["block_height"], 12)

    async def test_indexed_state_reads_preserve_keys_with_slashes(self):
        self.app.bds_enabled = True
        bds = self.app.bds = _FakeBDS()
        key = "con_docs.notes:folder//notes/2026/"
        for route, suffix in (
            ("state_previous", "/limit=3"),
            ("state_history", ""),
            ("state", ""),
        ):
            with self.subTest(route=route):
                full_key = key + suffix
                response = await self.app.query(RequestQuery(path=f"/{route}/{full_key}"))
                self.assertEqual(response.code, self.constants.OkCode)
                self.assertEqual(response.key, full_key.encode())
                result = json.loads(response.value)
                row = result if route == "state_previous" else result[0]
                self.assertTrue(row["key"].startswith(full_key))

        for route, suffix, page in (
            ("state", "/limit=2/offset=3", (2, 3)),
            ("state_history", "/offset=3/limit=2", (2, 3)),
            ("state", "/offset=3", (100, 3)),
            ("state_history", "/limit=2", (2, 0)),
        ):
            with self.subTest(route=route, suffix=suffix):
                fetch = AsyncMock(return_value=[])
                setattr(bds, f"get_{route}", fetch)
                full_key = key + "limit=8/offset=9" if page == (2, 3) else key
                path = f"/{route}/{full_key}{suffix}"
                response = await self.app.query(RequestQuery(path=path))
                self.assertEqual(response.code, self.constants.OkCode)
                fetch.assert_awaited_once_with(full_key, *page)

    async def test_event_names_are_opaque_before_pagination(self):
        self.app.bds_enabled = True
        bds = self.app.bds = _FakeBDS()
        for event, suffix, limit, offset, cursor in (
            ("Order/Placed", "", 100, 0, None),
            ("Order//Placed/", "/limit=7", 7, 0, None),
            ("Order/Placed", "/offset=3", 100, 3, None),
            ("Order/Placed", "/after_id=6", 100, 0, 6),
            ("Order/after_id=9", "/limit=7/offset=3", 7, 3, None),
            ("Order/offset=9", "/after_id=6/limit=7", 7, 0, 6),
            ("after_id=17", "/offset=3/limit=7", 7, 3, None),
            ("limit=3", "", 100, 0, None),
        ):
            with self.subTest(event=event, suffix=suffix):
                bds.get_events = AsyncMock(return_value=[{"event": event}])
                path = f"/events/con_dex/{event}{suffix}"
                response = await self.app.query(RequestQuery(path=path))
                self.assertEqual(response.code, self.constants.OkCode)
                self.assertEqual(json.loads(response.value), [{"event": event}])
                bds.get_events.assert_awaited_once_with(
                    "con_dex", event, limit, offset, after_id=cursor
                )

    async def test_event_cursor_takes_precedence_over_offset(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()
        for cursor, expected_id in (
            ("", 6),
            ("/after_id=0", 1),
            ("/after_id=-1", 1),
            ("/after_id=bad", 6),
            ("/after_id=41", 42),
        ):
            with self.subTest(cursor=cursor):
                path = f"/events/currency/Transfer/offset=5{cursor}"
                response = await self.app.query(RequestQuery(path=path))
                self.assertEqual(response.code, self.constants.OkCode)
                self.assertEqual(json.loads(response.value)[0]["id"], expected_id)

    async def test_indexed_event_page_returns_only_matches_and_advances_past_other_events(self):
        self.app.bds_enabled = True
        bds = self.app.bds = _FakeBDS()

        def row(i, indexed):
            return {
                "id": i,
                "block_height": 22,
                "data_indexed": json.dumps(indexed),
                "data": '{"to":"a/b"}',
            }

        rows = [
            row(3, {"id": 7, "open": True}),
            row(4, {"id": 7, "open": True, "to": "a/b"}),
            row(5, {"id": 7, "open": False, "to": "a/b"}),
        ]
        bds.get_events = AsyncMock(return_value=rows)
        selector = ["con_demo", "My/Event", {"to": "a/b", "id": "7", "open": "True"}]
        path = "/event_page/" + json.dumps(selector).encode().hex() + "/limit=3/after_id=2"
        response = await self.app.query(RequestQuery(path=path))
        self.assertEqual(response.code, self.constants.OkCode)
        page = json.loads(response.value)
        self.assertEqual([x["id"] for x in page["items"]], [4])
        self.assertEqual(page["scanned_id"], 5)
        self.assertTrue(page["full"])
        bds.get_events.assert_awaited_once_with("con_demo", "My/Event", 3, 0, after_id=2)
        bds.get_events.return_value = [row(6, {})]
        page = json.loads((await self.app.query(RequestQuery(path=path))).value)
        self.assertEqual(page, {"items": [], "scanned_id": 6, "full": False})

    async def test_event_page_rejects_malformed_filters(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()
        for filters in [{"": "x"}, {"key": True}, {"a": "", "b": "", "c": "", "d": ""}, None]:
            selector = json.dumps(["currency", "Transfer", filters]).encode().hex()
            response = await self.app.query(RequestQuery(path="/event_page/" + selector))
            self.assertEqual(response.code, self.constants.ErrorCode)

    async def test_event_queries_use_bds(self):
        self.app.bds_enabled = True
        fake_bds = _FakeBDS()
        self.app.bds = fake_bds

        response = await self.app.query(RequestQuery(path="/events_for_tx/TX-1"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["event"], "Transfer")

        response = await self.app.query(RequestQuery(path="/events/currency/Transfer"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["contract"], "currency")

        response = await self.app.query(
            RequestQuery(path="/events/currency/Transfer/after_id=41/limit=10")
        )
        self.assertEqual(response.code, self.constants.OkCode)
        payload = json.loads(response.value)
        self.assertEqual(payload[0]["id"], 42)
        self.assertEqual(payload[0]["event"], "Transfer")

        response = await self.app.query(RequestQuery(path="/recent_events/limit=25"))
        self.assertEqual(response.code, self.constants.OkCode)
        payload = json.loads(response.value)
        self.assertTrue(payload["available"])
        self.assertEqual(payload["items"][0]["tx_hash"], "TX-RECENT")

        response = await self.app.query(
            RequestQuery(
                path=(
                    "/dex_candles/7/interval=5m/limit=25/offset=0/start=1767225600/end=1767312000"
                )
            )
        )
        self.assertEqual(response.code, self.constants.OkCode)
        payload = json.loads(response.value)
        self.assertTrue(payload["available"])
        self.assertEqual(payload["source"], "xian_pairs_v1")
        self.assertEqual(payload["pair_id"], 7)
        self.assertEqual(payload["market_id"], "7")
        self.assertEqual(payload["interval_seconds"], 300)
        self.assertEqual(payload["offset"], 0)
        self.assertEqual(payload["items"][0]["open"], "1.0")
        self.assertEqual(
            fake_bds.dex_candle_call,
            {
                "market_id": "7",
                "source": "xian_pairs_v1",
                "contract": "con_pairs",
                "interval_seconds": 300,
                "limit": 25,
                "start_time": datetime(2026, 1, 1, tzinfo=UTC),
                "end_time": datetime(2026, 1, 2, tzinfo=UTC),
            },
        )

    async def test_retired_shielded_queries_are_unavailable(self):
        for route in ("/shielded_output_tags", "/shielded_wallet_history"):
            with self.subTest(route=route):
                response = await self.app.query(RequestQuery(path=route))
                self.assertNotEqual(response.code, self.constants.OkCode)

    async def test_contract_archive_pages_skip_large_maps_and_reject_unbounded_legacy_sort(self):
        driver = self.app.client.raw_driver
        for index in range(101):
            driver.set_contract_from_source(
                f"con_archive_{index:03}", "@export\ndef read():\n    return 1\n"
            )
        for index in range(2000):
            driver.set(f"con_archive_000.items:{index}", "map payload")
        driver.commit()
        original = driver.iter_items
        map_reads = []

        def counted(*args, **kwargs):
            for key, value in original(*args, **kwargs):
                if key.startswith("con_archive_000.items:"):
                    map_reads.append(key)
                yield key, value

        with patch.object(driver, "iter_items", counted):
            legacy = await self.app.query(RequestQuery(path="/contracts/limit=1"))
            self.assertEqual(legacy.code, self.constants.ErrorCode)
            self.assertIn("contracts_page", legacy.log)
            after = None
            names = []
            for _ in range(10):
                path = "/contracts_page/limit=25" + (f"/after={after}" if after else "")
                response = await self.app.query(RequestQuery(path=path))
                self.assertEqual(response.code, self.constants.OkCode)
                page = json.loads(response.value)
                self.assertLessEqual(len(page["items"]), 25)
                names.extend(row["name"] for row in page["items"])
                after = page["next_after"]
                if after is None:
                    break
            else:
                self.fail("Contract cursor failed to finish")
        self.assertEqual(map_reads, [])
        self.assertEqual(names, sorted(set(names)))
        self.assertTrue({f"con_archive_{index:03}" for index in range(101)}.issubset(names))

    async def test_open_vote_archive_pages_bound_sparse_history_and_keep_oldest_open_vote(self):
        driver = self.app.client.raw_driver
        driver.set("validators.total_votes", 3000)
        for proposal in range(1, 3001):
            pending = proposal in (1, 3000)
            driver.set(
                f"validators.votes:{proposal}",
                {"status": "pending" if pending else "approved", "finalized": not pending},
            )
        driver.commit()
        legacy = await self.app.query(RequestQuery(path="/validators_open_votes/limit=1"))
        self.assertEqual(legacy.code, self.constants.ErrorCode)
        self.assertIn("validators_open_votes_page", legacy.log)
        cursor = None
        found = []
        for _ in range(5):
            path = "/validators_open_votes_page/limit=1" + (
                f"/cursor={cursor}" if cursor is not None else ""
            )
            response = await self.app.query(RequestQuery(path=path))
            self.assertEqual(response.code, self.constants.OkCode)
            page = json.loads(response.value)
            self.assertLessEqual(len(page["items"]), 1)
            found.extend(item["proposal_id"] for item in page["items"])
            following = page["next_cursor"]
            if following is None:
                break
            if cursor is not None:
                self.assertLess(following, cursor)
            cursor = following
        else:
            self.fail("Proposal cursor failed to finish")
        self.assertEqual(found, [3000, 1])

    async def test_dex_candles_reject_nonzero_or_invalid_offsets(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()

        for offset in ("5", "-1", "invalid"):
            with self.subTest(offset=offset):
                response = await self.app.query(
                    RequestQuery(path=f"/dex_candles/7/offset={offset}")
                )
                self.assertEqual(response.code, self.constants.ErrorCode)
                self.assertIn("next_before", response.log)
                self.assertIn("end", response.log)
        self.assertFalse(hasattr(self.app.bds, "dex_candle_call"))

    async def test_dex_candles_ignore_a_time_bound_that_is_no_date(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()

        for bound in ("soon", "253402300800", "9" * 20, "0001-01-01T00:00:00+23:59"):
            with self.subTest(bound=bound):
                response = await self.app.query(RequestQuery(path=f"/dex_candles/7/end={bound}"))
                self.assertEqual(response.code, self.constants.OkCode)
                self.assertIsNone(self.app.bds.dex_candle_call["end_time"])
        await self.app.query(RequestQuery(path="/dex_candles/7/end=1767225600.5"))
        self.assertEqual(
            self.app.bds.dex_candle_call["end_time"],
            datetime(2026, 1, 1, microsecond=500_000, tzinfo=UTC),
        )

    async def test_dex_candles_accept_omitted_or_zero_offsets(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()

        for suffix in ("", "/offset=0", "/offset=+0"):
            with self.subTest(suffix=suffix):
                response = await self.app.query(RequestQuery(path=f"/dex_candles/7{suffix}"))
                self.assertEqual(response.code, self.constants.OkCode)
                self.assertEqual(json.loads(response.value)["offset"], 0)

    async def test_contract_listing_query_is_available_without_bds(self):
        self.app.client.submit(
            CONTRACT_CODE,
            name="con_token_b",
            constructor_args={"vk": "bob"},
        )

        self.app.client.raw_driver.commit()

        response = await self.app.query(
            RequestQuery(path="/contracts/limit=10/offset=0/sort=name/order=asc")
        )
        self.assertEqual(response.code, self.constants.OkCode)
        payload = json.loads(response.value)
        contract_names = [item["name"] for item in payload["items"]]
        self.assertIn("currency", contract_names)
        self.assertIn("con_token_b", contract_names)
        self.assertEqual(payload["sort"], "name")
        self.assertEqual(payload["order"], "asc")

    async def test_state_patch_history_queries(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()

        response = await self.app.query(RequestQuery(path="/state_patches_for_block/12"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)[0]["hash"], "PATCH-12")

        response = await self.app.query(RequestQuery(path="/state_patch/PATCH-1"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(json.loads(response.value)["hash"], "PATCH-1")

        response = await self.app.query(RequestQuery(path="/state_changes_for_patch/PATCH-1"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(
            json.loads(response.value)[0]["key"],
            "currency.balances:alice",
        )

    async def test_developer_rewards_query_uses_bds(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()

        response = await self.app.query(RequestQuery(path=f"/developer_rewards/{ACCOUNT}"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "dict")
        payload = json.loads(response.value)
        self.assertEqual(payload["recipient_key"], ACCOUNT)
        self.assertEqual(payload["total_rewards"], "42.5")
        self.assertEqual(payload["tx_count"], 4)

    async def test_contract_summary_query_uses_bds(self):
        self.app.bds_enabled = True
        self.app.bds = _FakeBDS()

        response = await self.app.query(RequestQuery(path="/contract_summary/currency"))
        self.assertEqual(response.code, self.constants.OkCode)
        self.assertEqual(response.info, "dict")
        payload = json.loads(response.value)
        self.assertEqual(payload["name"], "currency")
        self.assertEqual(payload["creator"], "alice")
        self.assertEqual(payload["total_rewards"], "18.25")


if __name__ == "__main__":
    unittest.main()

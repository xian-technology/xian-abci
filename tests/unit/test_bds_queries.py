import json
import os
import unittest
from datetime import UTC, datetime
from decimal import Decimal

import asyncpg

from xian.services.bds import sql
from xian.services.bds.bds import BDS
from xian.services.bds.candles import get_candle_source_spec
from xian.services.bds.config import BdsConfig
from xian.services.bds.serializer import postgres_json, postgres_text, projected_row


def test_postgres_control_encoding_only_affects_projected_fields():
    for leading in range(5):
        prefix = "\\" * leading
        text = prefix + "\0\x010" + r"\u00010"
        wire = json.dumps({text: [text]})
        stored = postgres_json(wire)
        assert json.loads(stored) == {postgres_text(text): [postgres_text(text)]}
        assert projected_row({"result": stored, "metadata": stored}) == {
            "result": wire,
            "metadata": stored,
        }


class _FakeDb:
    def __init__(self, row):
        self.row = row
        self.fetchrow_calls: list[tuple[str, list[object]]] = []
        self.fetch_calls: list[tuple[str, list[object]]] = []

    async def fetchrow(self, query: str, args: list[object]):
        self.fetchrow_calls.append((query, args))
        return self.row

    async def fetch(self, query: str, args: list[object]):
        self.fetch_calls.append((query, args))
        return self.row


@unittest.skipUnless(os.environ.get("XIAN_TEST_BDS_DSN"), "requires PostgreSQL")
class BdsPaginationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bds = BDS(BdsConfig())
        self.bds.db.pool = await asyncpg.create_pool(
            os.environ["XIAN_TEST_BDS_DSN"], min_size=1, max_size=1
        )
        self.addAsyncCleanup(self.bds.db.close_pool)
        await self.bds.db.execute(
            """
            CREATE TEMP TABLE contracts (
                name text PRIMARY KEY, last_tx_hash text, submitted_at_block bigint,
                submitted_at timestamptz, xsc001 boolean
            );
            CREATE TEMP TABLE state (
                key text PRIMARY KEY, value jsonb, value_numeric numeric,
                last_tx_hash text, last_block_height bigint, updated_at timestamptz
            );
            INSERT INTO contracts VALUES
                ('currency', 'tx1', 1, now(), true),
                ('con_token', 'tx2', 1, now(), true),
                ('con_other', 'tx3', 1, now(), false);
            INSERT INTO state VALUES
                ('currency.balances:alice', '12.5', 12.5, 'tx4', 2, now()),
                ('con_token.balances:alice', '0', 0, 'tx5', 3, now());
            """
        )

    async def test_state_prefix_matches_literal_keys_before_pagination(self):
        await self.bds.db.execute(
            r"""
            INSERT INTO state (key) VALUES
                ('conXtoken.balances:alice'),
                ('currency.balances:alice%1'),
                ('currency.balances:alice\1');
            """
        )
        for prefix, expected in (
            ("con_token.", "con_token.balances:alice"),
            ("currency.balances:alice%", "currency.balances:alice%1"),
            ("currency.balances:alice\\", r"currency.balances:alice\1"),
        ):
            with self.subTest(prefix=prefix):
                rows = await self.bds.get_state(prefix, limit=1)
                self.assertEqual([row["key"] for row in rows], [expected])
                self.assertEqual(await self.bds.get_state(prefix, limit=1, offset=1), [])

    async def test_out_of_range_token_contract_page_preserves_total(self):
        first = await self.bds.get_token_contracts(limit=1)
        empty = await self.bds.get_token_contracts(limit=1, offset=2)

        self.assertEqual([item["contract"] for item in first["items"]], ["con_token"])
        self.assertEqual(empty["items"], [])
        self.assertEqual(first["total"], 2)
        self.assertEqual(empty["total"], 2)

    async def test_out_of_range_balance_page_preserves_filtered_total(self):
        first = await self.bds.get_token_balances("alice", limit=1)
        empty = await self.bds.get_token_balances("alice", limit=1, offset=1)
        include_zero = await self.bds.get_token_balances(
            "alice", limit=1, offset=2, include_zero=True
        )

        self.assertEqual([item["contract"] for item in first["items"]], ["currency"])
        self.assertEqual(empty["items"], [])
        self.assertEqual(first["total"], 1)
        self.assertEqual(empty["total"], 1)
        self.assertEqual(include_zero["items"], [])
        self.assertEqual(include_zero["total"], 2)


class BdsQueryTests(unittest.IsolatedAsyncioTestCase):
    def test_transaction_selectors_expose_tx_hash_without_duplicate_hash_field(self):
        selectors = [
            sql.select_transaction_by_hash(),
            sql.select_transactions_for_block_height(),
            sql.select_transactions_for_block_hash(),
            sql.select_transactions_by_sender(),
            sql.select_transactions_by_contract(),
        ]

        for selector in selectors:
            with self.subTest(selector=selector):
                self.assertIn("hash AS tx_hash", selector)
                self.assertNotIn("hash,\n        hash AS tx_hash", selector)

    def test_index_status_counts_all_transactions(self):
        query = sql.select_index_status()

        self.assertIn("(SELECT COUNT(*) FROM transactions) AS indexed_tx_count", query)
        self.assertNotIn("SELECT tx_count FROM blocks", query)

    async def test_get_developer_rewards_returns_aggregate_summary(self):
        bds = BDS(BdsConfig())
        bds.db = _FakeDb(
            {
                "recipient_key": "alice",
                "total_rewards": Decimal("12.75"),
                "reward_count": 4,
                "tx_count": 3,
                "contract_count": 2,
                "first_block_height": 10,
                "last_block_height": 14,
                "first_reward_at": datetime(2026, 1, 1, tzinfo=UTC),
                "last_reward_at": datetime(2026, 1, 2, tzinfo=UTC),
            }
        )

        result = await bds.get_developer_rewards("alice")

        self.assertEqual(
            bds.db.fetchrow_calls,
            [(sql.select_developer_rewards_summary(), ["alice"])],
        )
        self.assertEqual(result["recipient_key"], "alice")
        self.assertEqual(result["total_rewards"], Decimal("12.75"))
        self.assertEqual(result["reward_count"], 4)
        self.assertEqual(result["tx_count"], 3)
        self.assertEqual(result["contract_count"], 2)

    async def test_get_contract_summary_returns_aggregate_summary(self):
        bds = BDS(BdsConfig())
        bds.db = _FakeDb(
            {
                "name": "currency",
                "last_tx_hash": "TX-CREATE",
                "submitted_at_block": 12,
                "submitted_at": datetime(2026, 1, 1, tzinfo=UTC),
                "creator": "alice",
                "tx_count": 5,
                "total_rewards": Decimal("18.25"),
                "reward_count": 3,
                "first_block_height": 12,
                "last_block_height": 18,
                "first_reward_at": datetime(2026, 1, 1, tzinfo=UTC),
                "last_reward_at": datetime(2026, 1, 2, tzinfo=UTC),
            }
        )

        result = await bds.get_contract_summary("currency")

        self.assertEqual(
            bds.db.fetchrow_calls,
            [(sql.select_contract_summary(), ["currency"])],
        )
        self.assertEqual(result["name"], "currency")
        self.assertEqual(result["creator"], "alice")
        self.assertEqual(result["tx_count"], 5)
        self.assertEqual(result["total_rewards"], Decimal("18.25"))

    async def test_get_recent_addresses_returns_activity_rows(self):
        bds = BDS(BdsConfig())
        bds.db = _FakeDb(
            [
                {
                    "address": "alice",
                    "tx_count": 3,
                    "first_block_height": 10,
                    "first_seen": datetime(2026, 1, 1, tzinfo=UTC),
                    "last_block_height": 12,
                    "last_tx_index": 0,
                    "last_seen": datetime(2026, 1, 1, tzinfo=UTC),
                    "last_tx_hash": "TX-1",
                    "last_contract": "currency",
                    "last_function": "transfer",
                    "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
                }
            ]
        )

        result = await bds.get_recent_addresses(limit=25, offset=10)

        self.assertEqual(
            bds.db.fetch_calls,
            [(sql.select_recent_addresses(), [25, 10])],
        )
        self.assertEqual(result[0]["address"], "alice")
        self.assertEqual(result[0]["tx_count"], 3)

    async def test_get_token_balances_returns_portfolio_rows(self):
        bds = BDS(BdsConfig())
        bds.db = _FakeDb(
            [
                {
                    "contract": "currency",
                    "balance": "12.5",
                    "balance_numeric": Decimal("12.5"),
                    "last_tx_hash": "TX-1",
                    "last_block_height": 12,
                    "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
                    "token_name": '"Xian"',
                    "token_symbol": '"XIAN"',
                    "token_logo_url": '"https://example.com/xian.svg"',
                    "total_count": 1,
                }
            ]
        )

        result = await bds.get_token_balances("alice", limit=25, offset=10, include_zero=True)

        self.assertEqual(
            bds.db.fetch_calls,
            [(sql.select_token_balances(), ["alice", True, 25, 10])],
        )
        self.assertTrue(result["available"])
        self.assertEqual(result["address"], "alice")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["contract"], "currency")
        self.assertEqual(result["items"][0]["balance"], "12.5")
        self.assertEqual(result["items"][0]["name"], "Xian")
        self.assertEqual(result["items"][0]["symbol"], "XIAN")
        self.assertEqual(result["items"][0]["logo_url"], "https://example.com/xian.svg")

    async def test_token_balances_are_plain_decimal_text(self):
        for stored in ("0", "0.00000001", "0.000000000000000001", "12.5", "1" + "0" * 80):
            with self.subTest(stored=stored):
                bds = BDS(BdsConfig())
                bds.db = _FakeDb(
                    [
                        {
                            "contract": "con_token",
                            "balance": '{"__fixed__":"%s"}' % stored,
                            "balance_numeric": Decimal(stored),
                            "total_count": 1,
                        }
                    ]
                )

                [item] = (await bds.get_token_balances("alice"))["items"]

                self.assertEqual(item["balance"], stored)

    async def test_token_rows_show_stored_values_as_text(self):
        cases = [
            (None, None),
            ("null", None),
            ('""', ""),
            (r'"say \"hi\" \u00fc"', 'say "hi" ü'),
            ("7", "7"),
            ('{"a":1}', '{"a":1}'),
        ]
        for stored, shown in cases:
            with self.subTest(stored=stored):
                bds = BDS(BdsConfig())
                bds.db = _FakeDb(
                    [
                        {
                            "contract": "con_token",
                            "balance": stored,
                            "balance_numeric": None,
                            "token_name": stored,
                            "token_symbol": stored,
                            "token_logo_url": stored,
                            "total_count": 1,
                        }
                    ]
                )

                [item] = (await bds.get_token_balances("alice"))["items"]

                fields = ("balance", "name", "symbol", "logo_url")
                self.assertEqual([item[field] for field in fields], [shown] * 4)

    async def test_get_token_contracts_returns_standard_token_rows(self):
        bds = BDS(BdsConfig())
        bds.db = _FakeDb(
            [
                {
                    "contract": "currency",
                    "last_tx_hash": "TX-CREATE",
                    "submitted_at_block": 0,
                    "submitted_at": datetime(1970, 1, 1, tzinfo=UTC),
                    "token_name": '"Xian"',
                    "token_symbol": '"XIAN"',
                    "token_logo_url": '"https://example.com/xian.svg"',
                    "total_count": 1,
                }
            ]
        )

        result = await bds.get_token_contracts(limit=25, offset=10)

        self.assertEqual(
            bds.db.fetch_calls,
            [(sql.select_token_contracts(), [25, 10])],
        )
        self.assertTrue(result["available"])
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["contract"], "currency")
        self.assertEqual(result["items"][0]["name"], "Xian")
        self.assertEqual(result["items"][0]["symbol"], "XIAN")
        self.assertEqual(result["items"][0]["logo_url"], "https://example.com/xian.svg")

    async def test_get_state_previous_returns_current_and_previous_value(self):
        bds = BDS(BdsConfig())
        bds.db = _FakeDb(
            {
                "key": "currency.balances:alice",
                "current_value": "12",
                "last_change_id": 7,
                "last_tx_hash": "TX-7",
                "last_block_height": 12,
                "updated_at": datetime(2026, 1, 2, tzinfo=UTC),
                "previous_change_id": 6,
                "previous_value": "10",
                "previous_tx_hash": "TX-6",
                "previous_block_height": 11,
            }
        )

        result = await bds.get_state_previous("currency.balances:alice")

        self.assertEqual(
            bds.db.fetchrow_calls,
            [(sql.select_state_previous(), ["currency.balances:alice"])],
        )
        self.assertEqual(result["current_value"], "12")
        self.assertEqual(result["previous_value"], "10")

    async def test_get_dex_candles_returns_server_side_ohlcv_buckets(self):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        end = datetime(2026, 1, 2, tzinfo=UTC)
        bds = BDS(BdsConfig())
        bds.db = _FakeDb(
            {
                "indexed_height": 12,
                "next_before": start,
                "items": [
                    {
                        "pair_id": 7,
                        "source": "xian_pairs_v1",
                        "market_id": "7",
                        "bucket_start": datetime(2026, 1, 1, 12, tzinfo=UTC),
                        "bucket_end": datetime(2026, 1, 1, 12, 5, tzinfo=UTC),
                        "open": Decimal("1.0"),
                        "high": Decimal("1.2"),
                        "low": Decimal("0.9"),
                        "close": Decimal("1.1"),
                        "volume_token0": Decimal("42"),
                        "volume_token1": Decimal("46.2"),
                        "trade_count": 3,
                        "first_event_id": 10,
                        "last_event_id": 12,
                    }
                ],
            }
        )

        result = await bds.get_dex_candles(
            7,
            source_spec=get_candle_source_spec(),
            interval_seconds=300,
            limit=25,
            start_time=start,
            end_time=end,
        )

        self.assertEqual(
            bds.db.fetchrow_calls,
            [
                (
                    sql.select_dex_candles(),
                    [
                        "con_pairs",
                        "7",
                        300,
                        25,
                        start,
                        end,
                    ],
                )
            ],
        )
        self.assertTrue(result["available"])
        self.assertEqual(result["source"], "xian_pairs_v1")
        self.assertEqual(result["market_id"], "7")
        self.assertEqual(result["pair_id"], 7)
        self.assertEqual(result["interval_seconds"], 300)
        self.assertEqual(result["offset"], 0)
        self.assertEqual(result["indexed_height"], 12)
        self.assertEqual(result["next_before"], start)
        self.assertEqual(result["items"][0]["open"], Decimal("1.0"))


if __name__ == "__main__":
    unittest.main()

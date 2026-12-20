"""Validator VM views and bounded proposal archives on independent stores."""

import asyncio
import json

import pytest
from abci_node import local_genesis, validator_key
from native_query_helpers import history
from test_native_replay import BINARY

from xian.state_root import compute_exported_state_root

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


def with_rows(extra):
    initial = local_genesis()
    block = initial["abci_genesis"]
    rows = {row["key"]: row["value"] for row in block["genesis"]}
    rows.update(extra)
    block["genesis"] = [{"key": k, "value": v} for k, v in rows.items()]
    initial["app_hash"] = block["hash"] = compute_exported_state_root(block).hex()
    return initial


async def value(chain, path):
    reply = await chain.query("/validators_" + path)
    assert reply.code == 0
    return json.loads(reply.value) if reply.value else None


async def refused(chain, path, reason):
    reply = await chain.query("/validators_" + path)
    assert reply.code == 1
    assert reason in reply.log if reason else not reply.log


def test_validator_views_and_unbond_cursor(tmp_path):
    async def run():
        rows = {"validators.pending_unbond_heads:owner:alice": 1}
        for i in range(1, 102):
            rows[f"validators.pending_unbonds:{i}"] = {
                "owner": "alice",
                "amount": i,
                "claimed": False,
            }
            if i < 101:
                rows[f"validators.pending_unbond_links:owner:{i}:next"] = i + 1
        async with history(tmp_path, with_rows(rows)) as chain:
            assert await value(chain, "policy")
            assert await value(chain, "candidates") == []
            active = await value(chain, "active")
            assert active == [await value(chain, "validator/" + validator_key())]
            assert await value(chain, "pending_unbonds/bob") == []
            await refused(chain, "pending_unbonds/alice", "100 pending")
            first = await value(chain, "pending_unbonds_page/alice/limit=110")
            assert first["next_cursor"] == 101
            assert len(first["unbonds"]) == 100
            smallest = await value(chain, "pending_unbonds_page/alice/cursor=1/limit=0")
            assert smallest["next_cursor"] == 2
            await chain.block([])
            last = await value(chain, "pending_unbonds_page/alice/cursor=101")
            assert [v["unbond_id"] for v in last["unbonds"]] == [101]
            assert last["next_cursor"] is None
            for cursor in ["-1", "a", "0", "999"]:
                await refused(chain, "pending_unbonds_page/alice/cursor=" + cursor, "cursor")

    asyncio.run(run())


def test_validator_vote_records_keep_snapshot_order_and_legacy_voters(tmp_path):
    async def run():
        rows = {
            "validators.total_votes": 1000,
            "validators.votes:4": {"status": "pending", "member_snapshot": ["B", 2, "A"]},
            "validators.votes:3": {"status": "pending", "finalized": True},
            "validators.votes:2": {"status": "approved"},
            "validators.votes:1": {"status": "pending", "voters": ["A"], "proposal_id": -1},
            "validators.vote_records:4:B": "yes",
            "validators.vote_weights:4:B": 10,
        }
        async with history(tmp_path, with_rows(rows)) as chain:
            page = await value(chain, "open_votes_page/cursor=1000/limit=1")
            assert page["next_cursor"] == 3
            votes = await value(chain, "open_votes")
            assert [v["proposal_id"] for v in votes] == [4, 1]
            assert await value(chain, "open_votes/offset=1/limit=1") == votes[1:]
            assert await value(chain, "vote/+004") == votes[0]
            assert await value(chain, "vote/０_٤") == votes[0]
            assert await value(chain, "vote/99") is None
            await refused(chain, "vote/unknown", "")
            records = await value(chain, "vote_records/4")
            assert [v["voter"] for v in records] == ["B", "A"]
            assert [v["weight"] for v in records] == [10, 0]
            assert (await value(chain, "vote_records/1"))[0]["voter"] == "A"
            assert await value(chain, "vote_records/2") == []
            assert await value(chain, "vote_records/99") == []

    asyncio.run(run())


def test_open_vote_page_caps_sparse_scan_and_resumes_at_inclusive_cursor(tmp_path):
    async def run():
        rows = {"validators.total_votes": 1001, "validators.votes:1": {"status": "pending"}}
        async with history(tmp_path, with_rows(rows)) as chain:
            await refused(chain, "open_votes/limit=1", "archive exceeds")
            await refused(chain, "open_votes_page/cursor=1002", "beyond")
            await refused(chain, "open_votes_page/cursor=0", "positive integer")
            page = await value(chain, "open_votes_page/limit=200")
            assert page == {"items": [], "next_cursor": 1, "limit": 100}
            last = await value(chain, "open_votes_page/cursor=1/limit=0")
            assert [v["proposal_id"] for v in last["items"]] == [1]
            assert last["next_cursor"] is None
            assert last["limit"] == 1

    asyncio.run(run())

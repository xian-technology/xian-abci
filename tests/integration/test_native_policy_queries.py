"""Authenticated policy and local inventory reads on matching committed stores."""

import asyncio
import json

import pytest
from native_query_helpers import history
from test_native_genesis import fresh
from test_native_patches import ACTIVATION, genesis, inventory, propose
from test_native_read_stream import read, serving, stream
from test_native_replay import BINARY

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import RequestQuery
from xian.state_root import compute_exported_state_root

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


async def value(chain, path):
    response = await chain.query(path)
    assert response.code == 0, (path, response.log)
    return json.loads(response.value)


def test_native_early_queries_have_no_committed_policy(tmp_path):
    async def run():
        async with (
            fresh(tmp_path, genesis()) as (node, home),
            serving(home) as (server, path),
            stream(server, path, wire.ROLE_CONSENSUS),
        ):
            for route in ["/evidence_policy", "/retention_policy", "/matrict/status"]:
                request = RequestQuery(path=route)
                expected = await node.app.query(request)
                assert await read(server, path, query=request) == wire.Response(query=expected)

    asyncio.run(run())


def test_native_policy_queries_bind_committed_identity(tmp_path):
    async def run():
        async with history(tmp_path, genesis()) as chain:
            # InitChain has a root but no positive height or consensus block ID.
            assert (await chain.query("/evidence_policy")).code == 1
            assert (await chain.query("/retention_policy")).code == 1
            for route in ["retention_policy", "evidence_policy"]:
                assert (await chain.query(f"/{route}/extra")).code == 1
            assert await value(chain, "/state_patch_bundles") == []
            await chain.block([])
            retention = await value(chain, "/retention_policy")
            assert retention["height"] == "1"
            assert len(retention.pop("block_hash")) == 64
            assert retention.pop("indexed_height") is None
            assert retention == await value(chain, "/evidence_policy")

    asyncio.run(run())


def test_native_policy_queries_follow_approval_and_activation(tmp_path):
    async def run():
        bundles = inventory(6000)
        bundles[0]["uri"] = "urn:patch:zeta"
        async with history(tmp_path, genesis(), patches=bundles) as chain:
            local = await value(chain, "/state_patch_bundles")
            assert [item["patch_id"] for item in local] == ["alpha", "zeta"]
            assert local[0]["change_count"] == len(bundles[1]["changes"])
            path = f"/scheduled_state_patches/{ACTIVATION}"
            assert await value(chain, path) == []
            loaded = chain.node.app.state_patch_manager.local_bundles
            await chain.block([propose(loaded["zeta"], 0), propose(loaded["alpha"], 1)])
            for _ in range(ACTIVATION - 2):
                await chain.block([])
            approved = await value(chain, path)
            assert [item["status"] for item in approved] == ["approved", "approved"]
            previous = await value(chain, "/retention_policy")
            await chain.finalize([])
            assert await value(chain, "/retention_policy") == previous
            assert await value(chain, path) == approved
            await chain.commit()
            assert await value(chain, path) == [dict(item, status="applied") for item in approved]
            await chain.block([])
            await value(chain, "/retention_policy")
            # The stale schedule lacks a proposal ID.
            assert (await chain.query("/scheduled_state_patches/7")).code == 1
            assert (await chain.query("/scheduled_state_patches/abc")).code == 1

    asyncio.run(run())


def test_native_disabled_pool_status_and_pagination(tmp_path):
    async def run():
        async with history(tmp_path, genesis()) as chain:
            status = await value(chain, "/matrict/status")
            assert status["enabled"] is False
            for route, maximum in [("notes", 32), ("serials", 256)]:
                page = await value(chain, f"/matrict/{route}/limit={maximum}/start=0")
                assert page[route] == [] and page["next"] == 0
                for arg in ["limit=0", f"limit={maximum + 1}", "start=1", "limit=01"]:
                    assert (await chain.query(f"/matrict/{route}/{arg}")).code == 1
            for suffix in ["", "other", "status/extra", "notes/limit=1/limit=2", "notes/skip=0"]:
                assert (await chain.query(f"/matrict/{suffix}")).code == 1

    asyncio.run(run())


def test_native_schedules_report_missing_files_and_incomplete_records(tmp_path):
    async def run():
        initial = genesis()
        block = initial["abci_genesis"]
        for height in range(10, 15):
            fields = {
                "activation_height": height,
                "bundle_hash": "ab" * 32,
                "proposal_id": 1,
                "status": "approved",
            }
            if height == 11:
                del fields["proposal_id"]
            if height == 12:
                fields["bundle_hash"] = ""
            if height == 13:
                fields["activation_height"] = 42
            if height == 14:
                fields["status"] = "rejected"
            rows = {f"governance.patches:id{height}:{k}": v for k, v in fields.items()}
            rows[f"governance.scheduled_patches:{height}:id{height}"] = True
            block["genesis"].extend({"key": k, "value": v} for k, v in rows.items())
        block["hash"] = initial["app_hash"] = compute_exported_state_root(block).hex()
        async with history(tmp_path, initial) as chain:
            [item] = await value(chain, "/scheduled_state_patches/10")
            assert item["local_file_path"] is None and not item["local_bundle_available"]
            for height in (11, 12, 13):
                assert (await chain.query(f"/scheduled_state_patches/{height}")).code == 1
            assert await value(chain, "/scheduled_state_patches/14") == []
            assert await value(chain, "/scheduled_state_patches/+1_0") == [item]
            assert await value(chain, "/scheduled_state_patches/9223372036854775808") == []

    asyncio.run(run())

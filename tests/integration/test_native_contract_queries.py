"""Contract archive, metadata and source fallback on independent committed stores."""

import asyncio
import json

import pytest
from abci_node import FOUNDER, local_genesis, signed_tx
from native_query_helpers import history
from test_crash_replay import COUNTER
from test_native_replay import BINARY

from xian.state_root import compute_exported_state_root

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


async def metadata(chain, name):
    return {
        route: await chain.query(f"/contract_{route}/{name}")
        for route in ["source", "ir", "methods", "vars", "info"]
    }


def test_native_contract_deployment_changes_metadata_and_order(tmp_path):
    async def run():
        async with history(tmp_path, local_genesis()) as chain:
            currency = await metadata(chain, "currency")
            assert json.loads(currency["info"].value)["has_source"]
            before = await metadata(chain, "con_counter")
            assert not json.loads(before["info"].value)["has_source"]
            assert not before["methods"].value
            submit = signed_tx(
                FOUNDER,
                "submission",
                "submit_contract",
                {"name": "con_counter", "code": COUNTER},
                nonce=0,
                chi=150_000,
            )
            await chain.block([submit])
            after = await metadata(chain, "con_counter")
            assert b"def bump(by: int):" in after["source"].value
            assert json.loads(after["vars"].value)["variables"] == ["counter"]
            assert json.loads(after["methods"].value)["methods"][0]["name"] == "bump"
            for args in [
                "",
                "sort=name/order=asc/offset=2/limit=4",
                "sort=created_at/order=ASC",
                "sort=unknown/order=other/offset=-2/limit=0",
                "offset=" + "9" * 100,
                "limit=２/offset=٣",
            ]:
                assert (await chain.query("/contracts/" + args)).code == 0

    asyncio.run(run())


def archive(extra):
    genesis = local_genesis()
    state = genesis["abci_genesis"]
    state["genesis"].extend({"key": key, "value": value} for key, value in extra.items())
    genesis["app_hash"] = state["hash"] = compute_exported_state_root(state).hex()
    return genesis


def test_key_scans_with_slashes_keep_the_prefix_across_pages(tmp_path):
    async def run():
        prefix = "con_dex.orders:tags//雪/"
        rows = {f"{prefix}a": 1, f"{prefix}b": 2, "con_dex.orders:tags/other": 3}
        async with history(tmp_path, archive(rows)) as chain:
            path = f"/keys/{prefix}/limit=1"
            first = await chain.query(path)
            assert first.key == prefix.encode()
            page = json.loads(first.value)
            assert page["items"] == ["a"]
            second = await chain.query(f"{path}/after_hex={page['next_after_hex']}")
            assert json.loads(second.value)["items"] == ["b"]
            assert json.loads((await chain.query(f"/keys/{prefix}")).value)["items"] == ["a", "b"]
            for empty in ("/keys", "/keys/", "/keys//limit=1"):
                assert (await chain.query(empty)).code == 1

    asyncio.run(run())


def test_native_contract_archive_and_cursor_limits(tmp_path):
    async def run():
        rows = {f"con_archive_{n:03}.__source__": COUNTER for n in range(101)}
        rows.update({f"con_archive_000.map:{n}": n for n in range(1001)})
        async with history(tmp_path, archive(rows)) as chain:
            assert "contracts_page" in (await chain.query("/contracts")).log
            path = "/contracts_page/limit=25"
            names = []
            for _ in range(10):
                page = json.loads((await chain.query(path)).value)
                names.extend(item["name"] for item in page["items"])
                if page["next_after"] is None:
                    break
                path = "/contracts_page/limit=25/after=" + page["next_after"]
            assert names == sorted(set(names))
            assert "con_archive_100" in names
            encoded = await chain.query("/contracts_page/limit=0/after=con_archive_%30%30%30")
            assert json.loads(encoded.value)["items"][0]["name"] == "con_archive_001"
            for cursor in ["a.b", "%2F", "%00", "%ff", "é%ff", "%e4%80", "%e4!", "x" * 512]:
                result = await chain.query(f"/contracts_page/after={cursor}")
                assert result.code == 1 and result.log

    asyncio.run(run())


def test_native_contract_ir_preference_and_source_only_metadata(tmp_path):
    async def run():
        source = """__owner = Variable()
routes = Hash()

@construct
def seed():
    pass

def helper(value: int):
    return value

@export
def route(data: dict[str, list[int]], active: bool, now: datetime.datetime, item: "Thing", key: None):
    return data

@export(typecheck=True)
def checked():
    return helper(1)
"""
        rows = {
            "con_source.__source__": source,
            "con_source.__owner__": "",
            "con_source.__developer__": "Δ",
            "con_source.__xian_ir_v1__": "malformed",
            "con_ir.__xian_ir_v1__": json.dumps(
                {
                    "functions": [
                        {"name": "read", "visibility": "export"},
                        {"name": "seed", "visibility": "construct"},
                        {"name": "helper", "visibility": "private"},
                        {"name": "__private", "visibility": "private", "parameters": None},
                    ],
                    "global_declarations": None,
                }
            ),
        }
        async with history(tmp_path, archive(rows)) as chain:
            fallback = await metadata(chain, "con_source")
            assert json.loads(fallback["vars"].value) == {
                "variables": ["owner"],
                "hashes": ["routes"],
            }
            method, checked = json.loads(fallback["methods"].value)["methods"]
            assert checked["name"] == "checked"
            assert method["arguments"][0]["type"] == "dict[str, list[int]]"
            assert json.loads(fallback["info"].value)["owner"] is None
            ir = await metadata(chain, "con_ir")
            assert json.loads(ir["methods"].value)["methods"] == [{"name": "read", "arguments": []}]
            assert ir["vars"].code == 1
            listing = json.loads((await chain.query("/contracts")).value)
            record = next(row for row in listing["items"] if row["name"] == "con_ir")
            assert not record["has_source"]

    asyncio.run(run())


def test_native_contract_page_resumes_after_sparse_namespaces(tmp_path):
    async def run():
        rows = {f"unused_{n:04}.value": True for n in range(1000)}
        rows["z" * 511] = True
        async with history(tmp_path, archive(rows)) as chain:
            empty = await chain.query("/contracts_page/after=unused")
            page = json.loads(empty.value)
            assert page["items"] == [] and page["next_after"] == "unused_0999"
            resumed = await chain.query("/contracts_page/after=" + page["next_after"])
            assert "validators" in {r["name"] for r in json.loads(resumed.value)["items"]}
            last = await chain.query("/contracts_page/after=" + "z" * 511)
            assert json.loads(last.value)["next_after"] is None

    asyncio.run(run())


def test_native_contract_listing_accepts_exact_legacy_limit(tmp_path):
    async def run():
        genesis = local_genesis()
        existing = {
            entry["key"].partition(".")[0]
            for entry in genesis["abci_genesis"]["genesis"]
            if entry["key"].endswith((".__source__", ".__xian_ir_v1__"))
        }
        rows = {f"con_fill_{n:03}.__source__": COUNTER for n in range(100 - len(existing))}
        async with history(tmp_path, archive(rows)) as chain:
            result = await chain.query("/contracts/offset=99")
            assert json.loads(result.value)["total"] == 100

    asyncio.run(run())

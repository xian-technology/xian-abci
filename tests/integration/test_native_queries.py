"""Read the same keys on Python and native stores across the commit boundary."""

import asyncio
import json

import pytest
from abci_node import FOUNDER, local_genesis
from native_query_helpers import history
from test_native_accounts import legacy
from test_native_replay import BINARY

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")


def test_query_visibility_and_request_errors(tmp_path):
    async def run():
        async with history(tmp_path, local_genesis()) as chain:
            assert (await chain.query("/ping")).value == b'{"status":"online"}'
            assert (await chain.query("/health")).value == b"OK"
            sender = FOUNDER.public_key
            balance = f"/get/currency.balances:{sender}"
            nonce = f"/get_next_nonce/{sender}"
            before = await chain.query(balance)
            assert before.value and before.height == 0
            assert (await chain.query(nonce)).value == b"0"
            await chain.finalize([legacy(0)])
            assert await chain.query(balance) == before
            assert (await chain.query(nonce)).value == b"0"
            await chain.commit()
            assert (await chain.query(nonce, height=1)).value == b"1"
            assert (await chain.query(balance)).value != before.value
            for height, prove in [(2, False), (-1, True), (1, True)]:
                assert (await chain.query(balance, height=height, prove=prove)).code == 1
            for path in ["", "/", "/no_route", "/bds_status", "/get/missing/path", "/get/"]:
                await chain.query(path)
            assert (await chain.query("/get/_accounts.records:missing")).value == b"\0"
            assert json.loads((await chain.query("/get/__chi_minimums")).value)

    asyncio.run(run())


def test_a_path_over_one_mebibyte_is_refused_before_it_is_read(tmp_path):
    async def run():
        async with history(tmp_path, local_genesis()) as chain:
            route = "/keys/currency./"
            # Bytes count, not characters.
            for unit in ("a=b/", "ü=/"):
                size = len(unit.encode())
                longest = route + unit * (((1 << 20) - len(route)) // size)
                assert (await chain.query(longest)).code == 0
                refused = await chain.query(longest + unit)
                assert (refused.code, refused.log) == (1, "Query path exceeds 1048576 bytes")

    asyncio.run(run())


def test_keyset_cursors_resume_after_exact_storage_key(tmp_path):
    async def run():
        async with history(tmp_path, local_genesis()) as chain:
            items = []
            cursor = ""
            for _ in range(100):
                page = await chain.query(f"/keys/currency./limit=２{cursor}")
                assert page.key == b"currency." and page.info == "dict"
                result = json.loads(page.value)
                assert result["limit"] == 2
                items.extend(result["items"])
                if not result["has_more"]:
                    assert result["next_after_hex"] is None
                    break
                assert len(result["items"]) == 2
                cursor = f"/after_hex={result['next_after_hex']}"
            else:
                pytest.fail("key pagination never completed")
            assert len(items) > 2 and items == sorted(set(items))
            exact = await chain.query(f"/keys/currency./limit={len(items)}")
            assert json.loads(exact.value)["has_more"] is False
            prefix = "/keys/currency.balances:"
            for path in [prefix, f"{prefix}/limit=0", f"{prefix}/after={FOUNDER.public_key}"]:
                assert (await chain.query(path)).code == 0
            for suffix in ["after_hex=00", "after_hex=FF", "after_hex=0", "after_hex=00/after=a"]:
                assert (await chain.query(f"{prefix}/{suffix}")).code == 1

    asyncio.run(run())

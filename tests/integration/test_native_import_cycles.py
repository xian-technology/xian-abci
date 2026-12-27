"""Both applications refuse the same deployments that would close an import cycle."""

import asyncio
import random

import pytest
from abci_node import FOUNDER, signed_tx
from test_native_accounts import history
from test_native_patches import genesis
from test_native_replay import BINARY

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
NAMES = [f"con_{letter}" for letter in "abcdef"]


def deploy(nonce, name, imports):
    lines = [*(f"import {other}" for other in imports), "@export", "def read():", "    return 7"]
    arguments = {"name": name, "code": "\n".join(lines) + "\n"}
    return signed_tx(FOUNDER, "submission", "submit_contract", arguments, nonce=nonce, chi=100_000)


def reaches(graph, name, target):
    seen, todo = set(), list(graph.get(name, ()))
    while todo:
        if (imported := todo.pop()) not in seen:
            seen.add(imported)
            todo += graph.get(imported, ())
    return target in seen


def test_deployments_of_one_block_cannot_close_a_cycle(tmp_path):
    async def run():
        async with history(tmp_path, genesis()) as chain:
            driver = chain.node.app.client.raw_driver
            await chain.block(
                [
                    deploy(0, "con_a", ["con_b"]),
                    deploy(1, "con_b", ["con_a"]),
                    deploy(2, "con_b", []),
                ],
                codes=[0, 1, 0],
            )
            assert "con_a" not in driver.get("con_b.__source__")
            await chain.block([signed_tx(FOUNDER, "con_a", "read", {}, nonce=3, chi=5_000)])

    asyncio.run(run())


@pytest.mark.parametrize("seed", range(3))
def test_random_deployments_agree_with_the_graph(tmp_path, seed):
    async def run():
        choose = random.Random(seed)
        graph, nonce = {}, 0
        async with history(tmp_path, genesis()) as chain:
            for _ in range(6):
                txs, codes = [], []
                for _ in range(choose.randint(1, 4)):
                    name = choose.choice(NAMES)
                    others = [other for other in NAMES if other != name]
                    imports = choose.sample(others, choose.randint(0, 3))
                    txs.append(deploy(nonce, name, imports))
                    nonce += 1
                    allowed = name not in graph
                    allowed = allowed and not reaches({**graph, name: imports}, name, name)
                    codes.append(0 if allowed else 1)
                    if allowed:
                        graph[name] = imports
                await chain.block(txs, codes=codes)
            assert len(graph) > 2

    asyncio.run(run())

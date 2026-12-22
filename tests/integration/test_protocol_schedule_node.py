"""The Python node's protocol steps around one block (interface §3.3-§3.7):
the schedule queries, the proposal check, the finalize guard and the commit
stop. ``test_native_protocols`` runs governance and the stop against the
native app; these cover the Python-only wiring."""

import asyncio
import json

import pytest
import xian_vm_core
from abci_node import AbciNode, local_genesis, node_constants
from loguru import logger

from abci.malachite.v1.types_pb2 import (
    RequestFinalizeBlock,
    RequestQuery,
    ResponseProcessProposal,
)
from xian.execution_policy import (
    EXECUTION_POLICY_KEY,
    PROTOCOL_STOP_EXIT_CODE,
    ScheduleLimits,
    canonical_schedule_text,
    initial_schedule_text,
)
from xian.state_root import exported_state_items, merkle_root_from_items

# The local bundle's limits, which `local_genesis` stores.
GENESIS_TEXT = initial_schedule_text(ScheduleLimits(min_lead_blocks=20, cancel_cutoff_blocks=5))

STOP = (
    "the chain runs protocol 2 from height 2; this build supports protocols 1; "
    "install a release that supports protocol 2"
)


def unsupported_from_height_2() -> str:
    """The genesis schedule plus an upcoming protocol 2 from height 2."""
    schedule = json.loads(GENESIS_TEXT)
    [genesis_entry] = schedule["entries"]
    schedule["entries"].append(
        {
            "from_height": 2,
            "protocol": 2,
            "components": dict(genesis_entry["components"], gas_schedule="xvm-gas-test"),
            "proposal_id": 7,
        }
    )
    return json.dumps(schedule, separators=(",", ":"))


async def started(tmp_path, schedule=None, blocks=0, genesis=None) -> AbciNode:
    """A node after InitChain and ``blocks`` empty blocks; ``schedule`` then
    replaces its committed schedule."""
    genesis = genesis or local_genesis()
    node = await AbciNode(node_constants(tmp_path, genesis)).start()
    await node.init_chain()
    for height in range(1, blocks + 1):
        await node.finalize_block(height, [])
        await node.commit()
    if schedule is not None:
        driver = node.app.client.raw_driver
        driver.set(EXECUTION_POLICY_KEY, json.loads(schedule))
        driver.commit()
    return node


async def query(node, path):
    response = await node.app.query(RequestQuery(path=path))
    assert response.code == 0, response.log
    return response


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(
        lambda line: lines.append(line.rstrip("\n")), format="{level} {message}", level="WARNING"
    )
    yield lines
    logger.remove(sink)


def test_schedule_queries_read_committed_state(tmp_path):
    async def run():
        node = await started(tmp_path)
        try:
            schedule = await query(node, "/execution_schedule")
            assert (schedule.key, schedule.info) == (b"execution_schedule", "dict")
            # Encoded like every dict query (keys sorted); the stored text is
            # rebuilt from the object.
            assert canonical_schedule_text(json.loads(schedule.value)) == GENESIS_TEXT
            status = await query(node, "/protocol_status")
            assert (status.key, status.info) == (b"protocol_status", "dict")
            assert json.loads(status.value) == xian_vm_core.schedule_status(GENESIS_TEXT, 0)
        finally:
            await node.stop()

    asyncio.run(run())


def test_protocol_status_reports_the_upcoming_unsupported_protocol(tmp_path):
    async def run():
        node = await started(tmp_path, unsupported_from_height_2())
        try:
            status = json.loads((await query(node, "/protocol_status")).value)
            assert status["protocol"] == 1
            assert status["upgrade_required"] is True
            assert status["stop"] is None
            assert status["next_upgrade"] == {
                "from_height": 2,
                "protocol": 2,
                "supported": False,
                "proposal_id": 7,
            }
        finally:
            await node.stop()

    asyncio.run(run())


def test_a_proposal_for_a_height_this_build_cannot_run_is_rejected(tmp_path, logs):
    async def run():
        node = await started(tmp_path, blocks=1)
        try:
            assert (await node.process_proposal(2, [])).status == ResponseProcessProposal.ACCEPT
            driver = node.app.client.raw_driver
            driver.set(EXECUTION_POLICY_KEY, json.loads(unsupported_from_height_2()))
            driver.commit()
            assert (await node.process_proposal(2, [])).status == ResponseProcessProposal.REJECT
        finally:
            await node.stop()

    asyncio.run(run())
    assert f"WARNING Rejecting proposal this build cannot run: {STOP}" in logs


def test_finalize_of_a_height_this_build_cannot_run_exits_86(tmp_path, logs):
    async def run():
        node = await started(tmp_path, unsupported_from_height_2(), blocks=1)
        try:
            with pytest.raises(SystemExit) as stopped:
                await node.app._finalize_block(RequestFinalizeBlock(height=2, hash=b"\x02" * 32))
            assert stopped.value.code == PROTOCOL_STOP_EXIT_CODE == 86
        finally:
            await node.stop()

    asyncio.run(run())
    assert f"ERROR protocol stop: {STOP}" in logs


def test_commit_of_the_last_runnable_height_exits_86(tmp_path, logs):
    async def run():
        node = await started(tmp_path, unsupported_from_height_2())
        try:
            await node.finalize_block(1, [])
            with pytest.raises(SystemExit) as stopped:
                await node.commit()
            assert stopped.value.code == PROTOCOL_STOP_EXIT_CODE
            # The block is durable before the node stops.
            assert (await node.info()).last_block_height == 1
        finally:
            await node.stop()

    asyncio.run(run())
    assert f"ERROR protocol stop: {STOP}" in logs


def approved_in_block_1(proposals: dict) -> dict:
    """Genesis with ``proposals`` approved in block 1: each record plus its
    ``governance.protocol_changes:1:{id}`` marker, as the contract leaves them."""
    genesis = local_genesis()
    block = genesis["abci_genesis"]
    for proposal_id, record in proposals.items():
        for name, value in record.items():
            block["genesis"].append(
                {"key": f"governance.proposals:{proposal_id}:{name}", "value": value}
            )
        block["genesis"].append(
            {"key": f"governance.protocol_changes:1:{proposal_id}", "value": True}
        )
    genesis["app_hash"] = block["hash"] = merkle_root_from_items(exported_state_items(block)).hex()
    return genesis


def test_finalize_applies_the_approved_protocol_changes_of_its_block(tmp_path):
    components = dict(json.loads(GENESIS_TEXT)["entries"][0]["components"], gas_schedule="g")

    def upgrade(activation_height):
        return {
            "kind": "protocol_upgrade",
            "status": "approved",
            "protocol": 2,
            "activation_height": activation_height,
            "components": components,
        }

    # Too short a lead (local minimum 20), then a valid upgrade.
    genesis = approved_in_block_1({3: upgrade(20), 4: upgrade(21)})

    async def run():
        node = await started(tmp_path, genesis=genesis)
        try:
            driver = node.app.client.raw_driver
            assert driver.value_from_disk(EXECUTION_POLICY_KEY) == json.loads(GENESIS_TEXT)
            response = await node.finalize_block(1, [])
            await node.commit()
            status = [driver.get(f"governance.proposals:{i}:status") for i in (3, 4)]
            assert status == ["refused", "scheduled"]
            entries = driver.value_from_disk(EXECUTION_POLICY_KEY)["entries"]
            assert entries[-1] == {
                "from_height": 21,
                "protocol": 2,
                "components": components,
                "proposal_id": 4,
            }
            # The schedule and statuses are part of block 1's state root.
            assert response.app_hash == bytes.fromhex(driver.get("__latest_block")["hash"])
            protocol_status = json.loads((await query(node, "/protocol_status")).value)
            assert protocol_status["next_upgrade"]["from_height"] == 21
        finally:
            await node.stop()

    asyncio.run(run())

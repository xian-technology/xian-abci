"""Protocol schedules on independent Python and native stores (interface §7).

Both applications run the same genesis and blocks. Governance state is
seeded through genesis rows: a proposal record plus its
``governance.protocol_changes:{h}:{id}`` marker is exactly what an approval in
block ``h`` leaves behind, so the node step runs without the contract.
"""

import asyncio
import json
import subprocess
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import xian_vm_core
from abci_node import AbciNode, local_genesis, node_constants
from test_native_genesis import compare_rows
from test_native_read_stream import read, stream
from test_native_rejected import transfer
from test_native_replay import BINARY, NATIVE_ENV, init_home
from test_native_simulation import payment, simulate

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import (
    RequestFinalizeBlock,
    RequestProcessProposal,
    RequestQuery,
    ResponseProcessProposal,
)
from xian.constants import Constants
from xian.malachite_application import committed_checkpoint
from xian.state_root import exported_state_items, merkle_root_from_items

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")

SCHEDULE_KEY = "__execution_policy"
STOP_EXIT_CODE = 86
# A short lead and a cutoff close to it, so a test reaches both sides.
LEAD, CUTOFF = 10, 9
# The test-only protocol 2 of a `test-protocols` build (vm-core TEST_P2).
TEST_GAS_SCHEDULE = "xvm-gas-8-test-2"


def build_protocols():
    from xian.execution_policy import VM_EXECUTION_MODE

    return xian_vm_core.runtime_info(VM_EXECUTION_MODE)["supported_protocols"]


def native_version():
    result = subprocess.run(
        [BINARY, "--version"], env=NATIVE_ENV, capture_output=True, text=True, check=True
    )
    return dict(line.split(": ", 1) for line in result.stdout.splitlines()[1:])


def schedule_text(lead=LEAD, cutoff=CUTOFF):
    return xian_vm_core.initial_schedule_json(1, min_lead_blocks=lead, cancel_cutoff_blocks=cutoff)


def components(gas_schedule=TEST_GAS_SCHEDULE):
    return {**xian_vm_core.protocol_components(1), "gas_schedule": gas_schedule}


def upgrade(protocol, activation_height):
    return {
        "kind": "protocol_upgrade",
        "status": "approved",
        "protocol": protocol,
        "activation_height": activation_height,
        "components": components(),
    }


def cancel(protocol):
    return {"kind": "protocol_cancel", "status": "approved", "protocol": protocol}


def chain_genesis(schedule, approvals, extra_rows=()):
    """``approvals`` maps a block height to the proposals approved in it."""
    genesis = local_genesis()
    block = genesis["abci_genesis"]
    rows = block["genesis"]
    [row] = [row for row in rows if row["key"] == SCHEDULE_KEY]
    # The object keeps the text's field order, as genesis builders store it.
    row["value"] = json.loads(schedule)
    for height, proposals in approvals.items():
        for proposal_id, fields in proposals.items():
            for name, value in fields.items():
                rows.append({"key": f"governance.proposals:{proposal_id}:{name}", "value": value})
            rows.append(
                {"key": f"governance.protocol_changes:{height}:{proposal_id}", "value": True}
            )
    rows.extend({"key": key, "value": value} for key, value in extra_rows)
    genesis["app_hash"] = block["hash"] = merkle_root_from_items(exported_state_items(block)).hex()
    return genesis


class Chain:
    """One Python node and one `xian-replay serve` process on the same blocks."""

    def __init__(self, node, home, server, call):
        self.node = node
        self.home = home
        self.server = server
        self.call = call
        self.height = 1

    async def query(self, path, data=b""):
        request = RequestQuery(path=path, data=data)
        expected = await self.node.app.query(request)
        actual = await read(self.server, self.home / "replay.sock", query=request)
        assert actual == wire.Response(query=expected), (path, actual, expected)
        return actual.query

    async def proposal(self, txs):
        request = RequestProcessProposal(**self.node._block_fields(self.height, txs))
        expected = await self.node.app.process_proposal(request)
        assert await self.call(process_proposal=request) == wire.Response(process_proposal=expected)
        return expected.status

    async def finalize(self, txs):
        request = wire.FinalizeBlock(
            parent=committed_checkpoint(self.node.app.client.raw_driver),
            block=RequestFinalizeBlock(**self.node._block_fields(self.height, txs)),
        )
        expected = await self.node.finalize_block(self.height, txs)
        assert await self.call(finalize_block=request) == wire.Response(finalize_block=expected)
        return expected

    async def block(self, txs=()):
        assert await self.proposal(list(txs)) == ResponseProcessProposal.ACCEPT
        expected = await self.finalize(list(txs))
        checkpoint = await self.node.commit()
        assert await self.call(commit_block=self.node._commit) == wire.Response(
            commit_block=checkpoint
        )
        self.height += 1
        return expected

    def get(self, key):
        return self.node.app.client.raw_driver.get(key)

    def stored_schedule(self):
        python = self.node.app.client.raw_driver.committed_storage()[0]
        return python.get(SCHEDULE_KEY.encode()).decode()

    def status(self, proposal_id):
        return self.get(f"governance.proposals:{proposal_id}:status")

    async def stop(self):
        """Commit the last height this build can run: both applications stop."""
        with pytest.raises(SystemExit) as stopped:
            await self.node.commit()
        assert stopped.value.code == STOP_EXIT_CODE
        reply = await self.call(commit_block=self.node._commit)
        assert reply.error == f"protocol stop: {stopped.value.message}", reply
        assert await asyncio.wait_for(self.server.wait(), 10) == STOP_EXIT_CODE
        return stopped.value.message


@asynccontextmanager
async def chain(root, genesis):
    node = await AbciNode(node_constants(root, genesis)).start()
    try:
        # Keep the Unix socket path below the platform limit.
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            home = Path(directory) / "native"
            init_home(node.constants.GENESIS, home)
            server = await asyncio.create_subprocess_exec(
                BINARY, "serve", home, env=NATIVE_ENV, stderr=subprocess.PIPE
            )
            try:
                async with stream(server, home / "replay.sock", wire.ROLE_CONSENSUS) as call:
                    request = node.init_request()
                    expected = await node.app.init_chain(request)
                    assert await call(init_chain=request) == wire.Response(init_chain=expected)
                    yield Chain(node, home, server, call)
                # Both stores hold the same committed rows once the server exits.
                assert await asyncio.wait_for(server.wait(), 10) in (0, STOP_EXIT_CODE)
                compare_rows(node, home)
            finally:
                if server.returncode is None:
                    server.kill()
                    await server.wait()
    finally:
        await node.stop()


def test_version_lists_the_protocols_this_build_implements():
    version = native_version()
    assert json.loads(version["supported_protocols"]) == build_protocols()
    assert version["newest_release_protocol"] == str(xian_vm_core.NEWEST_RELEASE_PROTOCOL)
    assert version["protocol_stop_exit_code"] == str(STOP_EXIT_CODE)


def test_genesis_stores_the_canonical_schedule_text(tmp_path):
    async def run():
        async with chain(tmp_path, chain_genesis(schedule_text(), {})) as both:
            assert both.stored_schedule() == schedule_text()
            await both.query("/execution_schedule")
            status = await both.query("/protocol_status")
            assert json.loads(status.value)["upgrade_required"] is False
            await both.block()

    asyncio.run(run())


def test_a_reordered_genesis_schedule_is_refused_by_both(tmp_path):
    reordered = json.dumps(dict(reversed(json.loads(schedule_text()).items())))
    genesis = chain_genesis(reordered, {})

    async def run():
        constants = node_constants(tmp_path, genesis)
        with pytest.raises(ValueError, match="execution schedule is not in canonical form"):
            node = await AbciNode(constants).start()
            await node.init_chain()
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            home = Path(directory) / "native"
            init_home(constants.GENESIS, home)
            result = subprocess.run(
                [BINARY, home], env=NATIVE_ENV, capture_output=True, text=True, timeout=15
            )
            assert result.returncode == 1
            assert "execution schedule is not in canonical form" in result.stderr
            assert not (home / "replay.sock").exists()

    asyncio.run(run())


def test_governed_upgrades_and_cancels_write_the_same_state(tmp_path):
    approvals = {
        # Too short a lead, a valid upgrade, then a second one while it waits.
        1: {3: upgrade(2, 2), 4: upgrade(2, 11), 5: upgrade(3, 20)},
        # A cancel at the cutoff (11 - 9) removes it.
        2: {6: cancel(2)},
        # Upgrade and cancel in one block apply in proposal id order...
        3: {7: upgrade(2, 13), 8: cancel(2)},
        # ...in either order.
        4: {9: cancel(2), 10: upgrade(2, 14)},
        # A cancel after the cutoff (14 - 9) is refused; markers that are
        # not True or not approved change nothing.
        6: {11: cancel(2), 12: {**cancel(2), "status": "open"}},
    }
    # A marker that is not True is ignored.
    genesis = chain_genesis(schedule_text(), approvals, [("governance.protocol_changes:6:13", 1)])

    async def run():
        async with chain(tmp_path, genesis) as both:
            genesis_text = both.stored_schedule()
            await both.block()
            assert [both.status(i) for i in (3, 4, 5)] == ["refused", "scheduled", "refused"]
            entry = json.loads(both.stored_schedule())["entries"][-1]
            assert entry == {
                "from_height": 11,
                "protocol": 2,
                "components": components(),
                "proposal_id": 4,
            }
            assert both.stored_schedule().endswith('"proposal_id":4}]}')
            await both.block()
            assert [both.status(i) for i in (4, 6)] == ["cancelled", "applied"]
            assert both.stored_schedule() == genesis_text
            await both.block()
            assert [both.status(i) for i in (7, 8)] == ["cancelled", "applied"]
            assert both.stored_schedule() == genesis_text
            await both.block()
            assert [both.status(i) for i in (9, 10)] == ["refused", "scheduled"]
            scheduled = both.stored_schedule()
            await both.block()
            await both.block()
            assert both.status(11) == "refused"
            assert both.status(12) == "open"
            assert both.stored_schedule() == scheduled
            await both.query("/execution_schedule")
            await both.query("/protocol_status")

    asyncio.run(run())


@pytest.mark.skipif(2 in build_protocols(), reason="protocol 2 is supported by this build")
def test_both_stop_after_the_last_height_before_an_unsupported_protocol(tmp_path):
    activation = 1 + LEAD
    genesis = chain_genesis(schedule_text(), {1: {7: upgrade(2, activation)}})

    async def run():
        async with chain(tmp_path, genesis) as both:
            while both.height < activation - 1:
                await both.block()
                status = json.loads((await both.query("/protocol_status")).value)
                assert status["upgrade_required"] is True
                assert status["stop"] is None
                assert status["next_upgrade"] == {
                    "from_height": activation,
                    "protocol": 2,
                    "supported": False,
                    "proposal_id": 7,
                }
            # Committed height H-2: the next height still runs protocol 1.
            assert json.loads((await both.query("/protocol_status")).value)["protocol"] == 1
            await both.proposal([])
            await both.finalize([])
            message = await both.stop()
            assert message == (
                f"the chain runs protocol 2 from height {activation}; this build supports "
                "protocols 1; install a release that supports protocol 2"
            )
            stderr = (await both.server.stderr.read()).decode()
            assert f"protocol stop: {message}" in stderr
            # A restart on the stopped store refuses before opening the socket.
            restart = subprocess.run(
                [BINARY, both.home], env=NATIVE_ENV, capture_output=True, text=True, timeout=15
            )
            assert restart.returncode == STOP_EXIT_CODE
            assert f"protocol stop: {message}" in restart.stderr
            assert not (both.home / "replay.sock").exists()
            with pytest.raises(SystemExit) as refused:
                await AbciNode(Constants(both.home)).start()
            assert refused.value.code == STOP_EXIT_CODE

    asyncio.run(run())


async def transfer_chi(both, nonce):
    # The receipt includes half of unused chi, which can hide a one-chi change.
    quote = await simulate(both, dict(payment(), nonce=nonce))
    assert quote["status"] == 0
    result = (await both.block([transfer(nonce, chi=quote["chi_used"])])).tx_results[0]
    assert result.code == 0
    charged = json.loads(result.data)["chi_used"]
    assert charged == quote["chi_used"]
    return charged


@pytest.mark.skipif(
    2 not in build_protocols(), reason="needs test-protocols builds of vm-core and xian-replay"
)
def test_protocol_two_charges_one_more_base_chi_from_its_height(tmp_path):
    assert json.loads(native_version()["test_protocols"]) == [2]
    activation = 1 + LEAD + 1
    genesis = chain_genesis(schedule_text(), {1: {7: upgrade(2, activation)}})

    async def run():
        async with chain(tmp_path, genesis) as both:
            while both.height < activation - 1:
                await both.block()
            before = await transfer_chi(both, 0)
            after = await transfer_chi(both, 1)
            assert after == before + 1

    asyncio.run(run())

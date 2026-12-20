"""Restart the same store after hard exits at successive block boundaries.

The process that executes a transfer never gets to clean up. Only the LMDB
commit may change the next process's view of the parent.
"""

import asyncio
import json
import multiprocessing
import os
import threading
from typing import NamedTuple
from unittest.mock import patch

import pytest
from abci_node import FOUNDER, AbciNode, local_genesis, node_constants, signed_tx
from xian_accounts import Ed25519Account
from xian_vm_core import LmdbStorageError

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import RequestInfo
from xian.constants import Constants

RECIPIENT = Ed25519Account("22" * 32).public_key
EXIT_AT_BOUNDARY = 73


class Block(NamedTuple):
    reply: bytes
    commit: bytes


async def _transfer(node, height):
    tx = signed_tx(
        FOUNDER, "currency", "transfer", {"to": RECIPIENT, "amount": height}, nonce=height - 1
    )
    result = await node.finalize_block(height, [tx])
    assert result.tx_results[0].code == 0
    return result.SerializeToString(deterministic=True)


async def _check_checkpoint(app, commit, balance):
    status = await app.malachite_info(RequestInfo())
    assert status.info.last_block_height == commit.checkpoint.height
    assert status.info.last_block_app_hash == commit.checkpoint.app_hash
    assert status.committed_block_id == commit.block_id
    assert app.nonce_storage.get_nonce(FOUNDER.public_key) == commit.checkpoint.height - 1
    assert app.client.raw_driver.get(f"currency.balances:{RECIPIENT}") == balance
    assert not app.block_committed.is_set()


async def _crash_during_cancellation(node):
    # Hold the worker after the VM has written into the overlay.
    loop = asyncio.get_running_loop()
    executed = asyncio.Event()
    release = threading.Event()
    process = node.app.tx_processor.process_block

    def pause(*args, **kwargs):
        result = process(*args, **kwargs)
        loop.call_soon_threadsafe(executed.set)
        assert release.wait(10)
        return result

    with patch.object(node.app.tx_processor, "process_block", pause):
        transfer = asyncio.create_task(_transfer(node, 2))
        try:
            await asyncio.wait_for(executed.wait(), 10)
            transfer.cancel()
            await asyncio.sleep(0)
            assert not transfer.done()
            os._exit(EXIT_AT_BOUNDARY)
        finally:
            release.set()


async def _interrupt(home, boundary, parent_bytes, expected):
    node = await AbciNode(Constants(home)).start()
    parent = wire.CommitBlock.FromString(parent_bytes)
    await _check_checkpoint(node.app, parent, 1)
    if boundary == "cancelling":
        await _crash_during_cancellation(node)

    assert await _transfer(node, 2) == expected
    await _check_checkpoint(node.app, parent, 1)
    with pytest.raises(ValueError, match="awaiting Commit"):
        await _transfer(node, 2)
    if boundary == "finalized":
        os._exit(EXIT_AT_BOUNDARY)

    store = node.app.client.raw_driver._store
    if boundary == "failed":
        with patch.object(store, "commit_overlay", side_effect=LmdbStorageError("write failed")):
            with pytest.raises(LmdbStorageError, match="write failed"):
                await node.commit()
        await _check_checkpoint(node.app, parent, 1)
        os._exit(EXIT_AT_BOUNDARY)

    assert boundary == "durable"
    persist = store.commit_overlay

    def interrupt_after_write(*args, **kwargs):
        persist(*args, **kwargs)
        os._exit(EXIT_AT_BOUNDARY)

    with patch.object(store, "commit_overlay", interrupt_after_write):
        await node.commit()


def _child(*args):
    asyncio.run(_interrupt(*args))


def _crash(home, boundary, parent, expected):
    child = multiprocessing.get_context("spawn").Process(
        target=_child, args=(home, boundary, parent, expected)
    )
    child.start()
    try:
        child.join(30)
        assert child.exitcode == EXIT_AT_BOUNDARY, boundary
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        child.close()


async def _run_chain(constants, heights):
    node = await AbciNode(constants).start()
    try:
        await node.init_chain()
        blocks = []
        for height in heights:
            response = await _transfer(node, height)
            checkpoint = await node.commit()
            status = await node.app.malachite_info(RequestInfo())
            commit = wire.CommitBlock(checkpoint=checkpoint, block_id=status.committed_block_id)
            blocks.append(Block(response, commit.SerializeToString()))
        return blocks
    finally:
        await node.stop()


async def _resume(constants, committed, next_response):
    node = await AbciNode(constants).start()
    try:
        commit = wire.CommitBlock.FromString(committed)
        await _check_checkpoint(node.app, commit, 3)
        mirror = constants.STORAGE_HOME / "__latest_block.json"
        assert json.loads(mirror.read_text())["height"] == 2
        with pytest.raises(ValueError, match="expected Malachite block height 3"):
            await _transfer(node, 2)
        wrong = wire.CommitBlock(checkpoint=commit.checkpoint, block_id=b"x" * 32)
        with pytest.raises(ValueError, match="does not match"):
            await node.app.commit_decided_block(wrong)
        assert await node.app.commit_decided_block(commit) == commit.checkpoint
        await _check_checkpoint(node.app, commit, 3)
        assert await _transfer(node, 3) == next_response
        await node.commit()
        assert node.app.block_committed.is_set()
        assert node.app.client.raw_driver.get(f"currency.balances:{RECIPIENT}") == 6
        assert node.app.nonce_storage.get_nonce(FOUNDER.public_key) == 2
    finally:
        await node.stop()


def test_interrupted_transfer_recovers_once_across_process_death(tmp_path, monkeypatch):
    monkeypatch.delenv("XIAN_PERF_ENABLED", raising=False)
    genesis = local_genesis()
    control = node_constants(tmp_path / "control", genesis)
    constants = node_constants(tmp_path / "restarted", genesis)
    first, second, third = asyncio.run(_run_chain(control, [1, 2, 3]))
    assert asyncio.run(_run_chain(constants, [1])) == [first]

    mirror = constants.STORAGE_HOME / "__latest_block.json"
    for boundary in ("cancelling", "finalized", "failed", "durable"):
        _crash(constants.NODE_HOME, boundary, first.commit, second.reply)
        assert json.loads(mirror.read_text())["height"] == 1

    asyncio.run(_resume(constants, second.commit, third.reply))

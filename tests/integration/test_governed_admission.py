"""One real patch, one warmed transaction, and the same decision after restart."""

import asyncio
import json
from unittest.mock import patch

import pytest
from abci_node import (
    CHAIN_ID,
    FOUNDER,
    GENESIS_TIME,
    AbciNode,
    node_constants,
    signed_tx,
    validator_key,
)
from xian_vm_core import LmdbStorageError

from abci.malachite.v1.types_pb2 import RequestPrepareProposal, ResponseProcessProposal
from xian.fee_policy import CHI_MINIMUMS_KEY
from xian.genesis_builder import build_local_network_genesis
from xian.utils.state_patches import resolve_state_patch_dir


def _node(tmp_path):
    # A single voting member can approve a proposal with its own vote.
    genesis = build_local_network_genesis(
        chain_id=CHAIN_ID,
        founder_private_key=FOUNDER.private_key,
        validators=[
            {
                "account_public_key": FOUNDER.public_key,
                "validator_public_key_hex": FOUNDER.public_key,
            }
        ],
        genesis_time=GENESIS_TIME,
    )
    constants = node_constants(tmp_path, genesis)
    patches = resolve_state_patch_dir(constants)
    patches.mkdir(exist_ok=True)
    bundle = {
        "version": 1,
        "patch_id": "raise-minimum",
        "activation_height": 6,
        "changes": [{"key": CHI_MINIMUMS_KEY, "value": {"min_tx_chi": 5000, "bytes_per_chi": 16}}],
    }
    (patches / "raise-minimum.json").write_text(json.dumps(bundle))
    return AbciNode(constants)


async def _schedule(node):
    bundle = node.app.state_patch_manager.local_bundles["raise-minimum"]
    vote = signed_tx(
        FOUNDER,
        "governance",
        "propose_state_patch",
        {
            "patch_id": bundle.patch_id,
            "bundle_hash": bundle.bundle_hash,
            "activation_height": bundle.activation_height,
            "emergency": True,
        },
        nonce=0,
        chi=160_000,
    )
    result = await node.finalize_block(1, [vote])
    assert result.tx_results[0].code == 0
    await node.commit()
    for height in range(2, 6):
        await node.finalize_block(height, [])
        await node.commit()


async def _after_activation(node, request):
    low, exact = request.txs
    assert (await node.app.check_tx(low, recheck=True)).code != 0
    assert list((await node.app.prepare_proposal(request)).txs) == [exact]
    assert (await node.process_proposal(7, [low])).status == ResponseProcessProposal.REJECT
    assert (await node.process_proposal(7, [exact])).status == ResponseProcessProposal.ACCEPT
    result = await node.finalize_block(7, [low, exact])
    assert [receipt.code for receipt in result.tx_results] == [1, 0]
    return result.SerializeToString(deterministic=True)


async def _run(node):
    await node.start()
    try:
        await node.init_chain()
        await _schedule(node)
        kwargs = {"amount": 1, "to": validator_key()}
        low, exact = [
            signed_tx(FOUNDER, "currency", "transfer", kwargs, nonce=1, chi=chi)
            for chi in (3500, 5000)
        ]
        request = RequestPrepareProposal(txs=[low, exact], max_tx_bytes=len(low) + len(exact))
        assert (await node.app.check_tx(low)).code == 0
        assert list((await node.app.prepare_proposal(request)).txs) == [low]
        await node.finalize_block(6, [])
        with patch.object(
            node.app.client.raw_driver._store,
            "commit_overlay",
            side_effect=LmdbStorageError("retry"),
        ):
            with pytest.raises(LmdbStorageError, match="retry"):
                await node.commit()
        assert (await node.app.check_tx(low, recheck=True)).code == 0
        assert list((await node.app.prepare_proposal(request)).txs) == [low]
        await node.commit()

        # Finalize once with a warm cache, then replay on the newly opened store.
        warm = await _after_activation(node, request)
        await node.stop()
        await node.start()
        assert await _after_activation(node, request) == warm
        await node.commit()
        assert node.app.nonce_storage.get_nonce(FOUNDER.public_key) == 1
        assert (
            node.app.client.raw_driver.value_from_disk("currency.balances:" + validator_key()) == 1
        )
    finally:
        if node.app is not None:
            await node.stop()


def test_governed_minimum_applies_only_after_commit_even_for_warm_admission(
    tmp_path, quiet_node_logs
):
    asyncio.run(_run(_node(tmp_path)))

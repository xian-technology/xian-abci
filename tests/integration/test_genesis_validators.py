"""Malachite must initialize with the validator set from application state."""

import asyncio
import base64

import pytest
from abci_node import AbciNode, local_genesis, node_constants, validator_key


async def _init_chain(root, genesis):
    node = await AbciNode(node_constants(root, genesis)).start()
    try:
        return await node.app.init_chain(node.init_request())
    finally:
        await node.stop()


def test_init_chain_returns_the_validator_set_of_genesis_state(tmp_path):
    response = asyncio.run(_init_chain(tmp_path, local_genesis()))
    assert {v.pub_key.ed25519.hex(): v.power for v in response.validators} == {validator_key(): 10}


def test_wrong_genesis_validator_is_rejected(tmp_path):
    genesis = local_genesis()
    other = bytes.fromhex(validator_key(bytes([9]) * 32))
    genesis["validators"][0]["pub_key"]["value"] = base64.b64encode(other).decode()
    with pytest.raises(ValueError, match="validators disagree"):
        asyncio.run(_init_chain(tmp_path, genesis))

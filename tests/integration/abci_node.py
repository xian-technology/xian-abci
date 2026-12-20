"""A real Xian node driven through its Malachite request handlers: a genesis built
by the genesis builder, signed transactions and the request sequence
Malachite sends (InitChain, Info, FinalizeBlock, Commit). A node can be
stopped and started again on the same home, as after a crash."""

from __future__ import annotations

import hashlib
import logging
import shutil
from pathlib import Path

import pytest
from google.protobuf.timestamp_pb2 import Timestamp
from loguru import logger
from xian_accounts import Ed25519Account

from abci.malachite.v1 import application_pb2 as native
from abci.malachite.v1.types_pb2 import RequestFinalizeBlock, RequestInfo, RequestProcessProposal
from xian.constants import Constants
from xian.genesis_builder import build_local_network_genesis, write_genesis_block
from xian.malachite_application import committed_checkpoint
from xian.utils.encoding import canonical_json_text, encode_transaction_bytes

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/node"
CHAIN_ID = "xian-abci-node-test-1"
GENESIS_TIME = "2026-11-15T00:00:00Z"
FOUNDER = Ed25519Account("11" * 32)
VALIDATOR_SEED = bytes([7]) * 32


def validator_key(seed: bytes = VALIDATOR_SEED) -> str:
    return Ed25519Account(seed.hex()).public_key


def local_genesis() -> dict:
    public_key = validator_key()
    return build_local_network_genesis(
        chain_id=CHAIN_ID,
        founder_private_key="11" * 32,
        validators=[
            {
                "account_public_key": public_key,
                "name": "validator-1",
                "power": 10,
                "validator_public_key_hex": public_key,
            }
        ],
        genesis_time=GENESIS_TIME,
    )


def node_constants(root: Path, genesis: dict) -> type[Constants]:
    home = root / ".xian"
    shutil.copytree(FIXTURE, home)
    write_genesis_block(home / "config/genesis.json", genesis)

    class NodeConstants(Constants):
        NODE_HOME = home
        XIAN_CONFIG = home / "config/xian.toml"
        GENESIS = home / "config/genesis.json"
        STORAGE_HOME = home / "xian"

    return NodeConstants


def signed_tx(
    account: Ed25519Account,
    contract: str,
    function: str,
    kwargs: dict,
    *,
    nonce: int,
    chi: int = 50_000,
) -> bytes:
    payload = {
        "chain_id": CHAIN_ID,
        "chi_supplied": chi,
        "contract": contract,
        "function": function,
        "kwargs": kwargs,
        "nonce": nonce,
        "sender": account.public_key,
    }
    signature = account.sign_msg(canonical_json_text(payload))
    return encode_transaction_bytes(
        canonical_json_text({"metadata": {"signature": signature}, "payload": payload})
    )


class AbciNode:
    """One node home; ``start``/``stop`` open and close its application."""

    def __init__(self, constants: type[Constants]):
        self.constants = constants
        self.app = None

    async def start(self) -> "AbciNode":
        from xian.xian_abci import Xian

        self.app = await Xian.create(constants=self.constants)
        return self

    async def stop(self) -> None:
        await self.app.close()
        self.app = None

    def init_request(self):
        from node_requests import init_request

        return init_request(self.app.genesis)

    async def init_chain(self) -> bytes:
        return (await self.app.init_chain(self.init_request())).app_hash

    async def info(self):
        return await self.app.info(RequestInfo())

    @staticmethod
    def _block_fields(height: int, txs: list[bytes]):
        return {
            "txs": txs,
            "height": height,
            "time": Timestamp(seconds=1_794_700_800 + height),
            "hash": hashlib.sha256(f"block-{height}".encode()).digest(),
        }

    async def process_proposal(self, height: int, txs: list[bytes]):
        return await self.app.process_proposal(
            RequestProcessProposal(**self._block_fields(height, txs))
        )

    async def finalize_block(self, height: int, txs: list[bytes]):
        request = RequestFinalizeBlock(**self._block_fields(height, txs))
        parent = committed_checkpoint(self.app.client.raw_driver)
        result = await self.app.finalize_decided_block(
            native.FinalizeBlock(parent=parent, block=request)
        )
        self._commit = native.CommitBlock(
            checkpoint=native.Checkpoint(height=height, app_hash=result.app_hash),
            block_id=request.hash,
        )
        return result

    async def commit(self):
        return await self.app.commit_decided_block(self._commit)


def block_digest(response) -> tuple:
    """What Malachite keeps of a FinalizeBlock response: the app hash, the
    deterministic receipt fields and the validator updates."""
    return (
        response.app_hash,
        [(result.code, result.data, result.gas_used) for result in response.tx_results],
        [(update.pub_key.ed25519, update.power) for update in response.validator_updates],
    )


@pytest.fixture
def quiet_node_logs():
    """A node logs every block; tests that run many keep the output short."""
    logging.disable(logging.CRITICAL)
    logger.disable("xian")
    yield
    logger.enable("xian")
    logging.disable(logging.NOTSET)

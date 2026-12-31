"""Validate the Malachite application handoff and its durable boundary."""

import json
from collections.abc import Sequence

from contracting.storage.keys import XIAN_VM_V1_IR_KEY
from xian_vm_core import schedule_check_genesis, validate_module_ir_json

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import RequestInitChain, ValidatorUpdate
from xian.constants import Constants
from xian.evidence_policy import (
    EVIDENCE_POLICY_KEY,
    EvidencePolicy,
    evidence_checkpoint_height,
    genesis_time_nanos,
)
from xian.execution_policy import EXECUTION_POLICY_KEY, VM_EXECUTION_MODE, schedule_text
from xian.fee_policy import CHI_RATE_KEY, validated_chi_rate
from xian.utils.block import (
    get_committed_latest_block,
    stage_genesis_state,
    stage_latest_block,
    try_write_latest_block,
)
from xian.validator_keys import ValidatorSuite

MAX_RECHECK_TRANSACTIONS = 16


def committed_block_id(driver) -> bytes:
    marker = driver.value_from_disk(Constants.LATEST_BLOCK_KEY) or {}
    value = bytes.fromhex(marker.get("consensus_block_id", ""))
    if value and len(value) != 32:
        raise ValueError("invalid committed Malachite block ID")
    return value


def committed_checkpoint(driver) -> wire.Checkpoint:
    marker = get_committed_latest_block(driver)
    return wire.Checkpoint(height=marker["height"], app_hash=bytes.fromhex(marker["hash"]))


def check_parent(driver, parent: wire.Checkpoint) -> None:
    if len(parent.app_hash) != 32 or parent != committed_checkpoint(driver):
        raise ValueError("Malachite checkpoint disagrees with committed application state")


def expected_commit(app, request: wire.CommitBlock) -> wire.Checkpoint:
    checkpoint = request.checkpoint
    if not checkpoint.height or len(request.block_id) != 32:
        raise ValueError("invalid Malachite commit checkpoint")

    block_meta = app.current_block_meta
    if block_meta is None:
        driver = app.client.raw_driver
        expected = wire.CommitBlock(
            checkpoint=committed_checkpoint(driver), block_id=committed_block_id(driver)
        )
    else:
        expected = wire.CommitBlock(
            checkpoint=wire.Checkpoint(height=block_meta["height"], app_hash=app.merkle_root_hash),
            block_id=bytes.fromhex(block_meta["hash"]),
        )
    if request != expected:
        raise ValueError(
            "Malachite commit does not match the finalized block or committed checkpoint"
        )
    return checkpoint


def validate_genesis(genesis: dict) -> None:
    if evidence_checkpoint_height(genesis["abci_genesis"]) != 0:
        raise ValueError("Malachite requires a fresh genesis at application height zero")
    ValidatorSuite.from_genesis(genesis)
    if len(bytes.fromhex(genesis["abci_genesis"].get("hash", ""))) != 32:
        raise ValueError("Malachite genesis requires a 32-byte application state root")


def validate_committed_state(latest: dict, root: bytes, genesis: dict) -> None:
    if not latest["hash"]:
        return
    if bytes.fromhex(latest["hash"]) != root:
        raise ValueError("committed Malachite state root disagrees with the application marker")
    if latest["height"] == 0:
        validate_genesis_checkpoint(root, latest["nanos"], genesis)


def validate_genesis_checkpoint(root: bytes, nanos: int, genesis: dict) -> None:
    if nanos != genesis_time_nanos(genesis["genesis_time"]) or root != bytes.fromhex(
        genesis["abci_genesis"]["hash"]
    ):
        raise ValueError("committed Malachite genesis disagrees with the genesis file")


def validate_checkpoint_submission(read) -> None:
    """Check that the node can open the checkpoint's own submission contract."""
    ir = read(f"submission.{XIAN_VM_V1_IR_KEY}")
    if not isinstance(ir, str):
        raise ValueError("checkpoint requires submission contract IR")
    try:
        validate_module_ir_json(ir)
    except ValueError as exc:
        raise ValueError(f"invalid submission contract IR: {exc}") from exc
    module = json.loads(ir)
    if module["vm_profile"] != VM_EXECUTION_MODE or module["module_name"] != "submission":
        raise ValueError("checkpoint has the wrong submission contract module or VM profile")


def block_request_error(driver, req) -> str | None:
    latest = get_committed_latest_block(driver)
    if not latest["hash"]:
        return "Malachite block received before InitChain"
    expected_height = latest["height"] + 1
    if req.height != expected_height:
        return f"expected Malachite block height {expected_height}, got {req.height}"
    if len(req.hash) != 32 or not req.HasField("time"):
        return "Malachite block requires a 32-byte hash and a timestamp"
    try:
        req.time.ToJsonString()
    except ValueError:
        return "Malachite block time is outside the protobuf timestamp domain"
    if req.time.ToNanoseconds() <= latest["nanos"]:
        return "Malachite block time must advance past the committed parent"
    return None


def _powers(validators: Sequence[ValidatorUpdate], suite: ValidatorSuite) -> dict[bytes, int]:
    powers = {}
    for update in validators:
        key = update.pub_key
        if key.WhichOneof("sum") != suite.proto_name:
            raise ValueError("Malachite consensus validator key type disagrees with genesis")
        raw = getattr(key, suite.proto_name)
        if len(raw) != suite.size or update.power <= 0:
            raise ValueError("invalid Malachite consensus validator key or power")
        powers[raw] = update.power
    if not powers or len(powers) != len(validators):
        raise ValueError("empty or duplicate Malachite consensus validators")
    return powers


def _validate_request(
    req: RequestInitChain, genesis: dict, suite: ValidatorSuite
) -> dict[bytes, int]:
    if req.chain_id != genesis["chain_id"] or req.initial_height != 1:
        raise ValueError("Malachite InitChain must match the genesis chain ID and first height")
    if list(req.consensus_params.validator.pub_key_types) != [suite.key_type]:
        raise ValueError("Malachite InitChain must use the consensus key type from genesis")

    declared = [
        ValidatorUpdate(
            pub_key=suite.proto_key(suite.decode_json(v["pub_key"])), power=int(v["power"])
        )
        for v in genesis["validators"]
    ]
    expected = _powers(declared, suite)
    if _powers(req.validators, suite) != expected:
        raise ValueError("Malachite InitChain consensus validators disagree with genesis")
    return expected


def _matching_validators(
    validators: list[ValidatorUpdate], expected: dict[bytes, int], suite: ValidatorSuite
) -> list[ValidatorUpdate]:
    if _powers(validators, suite) != expected:
        raise ValueError("Malachite genesis consensus validators disagree with application state")
    return validators


def initialize(app, req: RequestInitChain, *, nanos: int) -> tuple[bytes, list[ValidatorUpdate]]:
    suite = ValidatorSuite.from_genesis(app.genesis)
    expected = _validate_request(req, app.genesis, suite)
    block = app.genesis["abci_genesis"]
    root = bytes.fromhex(block["hash"])
    driver = app.client.raw_driver
    latest = get_committed_latest_block(driver)
    if latest["height"] != 0:
        raise ValueError("Malachite InitChain is only valid before the first block")
    if latest["hash"]:
        validate_committed_state(latest, app.state_root_cache.root_hash, app.genesis)
        return root, _matching_validators(
            app.validator_handler.genesis_validators(), expected, suite
        )
    return root, _commit_genesis(app, expected, root, suite, nanos=nanos)


def _commit_genesis(
    app, expected: dict[bytes, int], root: bytes, suite: ValidatorSuite, *, nanos: int
) -> list[ValidatorUpdate]:
    driver = app.client.raw_driver

    # ContractingClient can install local helpers before InitChain. Genesis
    # replaces that state and commits its marker in the same LMDB write.
    driver.flush_full()
    try:
        stage_genesis_state(driver, app.genesis["abci_genesis"])
        # Rewards apply last. Check the effective settings before making a
        # genesis durable that could fail on restart or the first paid call.
        schedule_check_genesis(schedule_text(driver.get(EXECUTION_POLICY_KEY)))
        validated_chi_rate(driver.get(CHI_RATE_KEY))
        evidence = EvidencePolicy.from_state(driver.get(EVIDENCE_POLICY_KEY))
        if evidence != app.genesis_evidence_policy:
            raise ValueError("staged evidence policy disagrees with genesis")
        validators = _matching_validators(
            app.validator_handler.genesis_validators(committed=False), expected, suite
        )
        if app.state_root_cache.rebuild_from_driver(driver) != root:
            raise ValueError("genesis state root does not match abci_genesis.hash")
        latest = stage_latest_block(driver, block_hash=root, height=0, nanos=nanos)
        driver.commit()
    except Exception:
        driver.rollback()
        app.state_root_cache.rebuild_from_driver(driver)
        raise

    app.refresh_tx_fee_policy()
    try_write_latest_block(latest, driver.storage_home)
    return validators

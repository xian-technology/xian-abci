"""Signed governance cutovers on independent Python and native replay stores."""

import asyncio
import json

import pytest
from abci_node import CHAIN_ID, FOUNDER, GENESIS_TIME, signed_tx
from test_native_accounts import history
from test_native_replay import BINARY, replica

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import RequestFinalizeBlock, RequestInfo
from xian.constants import Constants
from xian.evidence_policy import DAY_NS, EVIDENCE_POLICY_KEY, UNBONDING_PERIOD_KEY
from xian.fee_policy import CHI_MINIMUMS_KEY, FEE_POLICY_KEY
from xian.genesis_builder import build_local_network_genesis
from xian.malachite_application import committed_checkpoint
from xian.utils.state_patches import resolve_state_patch_dir

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
ACTIVATION = 6
SOURCE = """current = Variable()
obsolete = Variable()

@construct
def seed():
    obsolete.set("old")

@export
def update():
    current.set(11)
"""


def genesis():
    member = FOUNDER.public_key
    return build_local_network_genesis(
        chain_id=CHAIN_ID,
        founder_private_key=FOUNDER.private_key,
        validators=[{"account_public_key": member, "validator_public_key_hex": member}],
        genesis_time=GENESIS_TIME,
    )


def inventory(cap):
    # File and proposal order both differ from the governed patch ID order.
    return [
        {
            "version": 1,
            "patch_id": "zeta",
            "activation_height": ACTIVATION,
            "changes": [
                {"key": UNBONDING_PERIOD_KEY, "value": 2},
                {
                    "key": FEE_POLICY_KEY,
                    "value": {
                        "tx_fee_mode": "free_metered",
                        "max_tx_chi": cap,
                        "max_block_chi": 60_000,
                    },
                },
                {"key": "governance.scheduled_patches:7:stale", "value": True},
                {"key": "governance.patches:stale:status", "value": "applied"},
                {"key": "governance.scheduled_patches:7:disabled", "value": False},
                {"key": "governance.patches:disabled:status", "value": "approved"},
            ],
        },
        {
            "version": 1,
            "chain_id": CHAIN_ID,
            "patch_id": "alpha",
            "summary": "Mise à jour 🧪",
            "activation_height": ACTIVATION,
            "changes": [
                {"key": UNBONDING_PERIOD_KEY, "value": 45},
                {"key": "con_cutover.obsolete", "value": None},
                {
                    "key": "con_cutover.__source__",
                    "value": SOURCE.replace("11", "77"),
                    "comment": "upgrade",
                },
                {
                    "key": "con_cutover.meta",
                    "value": {"z": [True, None], "a": {"b": {"__big_int__": str(10**30)}, "a": 1}},
                },
                {"key": CHI_MINIMUMS_KEY, "value": {"min_tx_chi": 5000, "bytes_per_chi": 16}},
            ],
        },
    ]


def install(chain, bundles):
    # Use equivalent JSON with different object order, whitespace and Unicode escapes.
    python = resolve_state_patch_dir(chain.node.constants)
    native = resolve_state_patch_dir(Constants(chain.home))
    for directory, options in (
        (python, {"sort_keys": True}),
        (native, {"ensure_ascii": False, "indent": 2}),
    ):
        directory.mkdir(exist_ok=True)
        for index, bundle in enumerate(bundles):
            path = directory / f"{index}.json"
            if bundle is None:
                path.unlink()
                continue
            path.write_text(json.dumps(bundle, **options), encoding="utf-8")
    chain.node.app.state_patch_manager.load_patches(python)


def propose(bundle, nonce):
    return signed_tx(
        FOUNDER,
        "governance",
        "propose_state_patch",
        {
            "patch_id": bundle.patch_id,
            "bundle_hash": bundle.bundle_hash,
            "activation_height": ACTIVATION,
            "emergency": True,
        },
        nonce=nonce,
        chi=160_000,
    )


async def prepare(chain, bundles, late=None):
    install(chain, bundles)
    loaded = chain.node.app.state_patch_manager.local_bundles
    deploy = signed_tx(
        FOUNDER,
        "submission",
        "submit_contract",
        {"name": "con_cutover", "code": SOURCE},
        nonce=2,
        chi=150_000,
    )
    await chain.block([propose(loaded["zeta"], 0), propose(loaded["alpha"], 1), deploy])
    if late is not None:
        arguments = {"name": "con_late", "code": late}
        await chain.block(
            [signed_tx(FOUNDER, "submission", "submit_contract", arguments, nonce=3, chi=150_000)]
        )
    while chain.height < ACTIVATION:
        await chain.block([])
    assert chain.node.app.client.raw_driver.get("con_cutover.obsolete") == "old"
    for patch_id in loaded:
        assert (
            chain.node.app.client.raw_driver.get(f"governance.patches:{patch_id}:status")
            == "approved"
        )


async def refuses(chain, txs, error, reason):
    node = chain.node
    parent = committed_checkpoint(node.app.client.raw_driver)
    request = wire.FinalizeBlock(
        parent=parent, block=RequestFinalizeBlock(**node._block_fields(chain.height, txs))
    )
    with pytest.raises(error, match=reason):
        await node.finalize_block(chain.height, txs)
    assert committed_checkpoint(node.app.client.raw_driver) == parent
    async with replica(chain.home) as (call, process):
        info = await node.app.malachite_info(RequestInfo())
        assert await call(info=RequestInfo()) == wire.Response(info=info)
        assert (await call(finalize_block=request)).error
    assert process.returncode != 0


def update(nonce, chi):
    return signed_tx(FOUNDER, "con_cutover", "update", {}, nonce=nonce, chi=chi)


def test_native_patch_activation_and_retry(tmp_path):
    async def run():
        async with history(tmp_path, genesis()) as chain:
            bundles = inventory(6000)
            await prepare(chain, bundles)
            txs = [update(3, 4999)]
            # Missing and mismatched inventory stop at activation, preserving the parent.
            install(chain, [None, bundles[1]])
            await refuses(chain, txs, FileNotFoundError, "missing local state patch bundle.*zeta")
            install(chain, inventory(6001))
            await refuses(chain, txs, ValueError, "bundle hash mismatch")
            install(chain, bundles)
            interrupted = await chain.interrupted(txs)
            assert await chain.block(txs) == interrupted
            driver = chain.node.app.client.raw_driver
            assert driver.get("con_cutover.current") == 11
            assert "con_cutover.obsolete" not in driver.keys_from_disk()
            assert driver.get("con_cutover.meta") == {"a": {"a": 1, "b": 10**30}, "z": [True, None]}
            assert driver.get(UNBONDING_PERIOD_KEY) == 2
            assert driver.get(EVIDENCE_POLICY_KEY)["target_max_age_duration"] == 46 * DAY_NS
            for patch_id in ("alpha", "zeta"):
                assert driver.get(f"governance.patches:{patch_id}:status") == "applied"
            # Neither a previously applied record nor a disabled schedule requires a local file.
            assert driver.get("governance.scheduled_patches:7:stale") is True
            await chain.block([update(4, 5000)], rejected=[[update(4, 4999)], [update(4, 6001)]])
            assert driver.get("con_cutover.current") == 77

    asyncio.run(run())


def test_native_patch_rejects_conflicting_effective_limits(tmp_path):
    async def run():
        async with history(tmp_path, genesis()) as chain:
            # Each bundle alone is valid. The second cap conflicts only with the
            # first bundle's new minimum, which is still in the block overlay.
            await prepare(chain, inventory(4999))
            await refuses(chain, [update(3, 4999)], ValueError, "min_tx_chi exceeds max_tx_chi")

    asyncio.run(run())


def test_native_patch_refuses_a_checkpoint_queue_the_next_block_cannot_read(tmp_path):
    async def run():
        async with history(tmp_path, genesis()) as chain:
            # The value alone is valid. Only the state shows that no job 4 exists.
            bundles = inventory(6000)
            bundles[1]["changes"].append({"key": "time_checkpoints.queue_head", "value": 4})
            await prepare(chain, bundles)
            await refuses(chain, [update(3, 4999)], RuntimeError, "time-checkpoint")

    asyncio.run(run())


def test_native_patch_refuses_a_staking_clock_the_next_block_cannot_read(tmp_path):
    async def run():
        async with history(tmp_path, genesis()) as chain:
            # The value alone is valid. Only the state shows that no job 4 exists.
            bundles = inventory(6000)
            head = {"key": "validator_penalties.time_anchor_head", "value": 4}
            bundles[1]["changes"].append(head)
            await prepare(chain, bundles)
            await refuses(chain, [update(3, 4999)], RuntimeError, "time-anchor")

    asyncio.run(run())


def test_native_patch_that_would_close_an_import_cycle_is_rejected(tmp_path):
    async def run():
        async with history(tmp_path, genesis()) as chain:
            source = "import con_late\n" + SOURCE.replace("11", "77")
            changes = {
                "alpha": {"key": "con_cutover.__source__", "value": source},
                "zeta": {"key": "con_cutover.current", "value": 5},
            }
            bundles = [
                {
                    "version": 1,
                    "patch_id": patch_id,
                    "activation_height": ACTIVATION,
                    "changes": [change],
                }
                for patch_id, change in changes.items()
            ]
            # Allowed, because the voted code is not there yet.
            late = "import con_cutover\n@export\ndef read():\n    return 1\n"
            await prepare(chain, bundles, late=late)
            interrupted = await chain.interrupted([])
            assert await chain.block([]) == interrupted
            driver = chain.node.app.client.raw_driver
            assert driver.get("governance.patches:alpha:status") == "rejected"
            assert driver.get("governance.patches:zeta:status") == "applied"
            assert driver.get("con_cutover.current") == 5
            await chain.block([update(4, 50_000)])
            assert driver.get("con_cutover.current") == 11

    asyncio.run(run())

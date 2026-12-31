import asyncio
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from abci_node import CHAIN_ID, FOUNDER, local_genesis, signed_tx
from google.protobuf.timestamp_pb2 import Timestamp
from node_requests import init_request
from pqcrypto.sign import ml_dsa_65
from xian_accounts import Ed25519Account
from xian_vm_core import LmdbStorageError

from abci.malachite.v1 import application_pb2 as native
from abci.malachite.v1.types_pb2 import (
    CheckTxType,
    RequestCheckTx,
    RequestFinalizeBlock,
    RequestInfo,
    RequestProcessProposal,
    RequestQuery,
    ResponseProcessProposal,
)
from abci.malachite_server import _ADMISSION_METHODS, MalachiteApplicationServer
from abci.utils import read_message, write_message
from xian.constants import Constants
from xian.genesis_builder import build_local_network_genesis, write_genesis_block
from xian.utils.block import stage_latest_block
from xian.xian_abci import Xian


def make_genesis(home, genesis=None):
    if genesis is None:
        genesis = local_genesis()
    path = home / "config/genesis.json"
    path.parent.mkdir(parents=True)
    write_genesis_block(path, genesis)
    return genesis


def test_genesis_is_atomic_and_repeatable_across_application_restarts(tmp_path):
    genesis = make_genesis(tmp_path)
    constants = Constants(tmp_path)

    async def run():
        app = await Xian.create(constants)
        try:
            req = init_request(genesis)
            assert not app.metrics_service.config.enabled
            assert (await app.info(RequestInfo())).last_block_app_hash == b""
            assert (await app.malachite_info(RequestInfo())).time_nanos == 0
            first = await app.init_chain(req)
            assert first.app_hash.hex() == genesis["abci_genesis"]["hash"]
        finally:
            await app.close()

        app = await Xian.create(constants)
        try:
            info = await app.info(RequestInfo())
            assert info.last_block_height == 0
            assert info.last_block_app_hash == first.app_hash
            assert (await app.malachite_info(RequestInfo())).time_nanos == req.time.ToNanoseconds()
            assert await app.init_chain(req) == first
        finally:
            await app.close()

    asyncio.run(run())


def test_ml_dsa_init_chain_rejects_another_validator_and_commits_the_configured_key(tmp_path):
    founder = Ed25519Account.generate()
    public_key, _ = ml_dsa_65.generate_keypair()
    genesis = make_genesis(
        tmp_path,
        build_local_network_genesis(
            chain_id=CHAIN_ID,
            founder_private_key=founder.private_key,
            validators=[
                {
                    "account_public_key": founder.public_key,
                    "validator_public_key_hex": public_key.hex(),
                    "validator_key_type": "ml_dsa_65",
                }
            ],
            contracts_dir=Path(__file__).resolve().parents[3] / "xian-configs/contracts",
        ),
    )

    async def run():
        app = await Xian.create(Constants(tmp_path))
        try:
            wrong = init_request(genesis)
            wrong.validators[0].pub_key.mldsa65 = ml_dsa_65.generate_keypair()[0]
            with pytest.raises(ValueError, match="validators disagree"):
                await app.init_chain(wrong)
            assert (await app.info(RequestInfo())).last_block_app_hash == b""

            expected = init_request(genesis)
            accepted = await app.init_chain(expected)
            assert accepted.app_hash.hex() == genesis["abci_genesis"]["hash"]
            assert accepted.validators == expected.validators
            assert accepted.validators[0].pub_key.mldsa65 == public_key
            assert await app.init_chain(expected) == accepted
        finally:
            await app.close()

    asyncio.run(run())


def test_wrong_consensus_request_leaves_genesis_uninitialized(tmp_path):
    genesis = make_genesis(tmp_path)

    async def run():
        app = await Xian.create(Constants(tmp_path))
        try:
            req = init_request(genesis)
            req.chain_id = "different-chain"
            with pytest.raises(ValueError, match="genesis chain ID"):
                await app.init_chain(req)
            req.chain_id = CHAIN_ID
            req.initial_height = 2
            with pytest.raises(ValueError, match="first height"):
                await app.init_chain(req)
            req.initial_height = 1
            req.consensus_params.validator.pub_key_types[0] = "ml_dsa_65"
            with pytest.raises(ValueError, match="must use the consensus key type from genesis"):
                await app.init_chain(req)
            req.consensus_params.validator.pub_key_types[0] = "ed25519"
            req.validators.add().CopyFrom(req.validators[0])
            with pytest.raises(ValueError, match="duplicate Malachite consensus validators"):
                await app.init_chain(req)
            del req.validators[-1]
            req.validators[0].power += 1
            with pytest.raises(ValueError, match="consensus validators"):
                await app.init_chain(req)
            assert (await app.info(RequestInfo())).last_block_app_hash == b""
            assert (await app.init_chain(init_request(genesis))).app_hash
        finally:
            await app.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("chi_cost.S:value", 0, "chi rate"),
        ("chi_cost.S:value", None, "chi rate"),
        ("__execution_policy", {}, "execution schedule"),
        ("__evidence_policy", {}, "evidence policy"),
        ("__evidence_policy", "changed", "evidence policy"),
    ],
)
def test_genesis_refuses_invalid_final_settings_before_commit(tmp_path, key, value, reason):
    from xian.state_root import merkle_root_from_items

    genesis = local_genesis()
    state = genesis["abci_genesis"]
    final = {item["key"]: item["value"] for item in state["genesis"]}
    if value == "changed":
        value = final[key] | {"max_bytes": 1}
    state["rewards"] = [{"key": key, "value": value}]
    # Match the actual staged state so a hash mismatch cannot mask an invalid setting.
    final[key] = value
    genesis["app_hash"] = state["hash"] = merkle_root_from_items(final.items()).hex()
    make_genesis(tmp_path, genesis)

    async def run():
        app = await Xian.create(Constants(tmp_path))
        try:
            with pytest.raises(ValueError, match=reason):
                await app.init_chain(init_request(genesis))
            assert (await app.info(RequestInfo())).last_block_app_hash == b""
        finally:
            await app.close()

    asyncio.run(run())


def test_genesis_commit_failure_can_be_retried(tmp_path, monkeypatch):
    genesis = make_genesis(tmp_path)

    def fail_commit():
        raise OSError("simulated LMDB write failure")

    async def run():
        app = await Xian.create(Constants(tmp_path))
        try:
            request = init_request(genesis)
            with monkeypatch.context() as patch:
                patch.setattr(app.client.raw_driver, "commit", fail_commit)
                with pytest.raises(OSError, match="simulated LMDB write failure"):
                    await app.init_chain(request)
            assert (await app.info(RequestInfo())).last_block_app_hash == b""
            assert (await app.init_chain(request)).app_hash.hex() == genesis["abci_genesis"]["hash"]
        finally:
            await app.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("state", "root disagrees with the application marker"),
        ("clock", "genesis disagrees with the genesis file"),
    ],
)
def test_application_restart_refuses_inconsistent_genesis(tmp_path, damage, reason):
    genesis = make_genesis(tmp_path)
    constants = Constants(tmp_path)

    async def run():
        app = await Xian.create(constants)
        try:
            request = init_request(genesis)
            initialized = await app.init_chain(request)
            driver = app.client.raw_driver
            if damage == "state":
                driver.set("currency.balances:unexpected", 123)
            else:
                stage_latest_block(
                    driver,
                    block_hash=initialized.app_hash,
                    height=0,
                    nanos=request.time.ToNanoseconds() + 1,
                )
            driver.commit()
        finally:
            await app.close()
        with pytest.raises(ValueError, match=reason):
            await Xian.create(constants)

    asyncio.run(run())


def transfer_block(init, parent, recipient):
    tx = signed_tx(FOUNDER, "currency", "transfer", {"to": recipient, "amount": 1}, nonce=0)
    return native.FinalizeBlock(
        parent=native.Checkpoint(app_hash=parent.app_hash),
        block=RequestFinalizeBlock(
            height=1,
            time=Timestamp(seconds=init.time.seconds + 1),
            hash=b"b" * 32,
            txs=[tx],
        ),
    )


def test_failed_commit_hides_the_finalized_transfer_until_retry(tmp_path, monkeypatch):
    genesis = make_genesis(tmp_path)

    def fail_commit(*args):
        raise LmdbStorageError("failed atomic commit")

    async def run():
        app = await Xian.create(Constants(tmp_path))
        try:
            init = init_request(genesis)
            parent = await app.init_chain(init)
            recipient = Ed25519Account("22" * 32).public_key
            request = transfer_block(init, parent, recipient)
            balance = RequestQuery(path=f"/get/currency.balances:{recipient}")
            before = await app.query(balance)
            assert before.code == 0 and before.height == 0
            finalized = await app.finalize_decided_block(request)
            assert finalized.tx_results[0].code == 0
            commit = native.CommitBlock(
                checkpoint=native.Checkpoint(height=1, app_hash=finalized.app_hash),
                block_id=request.block.hash,
            )

            with monkeypatch.context() as patch:
                patch.setattr(app.client.raw_driver._store, "commit_overlay", fail_commit)
                with pytest.raises(LmdbStorageError, match="failed atomic commit"):
                    await app.commit_decided_block(commit)
            assert await app.query(balance) == before
            with pytest.raises(ValueError, match="awaiting Commit"):
                await app.finalize_decided_block(request)
            assert await app.commit_decided_block(commit) == commit.checkpoint
            assert await app.commit_decided_block(commit) == commit.checkpoint
            after = await app.query(balance)
            assert after.code == 0 and after.height == 1 and after.value != before.value
            assert app.client.raw_driver.value_from_disk(f"currency.balances:{recipient}") == 1
            assert app.nonce_storage.get_nonce(FOUNDER.public_key) == 0
        finally:
            await app.close()

    asyncio.run(run())


@pytest.mark.parametrize("read", ["nonce", "currency", "chi_cost"])
def test_failed_admission_read_cannot_release_a_pending_nonce(tmp_path, monkeypatch, read):
    genesis = make_genesis(tmp_path)

    async def run():
        app = await Xian.create(Constants(tmp_path))
        try:
            init = init_request(genesis)
            parent = await app.init_chain(init)
            recipient = Ed25519Account("22" * 32).public_key
            request = transfer_block(init, parent, recipient)
            tx = request.block.txs[0]
            assert (await app.check_tx(tx)).code == 0
            batch = native.RecheckBatch(checkpoint=request.parent, transactions=[tx, b"bad"])
            # Exercise the fallback after the native read could not decide.
            with monkeypatch.context() as patch:
                patch.setattr(app, "transaction_admission_cache", None)
                get_var = app.client.get_var

                def fail_read(*args, **kwargs):
                    if read == "nonce" or kwargs["contract"] == read:
                        raise LmdbStorageError("private storage details")
                    return get_var(*args, **kwargs)

                if read == "nonce":
                    patch.setattr(app.nonce_storage, "get_nonce", fail_read)
                else:
                    patch.setattr(app.client, "get_var", fail_read)
                # A nonzero transaction verdict would let a competitor take this slot.
                assert (await app.recheck_decided_batch(batch)).codes == [0, 1]
                server = MalachiteApplicationServer(app, None)
                for kind in (CheckTxType.NEW, CheckTxType.RECHECK):
                    check = native.Request(check_tx=RequestCheckTx(tx=tx, type=kind))
                    reply = await server._dispatch(check, _ADMISSION_METHODS, "admission")
                    assert reply.error == "Transaction admission temporarily unavailable"
                assert app.check_tx_rejections == {"TransactionException": 1}

            assert (await app.check_tx(tx, recheck=True)).code == 0
            await assert_transfer_replays_once(app, request, recipient)
            assert (await app.check_tx(tx, recheck=True)).code == 1
        finally:
            await app.close()

    asyncio.run(run())


async def assert_transfer_replays_once(app, request, recipient):
    assert app.client.raw_driver.pending_items() == []
    assert app.current_block_meta is None
    finalized = await app.finalize_decided_block(request)
    assert finalized.tx_results[0].code == 0
    await app.commit_decided_block(
        native.CommitBlock(
            checkpoint=native.Checkpoint(height=1, app_hash=finalized.app_hash),
            block_id=request.block.hash,
        )
    )
    assert app.nonce_storage.get_nonce(FOUNDER.public_key) == 0
    assert app.client.raw_driver.get(f"currency.balances:{recipient}") == 1


@pytest.mark.parametrize(
    "read",
    ["xian.account_registry.AccountRegistry._record", "xian.nonce.NonceStorage.get_nonce"],
)
def test_admission_storage_fault_aborts_decided_block_and_allows_replay(
    tmp_path, monkeypatch, read
):
    genesis = make_genesis(tmp_path)

    def fail_read(*args):
        raise LmdbStorageError("failed committed read")

    async def run():
        app = await Xian.create(Constants(tmp_path))
        try:
            init = init_request(genesis)
            parent = await app.init_chain(init)
            recipient = Ed25519Account("22" * 32).public_key
            request = transfer_block(init, parent, recipient)
            with monkeypatch.context() as patch:
                patch.setattr(read, fail_read)
                with pytest.raises(LmdbStorageError, match="failed committed read"):
                    await app.finalize_decided_block(request)
            assert (await app.info(RequestInfo())).last_block_app_hash == parent.app_hash
            await assert_transfer_replays_once(app, request, recipient)
        finally:
            await app.close()

    asyncio.run(run())


@pytest.mark.parametrize("finished", [True, False], ids=["already-finished", "still-running"])
def test_cancelled_transfer_rolls_back_before_replay(tmp_path, monkeypatch, finished):
    genesis = make_genesis(tmp_path)

    async def run():
        app = await Xian.create(Constants(tmp_path))
        try:
            init = init_request(genesis)
            parent = await app.init_chain(init)
            recipient = Ed25519Account("22" * 32).public_key
            request = transfer_block(init, parent, recipient)
            balance = RequestQuery(path=f"/get/currency.balances:{recipient}")
            before = await app.query(balance)
            loop = asyncio.get_running_loop()
            process = app.tx_processor.process_block

            staged = asyncio.Event()
            release = threading.Event()

            def interrupt(*args, **kwargs):
                result = process(*args, **kwargs)
                if finished:
                    loop.call_soon_threadsafe(block.cancel)
                else:
                    loop.call_soon_threadsafe(staged.set)
                    assert release.wait(5)
                return result

            # Force the fast path where asyncio wraps an already completed
            # concurrent future. The cancellation is queued before submit returns.
            submit = ThreadPoolExecutor.submit

            def finish_before_wrap(*args, **kwargs):
                future = submit(*args, **kwargs)
                future.result(timeout=5)
                return future

            with monkeypatch.context() as patch:
                patch.setattr(app.tx_processor, "process_block", interrupt)
                if finished:
                    patch.setattr(ThreadPoolExecutor, "submit", finish_before_wrap)
                block = asyncio.create_task(app.finalize_decided_block(request))
                if not finished:
                    try:
                        await asyncio.wait_for(staged.wait(), 5)
                        for _ in range(2):
                            block.cancel()
                            await asyncio.sleep(0)
                            assert not block.done()
                            assert app._state_transition_lock.locked()
                    finally:
                        release.set()
                with pytest.raises(asyncio.CancelledError):
                    await block
            assert app._admission_parent is None
            assert not app._block_session.has_pending
            assert await app.query(balance) == before
            await assert_transfer_replays_once(app, request, recipient)
        finally:
            await app.close()

    asyncio.run(run())


def test_stale_and_future_blocks_cannot_mutate_the_application(tmp_path):
    genesis = make_genesis(tmp_path)

    async def run():
        app = await Xian.create(Constants(tmp_path))
        try:
            req = init_request(genesis)
            initialized = await app.init_chain(req)
            next_time = Timestamp(seconds=req.time.seconds + 1, nanos=req.time.nanos)
            block = {"height": 2, "time": next_time, "hash": b"\x02" * 32}
            proposal = await app.process_proposal(RequestProcessProposal(**block))
            assert proposal.status == ResponseProcessProposal.REJECT
            with pytest.raises(ValueError, match="expected Malachite block height 1"):
                await app.finalize_block(RequestFinalizeBlock(**block))
            assert (await app.info(RequestInfo())).last_block_height == 0
            block["height"] = 1
            for bad_block in (
                dict(block, hash=b""),
                dict(block, time=None),
                dict(block, time=Timestamp(seconds=req.time.seconds - 1)),
                dict(block, time=Timestamp(nanos=-1)),
            ):
                proposal = await app.process_proposal(RequestProcessProposal(**bad_block))
                assert proposal.status == ResponseProcessProposal.REJECT
            same_time = dict(block, time=req.time)
            proposal = await app.process_proposal(RequestProcessProposal(**same_time))
            assert proposal.status == ResponseProcessProposal.REJECT
            with pytest.raises(ValueError, match="time must advance"):
                await app.finalize_decided_block(
                    native.FinalizeBlock(
                        parent=native.Checkpoint(app_hash=initialized.app_hash),
                        block=RequestFinalizeBlock(**same_time),
                    )
                )
            finalized = await app.finalize_decided_block(
                native.FinalizeBlock(
                    parent=native.Checkpoint(app_hash=initialized.app_hash),
                    block=RequestFinalizeBlock(**block),
                )
            )
            with pytest.raises(ValueError, match="awaiting Commit"):
                await app.finalize_block(RequestFinalizeBlock(**block))
            commit = native.CommitBlock(
                checkpoint=native.Checkpoint(height=1, app_hash=finalized.app_hash),
                block_id=block["hash"],
            )
            assert await app.commit_decided_block(commit) == commit.checkpoint
            with pytest.raises(ValueError, match="before the first block"):
                await app.init_chain(req)
            proposal = await app.process_proposal(RequestProcessProposal(**block))
            assert proposal.status == ResponseProcessProposal.REJECT
            with pytest.raises(ValueError, match="expected Malachite block height 2"):
                await app.finalize_block(RequestFinalizeBlock(**block))
        finally:
            await app.close()

    asyncio.run(run())


async def start_application(home, socket_path):
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "xian.xian_abci",
        "--malachite-home",
        str(home),
        "--socket",
        str(socket_path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(10):
            while child.returncode is None:
                try:
                    reader, writer = await asyncio.open_unix_connection(socket_path)
                    return child, reader, writer
                except (FileNotFoundError, ConnectionRefusedError):
                    await asyncio.sleep(0.02)
    except TimeoutError:
        child.kill()
    _, stderr = await child.communicate()
    pytest.fail(f"Application did not listen on its Unix socket:\n{stderr.decode()}")


def test_unix_application_reports_committed_state_after_process_restart(tmp_path):
    genesis = make_genesis(tmp_path)
    init = init_request(genesis)

    async def call(reader, writer, request, kind):
        writer.write(write_message(request))
        await writer.drain()
        response = await asyncio.wait_for(read_message(reader, native.Response), timeout=10)
        assert response.WhichOneof("value") == kind
        return getattr(response, kind)

    async def open_role(reader, writer, role):
        requested = native.Open(version=1, role=role)
        assert await call(reader, writer, native.Request(open=requested), "open") == requested

    async def run(socket_path):
        child, reader, writer = await start_application(tmp_path, socket_path)
        try:
            assert socket_path.stat().st_mode & 0o077 == 0
            await open_role(reader, writer, native.ROLE_CONSENSUS)
            initialized = await call(reader, writer, native.Request(init_chain=init), "init_chain")
            admission, submit = await asyncio.open_unix_connection(socket_path)
            await open_role(admission, submit, native.ROLE_ADMISSION)
            other, duplicate = await asyncio.open_unix_connection(socket_path)
            requested = native.Open(version=1, role=native.ROLE_ADMISSION)
            assert "admission" in await call(
                other, duplicate, native.Request(open=requested), "error"
            )
            duplicate.close()
            await duplicate.wait_closed()
            assert "admission" in await call(
                admission, submit, native.Request(init_chain=init), "error"
            )
            invalid = native.Request()
            invalid.check_tx.tx = b"bad"
            assert (await call(admission, submit, invalid, "check_tx")).code != 0
            submit.close()
            await submit.wait_closed()
            time = Timestamp(seconds=init.time.seconds + 1, nanos=init.time.nanos)
            block = RequestFinalizeBlock(height=1, time=time, hash=b"\x01" * 32)
            parent = native.Checkpoint(app_hash=initialized.app_hash)
            finalize = native.FinalizeBlock(parent=parent, block=block)
            wrong_parent = native.FinalizeBlock(
                parent=native.Checkpoint(app_hash=b"\xff" * 32), block=block
            )
            assert "checkpoint" in await call(
                reader, writer, native.Request(finalize_block=wrong_parent), "error"
            )
            finalized = await call(
                reader, writer, native.Request(finalize_block=finalize), "finalize_block"
            )
            checkpoint = native.Checkpoint(height=1, app_hash=finalized.app_hash)
            commit = native.CommitBlock(checkpoint=checkpoint, block_id=block.hash)
            read_reader, read_writer = await asyncio.open_unix_connection(socket_path)
            await open_role(read_reader, read_writer, native.ROLE_READ)
            staged_read = await call(
                read_reader, read_writer, native.Request(info=RequestInfo()), "info"
            )
            assert staged_read.info.last_block_height == 0
            assert staged_read.info.last_block_app_hash == parent.app_hash
            assert staged_read.time_nanos == init.time.ToNanoseconds()
            read_writer.close()
            await read_writer.wait_closed()

            read_reader, read_writer = await asyncio.open_unix_connection(socket_path)
            await open_role(read_reader, read_writer, native.ROLE_READ)
            error = await call(
                read_reader, read_writer, native.Request(commit_block=commit), "error"
            )
            assert "read" in error
            read_writer.close()
            await read_writer.wait_closed()
            wrong_commit = native.CommitBlock(checkpoint=checkpoint, block_id=b"\xff" * 32)
            assert "finalized block" in await call(
                reader, writer, native.Request(commit_block=wrong_commit), "error"
            )
            await call(reader, writer, native.Request(commit_block=commit), "commit_block")
            assert (
                await call(reader, writer, native.Request(commit_block=commit), "commit_block")
                == checkpoint
            )
            stale_batch = native.RecheckBatch(checkpoint=parent, transactions=[b"invalid"])
            assert "checkpoint" in await call(
                reader, writer, native.Request(recheck_batch=stale_batch), "error"
            )
            batch = native.RecheckBatch(checkpoint=checkpoint, transactions=[b"invalid", b""])
            checked = await call(
                reader, writer, native.Request(recheck_batch=batch), "recheck_batch"
            )
            assert len(checked.codes) == 2 and all(checked.codes)
            read_reader, read_writer = await asyncio.open_unix_connection(socket_path)
            await open_role(read_reader, read_writer, native.ROLE_READ)
            queried = await call(
                read_reader,
                read_writer,
                native.Request(query=RequestQuery(path="/get/__execution_policy")),
                "query",
            )
            assert queried.height == 1
            assert queried.code == 0
            read_writer.close()
            await read_writer.wait_closed()
        finally:
            child.kill()
            await child.communicate()
            writer.close()
            await writer.wait_closed()

        child, reader, writer = await start_application(tmp_path, socket_path)
        try:
            await open_role(reader, writer, native.ROLE_CONSENSUS)
            status = await call(reader, writer, native.Request(info=RequestInfo()), "info")
            assert status.chain_id == genesis["chain_id"]
            assert status.time_nanos == time.ToNanoseconds()
            assert status.info.last_block_height == 1
            assert status.info.last_block_app_hash == finalized.app_hash
            assert status.committed_block_id == block.hash
            assert (
                await call(reader, writer, native.Request(commit_block=commit), "commit_block")
                == checkpoint
            )
        finally:
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(child.communicate(), timeout=10)
            assert child.returncode == 0

    with TemporaryDirectory(prefix="xian-abci-", dir="/tmp") as socket_dir:
        asyncio.run(run(Path(socket_dir) / "abci.sock"))

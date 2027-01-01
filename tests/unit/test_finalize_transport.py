"""Private writer compatibility with the generated protobuf encoder."""

import asyncio
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import Event, ExecTxResult, ResponseFinalizeBlock
from abci.malachite_server import MalachiteApplicationServer
from abci.utils import finalize_chunks, write_message


def _full_response():
    block = ResponseFinalizeBlock(
        events=[Event(type="Δ"), Event()],
        tx_results=[
            ExecTxResult(data=bytes(size), code=1, gas_used=-5)
            for size in (0, 1, 127, 128, 16_383, 16_384, 300_000)
        ],
        app_hash=bytes(range(32)),
    )
    block.tx_results.add()
    block.tx_results[1].events.add(type="sale").attributes.add(key="a", value="b", index=True)
    block.validator_updates.add(power=7).pub_key.ed25519 = bytes(32)
    block.validator_updates.add(power=0).pub_key.mldsa65 = b"key"
    block.consensus_param_updates.SetInParent()
    return block


async def _exchange(block, writer, sock=None):
    server = MalachiteApplicationServer(AsyncMock(), "unused")
    if isinstance(block, Exception):
        server.app.finalize_decided_block.side_effect = block
    else:
        server.app.finalize_decided_block.return_value = block
    server.app.malachite_info.return_value = wire.ApplicationInfo(chain_id="after")
    reader = asyncio.StreamReader()
    hello = wire.Open(version=1, role=wire.ROLE_CONSENSUS)
    reader.feed_data(write_message(wire.Request(open=hello)))
    reader.feed_data(write_message(wire.Request(finalize_block=wire.FinalizeBlock())))
    reader.feed_data(write_message(wire.Request(info={})))
    reader.feed_eof()
    writer.get_extra_info.side_effect = {"socket": sock}.get
    writer.wait_closed = AsyncMock()
    with patch.object(server, "_request_stop"):
        await server._handler(reader, writer)
    return server.app


@pytest.mark.parametrize("initial", [4096, 32 * 1024, 64 * 1024, 104 * 1024, 512 * 1024])
def test_consensus_reply_buffer_grows_only_when_small(initial):
    sock, peer = socket.socketpair()
    with sock, peer:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, initial)
        before = sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        # Account for the platform's socket limits and buffer accounting.
        peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
        target = peer.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        writer = MagicMock(drain=AsyncMock())
        asyncio.run(_exchange(_full_response(), writer, sock))
        after = sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        assert after == (target if before < 64 * 1024 else before)


def test_consensus_reply_buffer_that_fits_one_chunk_is_left_alone():
    sock = MagicMock()
    sock.getsockopt.return_value = 64 * 1024
    asyncio.run(_exchange(_full_response(), MagicMock(drain=AsyncMock()), sock))
    sock.setsockopt.assert_not_called()


@pytest.mark.parametrize("failure", ["getsockopt", "setsockopt"])
def test_socket_option_failure_keeps_consensus_running(failure):
    sock = MagicMock()
    sock.getsockopt.return_value = 4096
    getattr(sock, failure).side_effect = OSError("socket option unavailable")
    writer = MagicMock(drain=AsyncMock())
    app = asyncio.run(_exchange(_full_response(), writer, sock))
    app.malachite_info.assert_awaited_once()


@pytest.mark.parametrize(
    "block",
    [
        ResponseFinalizeBlock(),
        ResponseFinalizeBlock(consensus_param_updates={"block": {"max_bytes": 100}}),
        _full_response(),
        ResponseFinalizeBlock(tx_results=[ExecTxResult(data=b"x" * 1000)] * 300),
    ],
)
def test_consensus_stream_matches_the_generated_frame_with_bounded_writes(block):
    writer = MagicMock()
    writer.drain = AsyncMock()
    asyncio.run(_exchange(block, writer))

    chunks = [call.args[0] for call in writer.write.call_args_list]
    assert b"".join(chunks[1:-1]) == write_message(wire.Response(finalize_block=block))
    assert chunks[-1] == write_message(wire.Response(info={"chain_id": "after"}))
    assert all(len(chunk) == 64 * 1024 for chunk in chunks[1:-2])
    assert 0 < len(chunks[-2]) <= 64 * 1024
    assert writer.drain.await_count == len(chunks)
    writer.transport.abort.assert_not_called()


def test_partial_reply_does_not_dispatch_the_next_request():
    writer = MagicMock()

    async def fail_after_first_chunk():
        if writer.write.call_count == 2:  # After the handshake.
            raise BrokenPipeError

    writer.drain = fail_after_first_chunk
    app = asyncio.run(_exchange(_full_response(), writer))
    writer.transport.abort.assert_called_once()
    writer.close.assert_called_once()
    app.malachite_info.assert_not_called()


def test_finalize_rejection_returns_an_error_and_keeps_the_session_open():
    writer = MagicMock()
    writer.drain = AsyncMock()
    app = asyncio.run(_exchange(ValueError("wrong checkpoint"), writer))
    assert writer.write.call_args_list[1].args[0] == write_message(
        wire.Response(error="wrong checkpoint")
    )
    writer.transport.abort.assert_not_called()
    app.malachite_info.assert_awaited_once()


def test_cancelled_finalization_aborts_the_partial_write():
    writer = MagicMock()
    writer.drain = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_exchange(_full_response(), writer))
    writer.transport.abort.assert_called_once()
    writer.close.assert_called_once()


def test_frame_limit_includes_the_envelope_but_excludes_the_length_prefix(monkeypatch):
    block = ResponseFinalizeBlock(app_hash=bytes(32))
    envelope = wire.Response(finalize_block=block)
    monkeypatch.setattr("abci.utils._MAX_FRAME_BYTES", envelope.ByteSize())
    assert b"".join(finalize_chunks(block)) == write_message(envelope)
    block.tx_results.add()
    with pytest.raises(ValueError, match="protobuf size limit"):
        next(finalize_chunks(block))


def test_unrecognized_fields_cannot_silently_disappear_from_the_wire():
    block = ResponseFinalizeBlock.FromString(b"\x32\x03new")
    with pytest.raises(ValueError, match="unknown fields"):
        next(finalize_chunks(block))

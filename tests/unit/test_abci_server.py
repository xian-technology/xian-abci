"""Tests for the ABCI socket server and protocol dispatch."""

import asyncio
import errno
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from abci.malachite.v1 import application_pb2 as native
from abci.malachite.v1.application_pb2 import Request
from abci.malachite.v1.types_pb2 import RequestInfo, RequestQuery, ResponseQuery
from abci.malachite_server import MalachiteApplicationServer, _stop
from abci.utils import encode_varint, read_message, write_message


class MalachiteServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_deferred_read_does_not_hold_the_consensus_session(self):
        query_started = asyncio.Event()
        release_query = asyncio.Event()

        async def hold_query(_request):
            query_started.set()
            await release_query.wait()
            return ResponseQuery(height=1, value=b"committed")

        async def call(reader, writer, request):
            writer.write(write_message(request))
            await writer.drain()
            return await asyncio.wait_for(read_message(reader, native.Response), timeout=1)

        async def open_role(socket, role):
            reader, writer = await asyncio.open_unix_connection(socket)
            hello = native.Open(version=1, role=role)
            response = await call(reader, writer, native.Request(open=hello))
            self.assertEqual(response.open, hello)
            return reader, writer

        app = AsyncMock()
        app.query.side_effect = hold_query
        app.malachite_info.return_value = native.ApplicationInfo(committed_block_id=b"a" * 32)
        with TemporaryDirectory(prefix="xian-read-", dir="/tmp") as tmp:
            socket = Path(tmp) / "abci.sock"
            server = MalachiteApplicationServer(app, socket)
            with patch("abci.malachite_server._stop", new_callable=AsyncMock) as stop:
                async with await asyncio.start_unix_server(server._handler, path=socket):
                    obsolete_reader, obsolete_writer = await asyncio.open_unix_connection(socket)
                    obsolete = native.Open(version=2, role=native.ROLE_CONSENSUS)
                    rejected = await call(
                        obsolete_reader, obsolete_writer, native.Request(open=obsolete)
                    )
                    self.assertIn("v1", rejected.error)
                    obsolete_writer.close()
                    await obsolete_writer.wait_closed()
                    reader, writer = await open_role(socket, native.ROLE_CONSENSUS)
                    repeat_reader, repeat_writer = await asyncio.open_unix_connection(socket)
                    repeat_open = native.Open(version=1, role=native.ROLE_CONSENSUS)
                    reply = await call(
                        repeat_reader, repeat_writer, native.Request(open=repeat_open)
                    )
                    self.assertIn("unavailable", reply.error)
                    repeat_writer.close()
                    await repeat_writer.wait_closed()
                    read_reader, read_writer = await open_role(socket, native.ROLE_READ)
                    read_call = asyncio.create_task(
                        call(read_reader, read_writer, native.Request(query=RequestQuery()))
                    )
                    try:
                        await asyncio.wait_for(query_started.wait(), timeout=1)
                        response = await call(reader, writer, native.Request(info=RequestInfo()))
                        self.assertEqual(response.info.committed_block_id, b"a" * 32)
                        self.assertFalse(read_call.done())
                        release_query.set()
                        self.assertEqual((await read_call).query.value, b"committed")
                        self.assertEqual(await asyncio.wait_for(read_reader.read(), timeout=1), b"")
                        stop.assert_not_called()
                    finally:
                        release_query.set()
                        for connection in (read_writer, writer):
                            connection.close()
                            await connection.wait_closed()


class StreamFrameTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_fragmented_length_and_payload_then_the_next_frame(self):
        request = Request()
        request.query.data = b"x" * 200_000
        frame = write_message(request)
        reader = asyncio.StreamReader()
        pending = asyncio.create_task(read_message(reader, Request))
        for chunk in (frame[:1], frame[1:2], frame[2:70_000]):
            reader.feed_data(chunk)
            await asyncio.sleep(0)
            self.assertFalse(pending.done())

        # The following zero-length request is a valid empty protobuf.
        reader.feed_data(frame[70_000:] + write_message(Request()))
        self.assertEqual(await pending, request)
        self.assertEqual(await read_message(reader, Request), Request())

    async def test_rejects_invalid_length_without_waiting_for_a_payload(self):
        for prefix in (b"\x80" * 10, encode_varint(2**31)):
            with self.subTest(prefix=prefix):
                reader = asyncio.StreamReader()
                reader.feed_data(prefix)
                with self.assertRaisesRegex(ValueError, "ABCI frame length"):
                    await asyncio.wait_for(read_message(reader, Request), timeout=1)

    async def test_largest_allowed_length_is_read_as_a_payload(self):
        length = 2**31 - 1
        reader = asyncio.StreamReader()
        reader.feed_data(encode_varint(length))
        reader.feed_eof()
        with self.assertRaises(asyncio.IncompleteReadError) as incomplete:
            await read_message(reader, Request)
        self.assertEqual(incomplete.exception.expected, length)


class AbciServerHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_bind_preserves_an_existing_regular_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "abci.sock"
            path.write_text("existing data", encoding="utf-8")
            server = MalachiteApplicationServer(AsyncMock(), socket_path=path)

            with self.assertRaises(OSError) as error:
                await asyncio.wait_for(server._start(), timeout=0.1)
            self.assertEqual(error.exception.errno, errno.EADDRINUSE)
            self.assertEqual(path.read_text(encoding="utf-8"), "existing data")

    async def test_host_failure_closes_connection_and_stops_all_abci_work(self):
        app = AsyncMock()
        app.malachite_info.side_effect = OSError("injected host failure")
        server = MalachiteApplicationServer(app, "unused")
        reader = asyncio.StreamReader()
        request = Request()
        request.info.SetInParent()
        hello = Request(open=native.Open(version=1, role=native.ROLE_CONSENSUS))
        reader.feed_data(write_message(hello) + write_message(request))
        reader.feed_eof()
        writer = MagicMock()
        writer.get_extra_info.return_value = None
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with patch("abci.malachite_server._stop", new_callable=AsyncMock) as stop:
            with self.assertRaisesRegex(OSError, "injected host failure"):
                await server._handler(reader, writer)

        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()
        await server._stopping
        stop.assert_awaited_once()

    async def test_a_protocol_stop_answers_with_its_message_then_exits_86(self):
        """Like the native app, the stop replaces the reply, so the node can
        tell it from a crash and exit 86 itself."""
        from xian.execution_policy import ProtocolStop

        app = AsyncMock()
        app.commit_decided_block.side_effect = ProtocolStop("the chain runs protocol 2")
        server = MalachiteApplicationServer(app, "unused")
        reader = asyncio.StreamReader()
        request = Request()
        request.commit_block.SetInParent()
        hello = Request(open=native.Open(version=1, role=native.ROLE_CONSENSUS))
        reader.feed_data(write_message(hello) + write_message(request))
        reader.feed_eof()
        writer = MagicMock()
        writer.get_extra_info.return_value = None
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with patch("abci.malachite_server._stop", new_callable=AsyncMock):
            with self.assertRaises(SystemExit) as stopped:
                await server._handler(reader, writer)

        self.assertEqual(stopped.exception.code, 86)
        sent = asyncio.StreamReader()
        sent.feed_data(b"".join(call.args[0] for call in writer.write.call_args_list))
        sent.feed_eof()
        self.assertTrue((await read_message(sent, native.Response)).HasField("open"))
        reply = await read_message(sent, native.Response)
        self.assertEqual(reply.error, "protocol stop: the chain runs protocol 2")
        writer.close.assert_called_once()

    async def test_truncated_request_closes_connection_without_dispatch(self):
        request = Request()
        request.info.SetInParent()
        for partial in (b"\x80", write_message(request)[:-1]):
            with self.subTest(partial=partial):
                app = AsyncMock()
                reader = asyncio.StreamReader()
                reader.feed_data(partial)
                reader.feed_eof()
                writer = MagicMock()
                writer.wait_closed = AsyncMock()
                with patch("abci.malachite_server._stop", new_callable=AsyncMock) as stop:
                    await MalachiteApplicationServer(app, "unused")._handler(reader, writer)

                app.malachite_info.assert_not_awaited()
                writer.write.assert_not_called()
                writer.wait_closed.assert_awaited_once()
                stop.assert_not_called()

    async def test_shutdown_cancellation_does_not_start_recursive_global_shutdown(self):
        server = MalachiteApplicationServer(AsyncMock(), "unused")
        reader = asyncio.StreamReader()
        writer = MagicMock()
        writer.wait_closed = AsyncMock()

        with patch("abci.malachite_server._stop", new_callable=AsyncMock) as stop:
            connection = asyncio.create_task(server._handler(reader, writer))
            await asyncio.sleep(0)
            connection.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await connection

        writer.close.assert_called_once()
        stop.assert_not_called()

    async def test_cancellation_while_closing_does_not_restart_global_shutdown(self):
        server = MalachiteApplicationServer(AsyncMock(), "unused")
        reader = asyncio.StreamReader()
        reader.feed_eof()
        writer = MagicMock()
        writer.wait_closed = AsyncMock(side_effect=asyncio.CancelledError())

        with patch("abci.malachite_server._stop", new_callable=AsyncMock) as stop:
            with self.assertRaises(asyncio.CancelledError):
                await server._handler(reader, writer)

        stop.assert_not_called()


class StopTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_cancels_outstanding_tasks(self):
        started = asyncio.Event()

        async def _hang():
            started.set()
            await asyncio.sleep(3600)

        task = asyncio.create_task(_hang())
        await started.wait()

        await _stop()

        self.assertTrue(task.cancelled())


def test_signal_waits_for_cancelled_handlers_before_closing_storage(monkeypatch):
    import signal

    loop = asyncio.new_event_loop()
    callbacks = {}
    events = []

    def register(sig, callback, *args):
        callbacks[sig] = lambda: callback(*args)

    async def handler():
        try:
            await asyncio.Future()
        finally:
            # Give the listener time to exit first. Cleanup still owns state.
            callbacks[signal.SIGINT]()
            for _ in range(5):
                await asyncio.sleep(0)
            events.append("rollback")

    async def serve():
        asyncio.create_task(handler())
        loop.call_soon(callbacks[signal.SIGTERM])
        await asyncio.Future()

    async def close():
        events.append("close")

    app = AsyncMock()
    app.close = close
    server = MalachiteApplicationServer(app, "unused")
    monkeypatch.setattr(asyncio, "new_event_loop", lambda: loop)
    monkeypatch.setattr(loop, "add_signal_handler", register)
    monkeypatch.setattr(server, "_start", serve)
    assert server.run() == 0
    assert events == ["rollback", "close"]

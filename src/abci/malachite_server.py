"""Versioned private application transport for the Malachite node."""

import asyncio
import inspect
import signal
import socket
from contextlib import suppress

from google.protobuf.message import DecodeError
from loguru import logger

from abci.malachite.v1 import application_pb2 as wire
from abci.malachite.v1.types_pb2 import CheckTxType, ResponseFinalizeBlock
from abci.utils import finalize_chunks, read_message, write_message

VERSION = 1
MAX_READERS = 64
MAX_FRAME = 96 * 1024 * 1024
MAX_READ_REQUEST = 11 * 1024 * 1024
HANDSHAKE_TIMEOUT = 5
READ_TIMEOUT = 10
_CONSENSUS_SEND_BUFFER = 256 * 1024

_CONSENSUS_METHODS = {
    "info": "malachite_info",
    "init_chain": "init_chain",
    "prepare_proposal": "prepare_proposal",
    "process_proposal": "process_proposal",
    "finalize_block": "finalize_decided_block",
    "commit_block": "commit_decided_block",
    "recheck_batch": "recheck_decided_batch",
    "check_tx": "_check_tx",
}
_ADMISSION_METHODS = {"check_tx": "_check_tx"}
_READ_METHODS = {"info": "malachite_info", "query": "query"}


def _tune_consensus_socket(writer: asyncio.StreamWriter) -> None:
    """Reduce stalls on large replies without replacing a larger send buffer."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    with suppress(OSError):
        if sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) < _CONSENSUS_SEND_BUFFER:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, _CONSENSUS_SEND_BUFFER)


async def _send(writer, response: wire.Response | ResponseFinalizeBlock):
    if isinstance(response, ResponseFinalizeBlock):
        try:
            for chunk in finalize_chunks(response):
                writer.write(chunk)
                await writer.drain()
        except BaseException:
            # A partial frame can never be followed by an error or another reply.
            writer.transport.abort()
            raise
        return
    writer.write(write_message(response))
    await writer.drain()


class MalachiteApplicationServer:
    def __init__(self, app, socket_path):
        self.app = app
        self.socket_path = socket_path
        self._has_consensus = False
        self._has_admission = False
        self._readers = 0
        self._stopping = None

    def _request_stop(self, loop):
        # A second signal must not cancel the first shutdown's cleanup.
        if self._stopping is None:
            self._stopping = loop.create_task(_stop())
        return self._stopping

    def run(self) -> int:
        """Serve the private application socket until shutdown."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        exit_code = 0
        try:
            loop.add_signal_handler(signal.SIGINT, self._request_stop, loop)
            loop.add_signal_handler(signal.SIGTERM, self._request_stop, loop)
            logger.info(" ~ running app - press CTRL-C to stop ~")
            loop.run_until_complete(self._start())
        except asyncio.exceptions.CancelledError:
            pass
        except Exception as e:
            exit_code = 1
            errno = getattr(e, "errno", None)
            logger.bind(
                stage="abci_start",
                error_type=type(e).__name__,
                errno=errno if type(errno) is int else None,
            ).error("ABCI server startup failed")
            logger.warning(" ... shutting down")
        finally:
            # The listener can exit before a cancelled consensus handler
            # has drained its worker and rolled back the block.
            loop.run_until_complete(self._request_stop(loop))
            loop.run_until_complete(loop.shutdown_default_executor())
            close_handler = getattr(self.app, "close", None)
            if inspect.iscoroutinefunction(close_handler):
                loop.run_until_complete(close_handler())
            loop.stop()
            asyncio.set_event_loop(None)
            loop.close()
        return exit_code

    async def _start(self) -> None:
        start_handler = getattr(self.app, "start_runtime", None)
        if inspect.iscoroutinefunction(start_handler):
            await start_handler()

        self.server = await asyncio.start_unix_server(
            self._handler,
            path=self.socket_path,
        )
        await self.server.serve_forever()

    async def _handler(self, reader, writer):
        owns_consensus = False
        try:
            hello = await self._handshake(reader, writer)
            if hello is None:
                return
            if hello.role == wire.ROLE_READ:
                await self._serve_reader(reader, writer, hello)
            elif hello.role == wire.ROLE_ADMISSION:
                await self._serve_admission(reader, writer, hello)
            else:
                self._has_consensus = owns_consensus = True
                _tune_consensus_socket(writer)
                await _send(writer, wire.Response(open=hello))
                await self._serve_stream(reader, writer, _CONSENSUS_METHODS, "consensus", MAX_FRAME)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except (ValueError, DecodeError, TimeoutError) as error:
            logger.bind(error_type=type(error).__name__).debug("Malachite application frame failed")
        except asyncio.CancelledError:
            owns_consensus = False
            raise
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            if owns_consensus:
                # Restart both stores together after losing the only writer.
                self._request_stop(asyncio.get_running_loop())

    async def _handshake(self, reader, writer):
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            request = await read_message(reader, wire.Request, max_bytes=64)
        if not request.HasField("open") or request.open.version != VERSION:
            await _send(writer, wire.Response(error="expected a Malachite v1 open frame"))
            return None
        role = request.open.role
        if role in (wire.ROLE_READ, wire.ROLE_ADMISSION):
            return request.open
        if role == wire.ROLE_CONSENSUS and not self._has_consensus:
            return request.open
        await _send(writer, wire.Response(error="consensus connection unavailable"))
        return None

    async def _serve_admission(self, reader, writer, hello):
        if not self._has_consensus or self._has_admission:
            await _send(writer, wire.Response(error="admission connection unavailable"))
            return
        self._has_admission = True
        try:
            await _send(writer, wire.Response(open=hello))
            await self._serve_stream(
                reader, writer, _ADMISSION_METHODS, "admission", MAX_READ_REQUEST
            )
        finally:
            self._has_admission = False

    async def _serve_reader(self, reader, writer, hello):
        if self._readers >= MAX_READERS:
            await _send(writer, wire.Response(error="too many Malachite readers"))
            return
        self._readers += 1
        try:
            async with asyncio.timeout(READ_TIMEOUT):
                await _send(writer, wire.Response(open=hello))
                request = await read_message(reader, wire.Request, max_bytes=MAX_READ_REQUEST)
                await _send(writer, await self._dispatch(request, _READ_METHODS, "read"))
        finally:
            self._readers -= 1

    async def _serve_stream(self, reader, writer, methods, role, limit):
        while True:
            request = await read_message(reader, wire.Request, max_bytes=limit)
            try:
                response = await self._dispatch(request, methods, role)
            except SystemExit as stop:
                # A protocol stop (exit 86) answers with its message instead of
                # the reply, so the node can tell it from a crash.
                message = getattr(stop, "message", None)
                if message is not None:
                    with suppress(ConnectionError):
                        await _send(writer, wire.Response(error=f"protocol stop: {message}"))
                raise
            await _send(writer, response)

    async def _dispatch(self, request, methods, role):
        kind = request.WhichOneof("value")
        method = methods.get(kind)
        if method is None:
            return wire.Response(error=f"operation is unavailable on the {role} connection")
        handler = self._check_tx if method == "_check_tx" else getattr(self.app, method)
        try:
            response = await handler(getattr(request, kind))
        except ValueError as error:
            return wire.Response(error=str(error))
        if kind == "finalize_block":
            # Building the outer Response would deep-copy every receipt.
            return response
        return wire.Response(**{kind: response})

    async def _check_tx(self, request):
        return await self.app.check_tx(request.tx, recheck=request.type == CheckTxType.RECHECK)


async def _stop() -> None:
    """Stop the application on signal or loss of the consensus session."""
    logger.warning(" ... received exit signal")
    tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

"""Versioned private application transport for the Malachite node."""

import asyncio
from contextlib import suppress

from google.protobuf.message import DecodeError
from loguru import logger

from abci.malachite.v1 import application_pb2 as wire
from abci.server import ABCIServer, _stop
from abci.utils import read_message, write_message
from tendermint.abci.types_pb2 import CheckTxType

VERSION = 1
MAX_READERS = 64
MAX_FRAME = 96 * 1024 * 1024
MAX_READ_REQUEST = 11 * 1024 * 1024
HANDSHAKE_TIMEOUT = 5
READ_TIMEOUT = 10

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


async def _send(writer, response: wire.Response):
    writer.write(write_message(response))
    await writer.drain()


class MalachiteApplicationServer(ABCIServer):
    def __init__(self, app, socket_path):
        super().__init__(app, socket_path)
        self._has_consensus = False
        self._has_admission = False
        self._readers = 0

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
            elif hello.role != wire.ROLE_CONSENSUS or self._has_consensus:
                await _send(writer, wire.Response(error="consensus connection unavailable"))
            else:
                self._has_consensus = owns_consensus = True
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
                await _stop()

    async def _handshake(self, reader, writer):
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            request = await read_message(reader, wire.Request, max_bytes=64)
        if request.HasField("open") and request.open.version == VERSION:
            return request.open
        await _send(writer, wire.Response(error="expected a Malachite v1 open frame"))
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
            await _send(writer, await self._dispatch(request, methods, role))

    async def _dispatch(self, request, methods, role):
        kind = request.WhichOneof("value")
        method = methods.get(kind)
        if method is None:
            return wire.Response(error=f"operation is unavailable on the {role} connection")
        handler = self._check_tx if method == "_check_tx" else getattr(self.protocol.app, method)
        try:
            response = await handler(getattr(request, kind))
        except ValueError as error:
            return wire.Response(error=str(error))
        return wire.Response(**{kind: response})

    async def _check_tx(self, request):
        return await self.protocol.app.check_tx(
            request.tx, recheck=request.type == CheckTxType.RECHECK
        )

"""Length-prefixed protobuf framing and application logging."""

import logging
from asyncio import StreamReader
from collections.abc import Iterator

from google.protobuf.message import Message
from google.protobuf.unknown_fields import UnknownFieldSet

from abci.malachite.v1.application_pb2 import Response
from abci.malachite.v1.types_pb2 import ResponseFinalizeBlock

# Maximum protobuf message length. The transport applies smaller role-specific limits.
_MAX_FRAME_BYTES = 2**31 - 1
_WRITE_CHUNK = 64 * 1024


def get_logger(name: str) -> logging.Logger:
    """
    Create a (colored) logger with the given name
    """
    logger = logging.getLogger(name)

    if logger.hasHandlers():
        return logger

    formatter = logging.Formatter("%(levelname)-8s %(message)s")

    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    return logger


def encode_varint(number: int) -> bytes:
    """
    Encode varint (as uint64) into bytes
    """
    buf = b""
    while True:
        towrite = number & 0x7F
        number >>= 7
        if number:
            buf += bytes((towrite | 0x80,))
        else:
            buf += bytes((towrite,))
            break
    return buf


def write_message(message: Message) -> bytes:
    payload = message.SerializeToString()
    return encode_varint(len(payload)) + payload


def _finalize_fields(block: ResponseFinalizeBlock) -> Iterator[tuple[bytes, Message | bytes]]:
    # All top-level fields of this locally built reply are length-delimited.
    # Leave nested encoding, including events and empty messages, to protobuf.
    for field, values in block.ListFields():
        if field.type not in (field.TYPE_BYTES, field.TYPE_MESSAGE):
            raise ValueError(f"Unsupported finalization field {field.name}")
        tag = encode_varint((field.number << 3) | 2)
        for value in values if field.is_repeated else (values,):
            yield tag, value


def _finalize_prefix(block: ResponseFinalizeBlock) -> bytes:
    # Even ByteSize on the entire block can allocate a block-sized buffer.
    # Size one entry at a time, then prepend both protobuf frame lengths.
    if UnknownFieldSet(block):
        raise ValueError("Unexpected unknown fields in the local finalization response")
    size = 0
    for tag, value in _finalize_fields(block):
        length = len(value) if isinstance(value, bytes) else value.ByteSize()
        size += len(tag) + len(encode_varint(length)) + length
    header = encode_varint((Response.FINALIZE_BLOCK_FIELD_NUMBER << 3) | 2) + encode_varint(size)
    if len(header) + size > _MAX_FRAME_BYTES:
        raise ValueError("ABCI frame length exceeds the protobuf size limit")
    return encode_varint(len(header) + size) + header


def _finalize_parts(block: ResponseFinalizeBlock) -> Iterator[bytes]:
    yield _finalize_prefix(block)
    for tag, value in _finalize_fields(block):
        data = value if isinstance(value, bytes) else value.SerializeToString()
        yield tag + encode_varint(len(data))
        yield data


def finalize_chunks(block: ResponseFinalizeBlock) -> Iterator[bytearray]:
    """Stream one Response.finalize_block frame with bounded socket writes."""
    pending = bytearray()
    for part in _finalize_parts(block):
        view = memoryview(part)
        while view:
            space = _WRITE_CHUNK - len(pending)
            pending.extend(view[:space])
            view = view[space:]
            if len(pending) == _WRITE_CHUNK:
                yield pending
                pending = bytearray()
    if pending:
        yield pending


async def read_message(
    reader: StreamReader, message_class: type[Message], *, max_bytes: int = _MAX_FRAME_BYTES
) -> Message:
    """Read one length-delimited protobuf, consuming each frame field once."""
    length = 0
    for shift in range(0, 64, 7):
        byte = (await reader.readexactly(1))[0]
        length |= (byte & 0x7F) << shift
        if byte < 0x80:
            if length > max_bytes:
                raise ValueError("ABCI frame length exceeds the protobuf size limit")
            return message_class.FromString(await reader.readexactly(length))
    raise ValueError("Invalid ABCI frame length varint")

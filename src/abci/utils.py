"""
Various utils
"""

import logging
from asyncio import StreamReader
from io import BytesIO

from google.protobuf.message import Message

# The protobuf frame size used by CometBFT's ABCI decoder.
_MAX_FRAME_BYTES = 2**31 - 1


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


def decode_varint(stream: BytesIO) -> int:
    """
    Decode bytes into int
    """
    shift = 0
    result = 0
    while True:
        i = _read_one(stream)
        result |= (i & 0x7F) << shift
        shift += 7
        if not (i & 0x80):
            break
    return result


def _read_one(stream: BytesIO) -> int:
    """
    Read 1 byte, converting it into an int
    """
    c = stream.read(1)
    if c == b"":
        raise EOFError("Unexpected EOF while reading bytes")
    return ord(c)


def write_message(message: Message) -> bytes:
    """
    Write length prefixed protobuf message
    """
    buffer = BytesIO(b"")
    bz = message.SerializeToString()
    buffer.write(encode_varint(len(bz)))
    buffer.write(bz)
    return buffer.getvalue()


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


def read_messages(reader: BytesIO, message_class):
    """
    Return an iterator over the messages found in the byte stream.
    """
    while True:
        start_pos = reader.tell()
        try:
            length = decode_varint(reader)
        except EOFError:
            # Not enough data to read the length, reset and wait for more data
            reader.seek(start_pos)
            break  # Exit the loop to wait for more data

        data = reader.read(length)
        if len(data) < length:
            # Not enough data to read the full message, reset and wait
            reader.seek(start_pos)
            break  # Exit the loop to wait for more data

        # Parse the message
        msg = message_class()
        msg.ParseFromString(data)
        yield msg

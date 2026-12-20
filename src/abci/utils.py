"""Length-prefixed protobuf framing and application logging."""

import logging
from asyncio import StreamReader

from google.protobuf.message import Message

# Maximum protobuf message length. The transport applies smaller role-specific limits.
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


def write_message(message: Message) -> bytes:
    payload = message.SerializeToString()
    return encode_varint(len(payload)) + payload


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

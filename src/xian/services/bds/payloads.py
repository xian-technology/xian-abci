from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from xian_runtime_types.encoding import decode_wire_numbers

from xian.services.bds.serializer import canonical_json_value as _canonical_json_value


@dataclass(slots=True, frozen=True)
class BdsTransactionPayload:
    tx_index: int
    envelope: dict[str, Any]
    payload: dict[str, Any]
    tx_result: dict[str, Any]


SPOOL_FORMAT_VERSION = 4


def _protocol(value) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("BDS block payload requires the protocol the block ran under")
    return value


def _spool_hash(value, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid BDS spool {field}")
    return value


def _spool_metadata(raw) -> dict[str, Any]:
    meta = decode_wire_numbers(raw)
    if not isinstance(meta, dict) or type(meta.get("height")) is not int or meta["height"] < 1:
        raise ValueError("invalid BDS spool block_meta.height")
    _spool_hash(meta.get("hash"), "block_meta.hash")
    if type(meta.get("nanos")) is not int:
        raise ValueError("invalid BDS spool block_meta.nanos")
    return meta


@dataclass(slots=True, frozen=True)
class BdsBlockPayload:
    block_meta: dict[str, Any]
    block_time: datetime
    app_hash: str
    # The protocol the block ran under (``schedule_protocol_at``).
    protocol: int
    transactions: list[BdsTransactionPayload] = field(default_factory=list)
    state_patches: list[dict[str, Any]] = field(default_factory=list)
    state_patch_hash: str | None = None
    # What the chain itself changed: the "events" and "state" of a receipt.
    system_receipt: dict[str, Any] | None = None

    def __post_init__(self):
        _protocol(self.protocol)

    def to_spool_dict(self) -> dict[str, Any]:
        return {
            "version": SPOOL_FORMAT_VERSION,
            "protocol": self.protocol,
            "block_meta": _canonical_json_value(self.block_meta),
            "block_time": self.block_time.astimezone(UTC).isoformat(),
            "app_hash": self.app_hash,
            "transactions": [
                {
                    "tx_index": tx.tx_index,
                    "envelope": json.loads(json.dumps(tx.envelope)),
                    "payload": json.loads(json.dumps(tx.payload)),
                    "tx_result": _canonical_json_value(tx.tx_result),
                }
                for tx in self.transactions
            ],
            "state_patches": _canonical_json_value(self.state_patches),
            "state_patch_hash": self.state_patch_hash,
            "system_receipt": _canonical_json_value(self.system_receipt),
        }

    @classmethod
    def from_spool_dict(cls, data: dict[str, Any]) -> BdsBlockPayload:
        if data.get("version") != SPOOL_FORMAT_VERSION:
            raise ValueError("unsupported BDS spool format version")
        patches = data.get("state_patches", [])
        if not isinstance(patches, list):
            raise ValueError("invalid BDS spool state_patches")
        return cls(
            protocol=_protocol(data.get("protocol")),
            block_meta=_spool_metadata(data["block_meta"]),
            block_time=datetime.fromisoformat(data["block_time"]),
            app_hash=_spool_hash(data["app_hash"], "app_hash"),
            transactions=[
                BdsTransactionPayload(
                    tx_index=tx["tx_index"],
                    envelope=tx["envelope"],
                    payload=tx["payload"],
                    tx_result=decode_wire_numbers(tx["tx_result"]),
                )
                for tx in data.get("transactions", [])
            ],
            state_patches=decode_wire_numbers(patches),
            state_patch_hash=data.get("state_patch_hash"),
            system_receipt=decode_wire_numbers(data["system_receipt"]),
        )

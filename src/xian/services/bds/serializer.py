from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from xian_runtime_types.encoding import normalize_wire_numbers


def canonical_json_value(value: Any) -> Any:
    return normalize_wire_numbers(value)


def canonical_json_text(value: Any) -> str:
    return json.dumps(canonical_json_value(value), separators=(",", ":"))


def canonical_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# PostgreSQL rejects U+0000 in text, including JSONB strings and object keys.
# Prefix each of the first two controls with U+0001 and identify it by digit.
# This preserves prefix searches and distinguishes literal backslash escapes.
def postgres_text(value: str) -> str:
    return value.replace("\x01", "\x011").replace("\0", "\x010")


def _restore_text(value: str) -> str:
    return value.replace("\x010", "\0").replace("\x011", "\x01")


# Skip pairs of backslashes before matching actual JSON control escapes.
_JSON_CONTROL = re.compile(r"\\\\|\\u000([01])")
_JSON_STORED_CONTROL = re.compile(r"\\\\|\\u0001([01])")


def postgres_json(text: str) -> str:
    """Encode an already serialized JSON document, preserving number spellings."""
    if r"\u000" not in text:
        return text
    return _JSON_CONTROL.sub(lambda m: r"\u0001" + m[1] if m[1] else m[0], text)


def _restore_json(text: str) -> str:
    if r"\u0001" not in text:
        return text
    return _JSON_STORED_CONTROL.sub(lambda m: r"\u000" + m[1] if m[1] else m[0], text)


_JSON_FIELDS = {
    "payload",
    "envelope",
    "result",
    "data",
    "data_indexed",
    "value",
    "current_value",
    "previous_value",
    "patches",
    "token_name",
    "token_symbol",
    "token_logo_url",
    "balance",
}
_TEXT_FIELDS = {"key", "source", "event", "recipient_key"}


def projected_row(row) -> dict:
    """Decode only projected fields. Metadata and raw snapshot rows stay untouched."""
    record = dict(row)
    for field in _JSON_FIELDS.intersection(record):
        if isinstance(record[field], str):
            record[field] = _restore_json(record[field])
    for field in _TEXT_FIELDS.intersection(record):
        if isinstance(record[field], str):
            record[field] = _restore_text(record[field])
    return record

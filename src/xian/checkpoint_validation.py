"""Canonical checkpoint fields shared by recovery and full-store verification."""

import re

from xian.evidence_policy import INT64_MAX


def canonical_hex(value: object, label: str, *, length: int = 64) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{%d}" % length, value) is None:
        raise ValueError(f"{label} must be lowercase {length}-hex")
    return value


def canonical_integer(value: object, label: str, *, minimum=1, maximum=INT64_MAX) -> int:
    if type(value) is not str or re.fullmatch(r"0|-?[1-9][0-9]*", value) is None:
        raise ValueError(f"{label} must be a canonical decimal string")
    # Reject excessive input before Python's arbitrary precision conversion.
    if len(value) > 32:
        raise ValueError(f"{label} is outside its supported range")
    number = int(value)
    if not minimum <= number <= maximum:
        raise ValueError(f"{label} is outside its supported range")
    return number

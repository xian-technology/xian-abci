"""The execution schedule a new chain stores (`__execution_policy`), for tests
that stage chain state by hand."""

import json

from xian.execution_policy import (
    EXECUTION_POLICY_KEY,
    PUBLIC_SCHEDULE_LIMITS,
    initial_schedule_text,
)


def genesis_schedule(limits=PUBLIC_SCHEDULE_LIMITS) -> dict:
    """The stored schedule object; ``json.loads`` keeps its canonical order."""
    return json.loads(initial_schedule_text(limits))


def schedule_genesis(limits=PUBLIC_SCHEDULE_LIMITS) -> dict:
    """The smallest genesis a node home can bootstrap its schedule from."""
    return {"genesis": [{"key": EXECUTION_POLICY_KEY, "value": genesis_schedule(limits)}]}


def genesis_schedule_text(limits=PUBLIC_SCHEDULE_LIMITS) -> str:
    """The stored schedule's canonical text (what ``/execution_schedule``
    serves)."""
    return initial_schedule_text(limits)

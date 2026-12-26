"""Shared input boundaries for node service configuration."""

import math
from collections.abc import Mapping
from typing import get_type_hints

# TOML gives each value its type. A text like "false" is not one of them.
_KINDS = {
    bool: ((bool,), "true or false"),
    int: ((int,), "an integer"),
    float: ((int, float), "a number"),
    str: ((str,), "text"),
}


def finite_float(value: object, *, name: str) -> float:
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be finite") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def check_types(settings: Mapping[str, object], fields_of: type, *, prefix: str = "") -> None:
    """Refuse a value that is not of the type its field in `fields_of` declares."""
    for name, declared in get_type_hints(fields_of).items():
        if name not in settings:
            continue
        value = settings[name]
        accepted = getattr(declared, "__args__", (declared,))
        if type(value) in accepted:  # Also None, where a field may be left out.
            continue
        kinds, description = _KINDS[accepted[0]]
        if type(value) not in kinds:
            raise ValueError(f"{prefix}{name} must be {description}")

"""Validate JSON containers without implicit coercions."""
from __future__ import annotations

import math


def _require_list(value: object) -> object:
    # Pydantic 2.5 still coerces tuples for lists despite model strict=True.
    if type(value) is not list:
        raise ValueError("expected a list")
    return value


def _check_json_value(value: object, ancestors: set[int] | None = None) -> None:
    """Reject Python-only values before JsonValue can coerce them.

    Repeated references to the same container are legal JSON trees when
    serialized; references back to an ancestor are cycles and are rejected.
    """
    value_type = type(value)
    if value is None or value_type in (str, bool, int):
        return
    if value_type is float:
        if not math.isfinite(value):
            raise ValueError("literal value must not contain NaN or Infinity")
        return
    if value_type not in (dict, list):
        raise ValueError("literal value must contain only JSON types")
    if ancestors is None:
        ancestors = set()
    identity = id(value)
    if identity in ancestors:
        raise ValueError("literal value must not contain a reference cycle")
    ancestors.add(identity)
    try:
        if value_type is dict:
            for key, child in value.items():
                if type(key) is not str:
                    raise ValueError("literal object keys must be strings")
                _check_json_value(child, ancestors)
        else:
            for child in value:
                _check_json_value(child, ancestors)
    finally:
        ancestors.remove(identity)

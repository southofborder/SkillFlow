"""Test literal values with the same predicates as the forward solver."""
from __future__ import annotations


_MISSING = object()
_UNKNOWN = object()


def _select_literal(value, path):
    for step in path:
        if type(step) is str and type(value) is dict and step in value:
            value = value[step]
        elif type(step) is int and type(value) is list and 0 <= step < len(value):
            value = value[step]
        else:
            return _MISSING
    return value


def _equal_scalar(value, literal):
    if type(value) in (int, float) and type(literal) in (int, float):
        return value == literal
    return type(value) is type(literal) and value == literal


def _matches(test, value):
    kind = test["kind"]
    if kind == "equals":
        return _equal_scalar(value, test["value"])
    if kind == "js_truthy":
        # All JSON objects and arrays, including empty ones, are truthy in JS.
        return value is not _MISSING and (isinstance(value, (dict, list)) or bool(value))
    return {"object": type(value) is dict, "array": type(value) is list,
            "string": type(value) is str, "nonempty_string": type(value) is str and bool(value),
            "null": value is None, "missing": value is _MISSING}[kind]


def literal_choice(value, selector):
    if selector["tests"][0]["kind"] == "python_exception":
        raise ValueError("A JSON literal cannot identify a Python thrown exception")
    value = _select_literal(value, selector["path"])
    if selector.get("property") == "cardinality" and isinstance(value, list):
        value = len(value)
    return next((i for i, test in enumerate(selector["tests"]) if _matches(test, value)), len(selector["tests"]))

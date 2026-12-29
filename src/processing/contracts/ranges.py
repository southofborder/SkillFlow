"""Compare field paths and declared interface ranges."""
from __future__ import annotations


def prefix(a, b):
    return len(a) <= len(b) and all(x == y or x == {"kind": "each"} and type(y) is int
        or y == {"kind": "each"} and type(x) is int
        or x == {"kind": "each"} and isinstance(y, dict) and y.get("kind") == "element"
        or y == {"kind": "each"} and isinstance(x, dict) and x.get("kind") == "element" for x, y in zip(a, b))


def covers(a, b):
    return len(a) <= len(b) and all(x == y or x == {"kind": "each"}
        and (type(y) is int or isinstance(y, dict) and y.get("kind") == "element") for x, y in zip(a, b))


def overlaps(a, b):
    return prefix(a, b) or prefix(b, a)

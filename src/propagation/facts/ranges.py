"""Project, compare and subtract ranges of original content."""
from __future__ import annotations

from copy import deepcopy

from skillflow.common.llm.recording import canonical_sha256


def _step_matches(left, right):
    if left == right:
        return True
    if isinstance(left, dict) and left.get("kind") == "each":
        return type(right) is int or isinstance(right, dict) and right.get("kind") in {"each", "element"}
    if isinstance(right, dict) and right.get("kind") == "each":
        return type(left) is int or isinstance(left, dict) and left.get("kind") in {"each", "element"}
    return False


def prefix(left, right):
    """Symbolic each matches an element or index, never a field named '*'."""
    return len(left) <= len(right) and all(_step_matches(a, b) for a, b in zip(left, right))


def covers(left, right):
    """One symbolic member is not the same range as every possible member."""
    return len(left) <= len(right) and all(a == b or isinstance(a, dict) and a.get("kind") == "each"
        and (type(b) is int or isinstance(b, dict) and b.get("kind") in {"each", "element"})
        for a, b in zip(left, right))


def _paths(values):
    return [value for _, value in sorted({canonical_sha256(p): deepcopy(p) for p in values}.items())]


def dominates(left, right):
    """Drop redundant routes of one declaration, never merge declarations."""
    ranks = {"direct": 0, "derived": 1, "possible": 2}
    if left["declaration_id"] != right["declaration_id"] or left["property"] != right["property"]:
        return False
    if ranks[left["relation"]] > ranks[right["relation"]] or not covers(left["path"], right["path"]):
        return False
    if left["path"] == right["path"] and left["excluded_paths"] == right["excluded_paths"]:
        return True
    return not any(prefix(p, right["path"]) or prefix(right["path"], p) for p in left["excluded_paths"])


def cut(signal, excluded):
    """Remove a content range without reviving it through a provenance edge."""
    if any(covers(p, signal["path"]) for p in excluded):
        return None
    result = deepcopy(signal)
    result["excluded_paths"] = _paths([*signal["excluded_paths"],
        *(p for p in excluded if prefix(signal["path"], p))])
    return result


def select(signal, path):
    """Project a range into an existing part; no Data is allocated or refined."""
    if any(covers(p, path) for p in signal["excluded_paths"]):
        return None
    if prefix(path, signal["path"]):
        result = deepcopy(signal)
        result["path"] = signal["path"][len(path):]
    elif prefix(signal["path"], path):
        # A structure-only annotation is about that structure, not every value
        # reachable from it. A whole-value declaration does cover its parts.
        if signal["property"] != "value":
            return None
        result = deepcopy(signal)
        result["path"] = []
        # A sensitive document is not evidence that every proper subfield is
        # independently sensitive. Keep a candidate, not copied plaintext.
        result["relation"] = "possible"
    else:
        return None
    result["excluded_paths"] = _paths([p[len(path):] for p in signal["excluded_paths"] if prefix(path, p)])
    return result


def embed(signal, path):
    return {**deepcopy(signal), "path": [*deepcopy(path), *signal["path"]],
            "excluded_paths": [[*deepcopy(path), *p] for p in signal["excluded_paths"]]}

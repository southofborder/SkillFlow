"""Finite shape queries through immutable loop/selection relation views.

Never unfold recursive accumulations or execute user opcodes. Re-entering a
family leaves shape unknown, while explicit finite source lists remain exact.
"""
from __future__ import annotations

from typing import NamedTuple


class AtLeast(NamedTuple):
    minimum: int


def collection_length(data, options):
    """Count finite appends. A backedge contributes no further proven lower bound."""
    lengths = {}

    def length(identity):
        if identity not in lengths:
            lengths[identity] = AtLeast(0)
            lengths[identity] = combined(content_options(data, identity))
        return lengths[identity]

    def measure(item):
        if item["form"] == "literal" and isinstance(item["value"], list):
            return len(item["value"])
        if item["form"] == "known_parts" and item.get("parts_complete"):
            keys = {p["path"][0] for p in item["parts"]}
            if keys == set(range(len(keys))):
                return len(keys)
        if item["form"] == "mapped_collection":
            return length(item["base"])
        if item["form"] == "accumulated_collection":
            before = length(item["base"])
            added = 1 if item["mode"] == "item" else length(item["added"])
            if type(before) is int and type(added) is int:
                return before + added
            return AtLeast(minimum(before) + minimum(added))
        return AtLeast(0)

    def minimum(value):
        return value.minimum if isinstance(value, AtLeast) else value

    def combined(contents):
        values = {measure(c) for c in contents}
        if len(values) == 1:
            return values.pop()
        return AtLeast(min(map(minimum, values), default=0))

    return combined(options)


def content_description(data, identity):
    """Read content without copying the entire origin and dependency graph."""
    if hasattr(data, "_entry"):
        return data._entry(identity).data.content.model_dump(mode="json")
    value = data.get(identity)
    return value.content.model_dump(mode="json") if hasattr(value, "model_dump") else value["content"]


def content_options(data, identity, seen=frozenset()):
    if identity in seen:
        return [{"form": "opaque"}]
    return _contents(data, content_description(data, identity), seen | {identity})


def object_keys(data, versions):
    """Exact own keys shared by every recorded version, or None for an open shape."""
    memo = {}

    def keys(content):
        kind = content["form"]
        if kind == "literal" and isinstance(content["value"], dict):
            return frozenset(content["value"])
        if kind == "known_parts" and content.get("parts_complete"):
            names = frozenset(p["path"][0] for p in content["parts"])
            return names if names and all(isinstance(k, str) for k in names) else None
        if kind in {"field_updates", "whole_except"}:
            base = common((content["base"],))
            if base is None:
                return None
            if kind == "whole_except":
                return base.difference(p[0] for p in content["excluded_parts"] if len(p) == 1)
            names = {p["path"][0] for p in content["updates"]}
            if all(isinstance(k, str) for k in names):
                return base.union(names)

    def common(ids):
        shapes = set()
        for identity in ids:
            if identity not in memo:
                memo[identity] = None  # Recursive accumulator.
                options = {keys(c) for c in content_options(data, identity)}
                if len(options) == 1:
                    memo[identity] = options.pop()
            shapes.add(memo[identity])
        return shapes.pop() if len(shapes) == 1 else None

    return common(versions)


def _contents(data, content, seen):
    if content["form"] == "loop_summary":
        return [result for variant in content["variants"] for result in _contents(data, variant["content"], seen)] or [{"form": "opaque"}]
    if content["form"] == "selection":
        return _select(data, content["base"], content["path"], seen)
    return [content]


def _select(data, base, path, seen, accumulated=None):
    values = content_options(data, base, seen)
    if not path:
        return values
    result = []
    for content in values:
        form = content["form"]
        if form == "literal":
            pending = [content["value"]]
            for step in path:
                selected = []
                for value in pending:
                    if type(step) is int and type(value) is list and 0 <= step < len(value):
                        selected.append(value[step])
                    elif type(step) is str and type(value) is dict and step in value:
                        selected.append(value[step])
                    elif type(step) is dict and step.get("kind") == "element" and type(value) is list:
                        selected.extend(value)
                pending = selected
            result.extend({"form": "literal", "value": value} for value in pending)
        elif form == "accumulated_collection" and isinstance(path[0], dict) and path[0].get("kind") == "element":
            # Union member alternatives once per source, even when the
            # previous accumulator reaches this same loop family again.
            if accumulated is None:
                accumulated = {base}
            for key in ("base", "added"):
                identity = content[key]
                if key == "added" and content["mode"] == "item":
                    result.extend(_select(data, identity, path[1:], seen | {base}))
                elif identity not in accumulated:
                    accumulated.add(identity)
                    result.extend(_select(data, identity, path, seen, accumulated))
        elif form == "known_parts":
            matching = [part for part in content["parts"] if path[:len(part["path"])] == part["path"]]
            descendants = [part for part in content["parts"] if part["path"][:len(path)] == path and len(part["path"]) > len(path)]
            for part in matching:
                result.extend(_select(data, part["data"], path[len(part["path"]):], seen))
            if not matching and descendants:
                result.append({"form": "known_parts", "parts_complete": content.get("parts_complete", False),
                    "parts": [{"path": part["path"][len(path):], "data": part["data"]} for part in descendants]})
            elif not matching and not content.get("parts_complete"):
                result.append({"form": "opaque"})
        elif form == "whole_except":
            if not any(path[:len(excluded)] == excluded for excluded in content["excluded_parts"]):
                result.extend(_select(data, content["base"], path, seen))
        elif form == "field_updates":
            updates = [part for part in content["updates"] if path[:len(part["path"])] == part["path"]]
            if updates:
                for part in updates:
                    result.extend(_select(data, part["data"], path[len(part["path"]):], seen))
            elif any(part["path"][:len(path)] == path for part in content["updates"]):
                # Selecting an ancestor includes these updates. Returning its
                # old base could incorrectly prove an empty collection.
                result.append({"form": "opaque"})
            else:
                result.extend(_select(data, content["base"], path, seen))
        else:
            result.append({"form": "opaque"})
    return result

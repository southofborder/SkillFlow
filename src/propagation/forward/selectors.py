"""Conservative finite classification of recorded data, preserving absent fields."""
from __future__ import annotations

import json
from functools import lru_cache

from skillflow.common.llm.recording import canonical_sha256
from skillflow.processing.units.literals import (
    _MISSING, _UNKNOWN, _equal_scalar, _matches, _select_literal,
)
from skillflow.propagation.data.summary import AtLeast, collection_length, content_description


def _values(data, identity, path, seen=frozenset(), *, presence=False):
    marker = (identity, tuple(path))
    if marker in seen or any(node == identity for node, _ in seen):
        yield _UNKNOWN
        return
    content = content_description(data, identity)
    yield from _options(data, content, path, seen | {marker}, presence)


def _options(data, content, path, seen, presence):
    form = content["form"]
    if form == "literal":
        yield _select_literal(content["value"], path, invalid=_UNKNOWN if presence else _MISSING)
    elif form == "opaque" and content.get("known_object") and not path:
        yield {}
    elif form == "loop_summary" and content["variants"]:
        for variant in content["variants"]:
            yield from _options(data, variant["content"], path, seen, presence)
    elif form == "selection" and all(type(x) in (int, str) for x in content["path"]):
        yield from _values(data, content["base"], [*content["path"], *path], seen, presence=presence)
    elif form == "whole_except":
        if any(path[:len(p)] == p for p in content["excluded_parts"]):
            yield _MISSING
        else:
            yield from _values(data, content["base"], path, seen, presence=presence)
    elif form in {"known_parts", "field_updates"}:
        if presence and form == "known_parts" and not content.get("parts_complete"):
            # A requested projection of an open source is not proof it was supplied.
            yield _UNKNOWN
            return
        for part in content["updates" if form == "field_updates" else "parts"]:
            prefix = part["path"]
            if presence and path == prefix:
                # The member exists even when its value is opaque.
                yield True
                return
            if path[:len(prefix)] == prefix:
                yield from _values(data, part["data"], path[len(prefix):], seen, presence=presence)
                return
            if prefix[:len(path)] == path:
                yield {} if type(prefix[len(path)]) is str else []
                return
        if form == "field_updates":
            yield from _values(data, content["base"], path, seen, presence=presence)
        elif presence and path and any(type(part["path"][0]) is not type(path[0]) for part in content["parts"]):
            yield _UNKNOWN
        else:
            yield _MISSING if path and content.get("parts_complete") else _UNKNOWN
    else:
        yield _UNKNOWN


def field_presence(data, identity, path):
    """Only agreement across current alternatives proves a branch outcome."""
    seen = set()
    for value in _values(data, identity, path, presence=True):
        if value is _UNKNOWN:
            return None
        seen.add(value is not _MISSING)
    return next(iter(seen)) if len(seen) == 1 else None


def boolean_outcomes(data, identity):
    """Follow aliases of case results without coercing non-Boolean values."""
    truths = set()
    for value in _values(data, identity, []):
        if type(value) is not bool:
            return {False, True}
        truths.add(value)
    return truths


def selector_outcomes(data, identity, selector):
    tests = selector["tests"]
    outcomes = set()
    if tests[0]["kind"] == "python_exception":
        from skillflow.propagation.data.summary import content_options
        from skillflow.common.source.python_exceptions import exception_match
        options = content_options(data, identity)
        for content in options or [{}]:
            outcomes.update(0 if match else 1 for match in
                            exception_match(content.get("python_exception_type"), tests[0]["classes"]))
    else:
        outcomes = _json_outcomes(data, identity, selector)
    content = content_description(data, identity)
    saved = content.get("bindings", {})
    return {i for i in outcomes if compatible_bindings(saved, selector_binding(data, identity, selector, i))}


def _lengths(data, identity, path):
    """A shape witness like [] from a partial view is not proof of length zero."""
    from skillflow.propagation.data.summary import _select
    options = _select(data, identity, path, frozenset())
    if path and not options:
        yield _MISSING
    for content in options:
        if content.get("form") == "literal" and content["value"] is None:
            yield _MISSING
        else:
            size = collection_length(data, [content])
            yield _UNKNOWN if size == AtLeast(0) else size


def _python_values(data, identity, path):
    # A symbolic element describes possible members. Only a literal, a
    # complete shape or a proven bound establishes emptiness or non-emptiness.
    from skillflow.propagation.data.summary import _select
    contents = _select(data, identity, path, frozenset())
    if not contents:
        yield _UNKNOWN
    for content in contents:
        if content["form"] == "literal":
            yield content["value"]
        elif content["form"] == "known_parts" and content.get("parts_complete") and all(
                type(part["path"][0]) in (str, int) for part in content["parts"]):
            yield bool(content["parts"])
        elif content["form"] in {"accumulated_collection", "mapped_collection"}:
            size = collection_length(data, [content])
            yield _UNKNOWN if size == AtLeast(0) else size
        else:
            yield _UNKNOWN


def _json_outcomes(data, identity, selector):
    tests = selector["tests"]
    outcomes = set()
    if tests == [{"kind": "missing"}] and selector["path"] and not selector.get("property"):
        found = field_presence(data, identity, selector["path"])
        if not found:
            return {0, 1} if found is None else {0}
        # An explicit undefined occupies a real member but still selects
        # the default arm. A structure-only presence test stops above.
        return {int(value is not _MISSING) for value in _values(data, identity, selector["path"])}
    observations = _lengths if selector.get("property") == "cardinality" else _values
    if tests == [{"kind": "python_truthy"}] and observations is _values:
        observations = _python_values
    for value in observations(data, identity, selector["path"]):
        if value is _UNKNOWN:
            return set(range(len(tests) + 1))
        elif isinstance(value, AtLeast):
            for i, test in enumerate(tests):
                if test["kind"] in {"js_truthy", "python_truthy"}:
                    outcomes.add(i)
                    break
                if (test["kind"] == "equals" and type(test["value"]) in (int, float)
                        and test["value"] >= value.minimum):
                    outcomes.add(i)
            else:
                outcomes.add(len(tests))
        else:
            outcomes.add(next((i for i, test in enumerate(tests) if _matches(test, value)), len(tests)))
    return outcomes


def observed_children(data, identities, path):
    """Concrete child edit sites at a selected subject, preserving its containing value."""
    if not all(type(step) in (str, int) for step in path):
        return
    for identity in identities:
        for value in _values(data, identity, path):
            yield from _children(value, path)


def literal_children(value, path):
    yield from _children(_select_literal(value, path), path)


def _children(value, path):
    if isinstance(value, dict):
        yield from ([*path, key] for key in value)
    elif isinstance(value, list):
        yield from ([*path, index] for index in range(len(value)))


def _selector_subject(data, identity, path, prop=None):
    seen = set()
    while identity not in seen:
        seen.add(identity)
        content = content_description(data, identity)
        if content.get("form") == "loop_summary" and content["scope"].startswith("selector-route:"):
            identity = content["scope"].removeprefix("selector-route:")
            continue
        if (content["form"] == "loop_summary" and len(content["variants"]) == 1
                and not content["scope"].startswith("loop:")):
            content = content["variants"][0]["content"]
        if content["form"] != "selection" or not all(type(step) in (str, int) for step in content["path"]):
            break
        path = [*content["path"], *path]
        identity = content["base"]
    return "selector:" + canonical_sha256([identity, path, prop] if prop else [identity, path]) + ":"


_TYPE_DOMAINS = {"object": {"object", "empty_object"}, "array": {"array", "empty_array"}, "string": {"empty", "text"},
                 "nonempty_string": {"text"}, "null": {"null"}, "missing": {"missing"},
                 "js_truthy": {"object", "empty_object", "array", "empty_array", "text", "true", "nonzero"},
                 "python_truthy": {"object", "array", "text", "true", "nonzero"}}
_ATOMS = set.union(*_TYPE_DOMAINS.values(), {"false", "zero"})


@lru_cache(maxsize=8192)
def _consistent_subject(claims):
    """Decide a conjunction for one immutable subject in the supported JSON predicate language."""
    allowed = _ATOMS.copy()
    equalities = []
    for encoded, truth in claims:
        if encoded.startswith("equals:"):
            value = json.loads(encoded[7:])
            if type(value) not in (str, int, float, bool, type(None)):
                return False
            equalities.append((value, truth))
        elif truth:
            allowed.intersection_update(_TYPE_DOMAINS[encoded])
        else:
            allowed.difference_update(_TYPE_DOMAINS[encoded])
    if not allowed:
        return False
    for value, truth in equalities:
        if truth:
            atom = _scalar_atom(value)
            return atom in allowed and all(
                _equal_scalar(value, other) == required for other, required in equalities)
        # Finite exclusions can exhaust a singleton but cannot exhaust numbers or nonempty text.
        atom = _scalar_atom(value)
        if atom in {"null", "empty", "true", "false", "zero"}:
            allowed.discard(atom)
    return bool(allowed)


def _scalar_atom(value):
    if value is None:
        return "null"
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is str:
        return "text" if value else "empty"
    return "zero" if value == 0 else "nonzero"


def consistent_bindings(bindings):
    grouped = {}
    for key, value in bindings.items():
        if key.startswith("selector:"):
            pieces = key.split(":", 2)
            if len(pieces) != 3 or value not in {"0", "1"}:
                return False
            _, subject, predicate = pieces
            if predicate not in _TYPE_DOMAINS and not predicate.startswith("equals:"):
                return False
            grouped.setdefault(subject, []).append((predicate, value == "1"))
    return all(_consistent_subject(tuple(sorted(claims))) for claims in grouped.values())


def compatible_bindings(left, right):
    if any(key in left and left[key] != value for key, value in right.items()):
        return False
    return consistent_bindings({**left, **right})


def selector_binding(registry, identity, selector, outcome):
    # A loop family can summarize several dynamic versions. Its stable ID
    # alone cannot prove all its observations made the same choice.
    fact = getattr(registry, "facts", {}).get(identity)
    if fact and fact["scope"] in registry.scopes.values():
        return {}
    prefix = _selector_subject(registry, identity, selector["path"], selector.get("property"))
    decisions = {}
    for index, test in enumerate(selector["tests"][:outcome + 1]):
        key = test["kind"]
        if key == "python_exception":
            decisions["python-handler:" + prefix + ",".join(sorted(test["classes"]))] = "1" if index == outcome else "0"
            continue
        if key == "equals":
            key += ":" + json.dumps(test["value"], ensure_ascii=False, separators=(",", ":"))
        decisions[prefix + key] = "1" if index == outcome else "0"
    return decisions


def routed_identity(registry, identity, bindings):
    from skillflow.propagation.data import SelectionContent, Origin, Dependency
    existing = registry.bindings(identity)
    if existing == bindings:
        return identity
    fact = registry.facts.get(identity)
    base = (fact["scope"].removeprefix("selector-route:") if fact and fact["scope"].startswith("selector-route:")
            else identity)
    return registry.family_id("selector-route:" + base, ["selector-route", base], [base],
        SelectionContent(base=base, path=[]), Origin(at="typed branch selector", inputs=[base],
        dependencies=[Dependency(data=base, relation="derived")]), bindings={**existing, **bindings})


def scalar_projection(registry, identity):
    """Carry a source-proven non-container constraint on this version through merges."""
    if not hasattr(registry, "bindings"):
        return identity
    selector = {"path": [], "tests": [{"kind": "object"}, {"kind": "array"}]}
    outcomes = selector_outcomes(registry, identity, selector)
    if 2 not in outcomes or outcomes == {2}:
        return identity  # A known value already determines its own shape.
    proof = selector_binding(registry, identity, selector, 2)
    return routed_identity(registry, identity, proof) if proof else identity

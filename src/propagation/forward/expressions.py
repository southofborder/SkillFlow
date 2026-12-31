"""Typed compute expressions over the actual inputs of one operation candidate."""
from __future__ import annotations

from dataclasses import dataclass
from operator import ge, gt, le, lt

from skillflow.processing.units.expressions import expression_slots
from skillflow.processing.units.literals import _MISSING, _select_literal as select_literal
from skillflow.propagation.data import KnownPartsContent, LiteralContent, OpaqueContent, SelectionContent
from skillflow.propagation.data.summary import AtLeast, _select, collection_length


_UNKNOWN, _INVALID, _PRESENT = object(), object(), object()
_ORDERED = {"lt": lt, "le": le, "gt": gt, "ge": ge}


@dataclass(frozen=True)
class _Projection:
    identity: str
    path: tuple = ()


@dataclass(frozen=True)
class _Shape:
    container: type
    size: int | None = None


def _select_literal(value, path):
    return select_literal(value, path, invalid=_INVALID)


def _part_shape(paths):
    heads = {path[0] for path in paths}
    if heads and all(type(item) is str for item in heads):
        return _Shape(dict)
    if heads and all(type(item) is int for item in heads):
        return _Shape(list, len(heads) if max(heads) + 1 == len(heads) else None)
    return _UNKNOWN


def _inspect(registry, identity, path, seen=frozenset()):
    # Loop equations can gain variants during convergence. Folding a partial
    # family would turn a tentative value into a permanent concrete fact.
    if identity in seen:
        return _UNKNOWN
    content = registry.get(identity).content
    seen = seen | {identity}
    if isinstance(content, LiteralContent):
        return _select_literal(content.value, path)
    if isinstance(content, SelectionContent) and all(type(step) in (str, int) for step in content.path):
        return _inspect(registry, content.base, (*content.path, *path), seen)
    if isinstance(content, KnownPartsContent) and content.parts_complete:
        if not path:
            return _part_shape([part.path for part in content.parts])
        for part in content.parts:
            prefix = tuple(part.path)
            if path[:len(prefix)] == prefix:
                suffix = path[len(prefix):]
                observed = _inspect(registry, part.data, suffix, seen)
                return _PRESENT if not suffix and observed is _UNKNOWN else observed
        descendants = [part.path[len(path):] for part in content.parts if tuple(part.path[:len(path)]) == path]
        if descendants:
            return _part_shape(descendants)
        shape = _part_shape([part.path for part in content.parts])
        if isinstance(shape, _Shape):
            if shape.container is not (dict if type(path[0]) is str else list):
                return _INVALID
            if shape.container is dict or shape.size is not None:
                return _MISSING
    return _UNKNOWN


def _typed_equal(left, right):
    if type(left) is not type(right):
        return False
    if type(left) is list:
        return len(left) == len(right) and all(_typed_equal(a, b) for a, b in zip(left, right))
    if type(left) is dict:
        return left.keys() == right.keys() and all(_typed_equal(left[key], right[key]) for key in left)
    return left == right


def _concrete(value):
    return all(value is not state for state in (_UNKNOWN, _MISSING, _INVALID, _PRESENT)) and not isinstance(value, (_Shape, AtLeast))


def evaluate_compute(expression, registry, operands, selected):
    return compute_with_guard(expression, registry, operands, selected)[0]


@dataclass(frozen=True)
class Comparison:
    """An unresolved Boolean test on one immutable selector subject."""
    subject: str
    key: str
    equal: bool

    def binding(self, truth):
        return {self.key: "1" if truth == self.equal else "0"}


def compute_with_guard(expression, registry, operands, selected):
    """Evaluate one paired input tuple, preserving symbolic exact projection."""
    operands = dict(enumerate(operands))

    def value(arg):
        result = evaluate(arg)
        return _inspect(registry, result.identity, result.path) if isinstance(result, _Projection) else result

    def evaluate(expr):
        op = expr["op"]
        if op == "literal":
            return expr["value"]
        if op == "ref":
            ref = expr["value"]
            if ref["kind"] == "literal":
                return ref["value"]
            ids = {selected[slot] for slot in expression_slots(ref, operands)}
            return _Projection(next(iter(ids))) if len(ids) == 1 else _UNKNOWN
        if op == "field":
            arg = evaluate(expr["arg"])
            path = tuple(expr["path"])
            if isinstance(arg, _Projection):
                return _Projection(arg.identity, arg.path + path)
            return _select_literal(arg, path) if _concrete(arg) else arg
        if op == "present":
            arg = evaluate(expr["arg"])
            if isinstance(arg, _Projection):
                if arg.path:
                    from skillflow.propagation.forward.selectors import field_presence
                    found = field_presence(registry, arg.identity, list(arg.path))
                    return _UNKNOWN if found is None else found
                arg = _inspect(registry, arg.identity, arg.path)
            return False if arg is _MISSING else _UNKNOWN if arg is _UNKNOWN or arg is _INVALID else True
        if op == "count":
            arg = evaluate(expr["arg"])
            if isinstance(arg, _Projection):
                size = collection_length(registry, _select(registry, arg.identity, list(arg.path), frozenset()))
                return _UNKNOWN if size == AtLeast(0) else size
            if isinstance(arg, _Shape):
                return arg.size if arg.container is list and arg.size is not None else _UNKNOWN
            return len(arg) if type(arg) is list else _UNKNOWN
        if op == "not":
            arg = value(expr["arg"])
            return not arg if type(arg) is bool else _UNKNOWN
        if op in {"and", "or"}:
            args = [value(child) for child in expr["args"]]
            if not all(type(arg) is bool for arg in args):
                return _UNKNOWN
            return all(args) if op == "and" else any(args)
        left, right = value(expr["left"]), value(expr["right"])
        # A finite loop summary can prove non-emptiness without an exact count.
        if isinstance(left, AtLeast) and type(right) in (int, float) and right < left.minimum:
            left = left.minimum
        if isinstance(right, AtLeast) and type(left) in (int, float) and left < right.minimum:
            right = right.minimum
        if not (_concrete(left) and _concrete(right)):
            return _UNKNOWN
        if op in {"eq", "ne"}:
            equal = _typed_equal(left, right)
            return equal if op == "eq" else not equal
        if type(left) is type(right) and type(left) in {int, float, str}:
            return _ORDERED[op](left, right)
        return _UNKNOWN

    result = evaluate(expression)
    if isinstance(result, _Projection):
        observed = _inspect(registry, result.identity, result.path)
        if observed is not _MISSING and observed is not _INVALID:
            return SelectionContent(base=result.identity, path=list(result.path)), None
    elif _concrete(result):
        return LiteralContent(value=result), None
    if expression["op"] in {"eq", "ne"} and hasattr(registry, "bindings"):
        from skillflow.propagation.forward.selectors import selector_binding
        left, right = expression["left"], expression["right"]
        for term, constant in ((left, right), (right, left)):
            expected = value(constant)
            count = term["op"] == "count"
            # count has integer type. On an unknown scalar, the expression
            # and JSON selector have different numeric coercion rules.
            if not (type(expected) is int if count else type(expected) in (str, bool, type(None))):
                continue
            subject = evaluate(term["arg"] if count else term)
            if not isinstance(subject, _Projection):
                continue
            selector = {"path": list(subject.path), "tests": [{"kind": "equals", "value": expected}]}
            if count:
                selector["property"] = "cardinality"
            proof = selector_binding(registry, subject.identity, selector, 0)
            if proof:
                test = Comparison(subject.identity, next(iter(proof)), expression["op"] == "eq")
                known = registry.bindings(test.subject).get(test.key)
                if known is not None:
                    return LiteralContent(value=(known == "1") == test.equal), None
                return OpaqueContent(), test
    return OpaqueContent(), None

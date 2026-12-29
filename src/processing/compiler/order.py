"""Derive and validate the dependency order of a compiled event sequence."""
from __future__ import annotations

from skillflow.common.validation import structural_error
from skillflow.processing.units.operations import (
    AtomicOp, ForEachSpec, OperationPosition, iter_scoped_events,
)
from skillflow.processing.units.values import AlternativesRef, LocalRef, ValueRef


def value_refs(operation: AtomicOp) -> list[ValueRef]:
    """Return only indexed operation slots, preserving repetitions."""
    from skillflow.processing.units.uses import value_uses
    return [use.value for use in value_uses(operation)]


def _dependencies(operation):
    from skillflow.processing.units.uses import iter_value_uses
    return (use.value for use in iter_value_uses(operation))


def _local_names(ref: ValueRef) -> set[str]:
    if isinstance(ref, LocalRef):
        return {ref.name}
    if isinstance(ref, AlternativesRef):
        names = set().union(*(_local_names(item) for item in ref.items))
        return names | (_local_names(ref.guard.reference) if ref.guard else set())
    return set()


def operation_key(position):
    """Stable coordinates; None marks the ordinary (non-member) scope."""
    if isinstance(position, dict):
        position = OperationPosition.model_validate(position)
    return (position.event_index, position.body_event_index, position.op_index)


def operation_items(spec):
    return {(e, b, o): op for e, b, event in iter_scoped_events(spec)
            for o, op in enumerate(event.atomic_ops)}


def _required_local_names(ref):
    # Alternatives are may-values: an early observation may use the already
    # available candidate while another arrangement can include a later value.
    return {ref.name} if isinstance(ref, LocalRef) else set()


def structural_precedence(spec):
    """Causal constraints derivable without interpreting free-form text."""
    operations = operation_items(spec)
    edges = set()
    definitions = {}
    for (e, b, o), op in operations.items():
        if o:
            edges.add(((e, b, o - 1), (e, b, o)))
        if getattr(op, "output", None) is not None:
            definitions[(None if b is None else e, op.output)] = (e, b, o)
    for key, op in operations.items():
        scope = None if key[1] is None else key[0]
        for ref in _dependencies(op):
            for name in _required_local_names(ref):
                origin = definitions.get((scope, name), definitions.get((None, name)))
                if origin is not None:
                    edges.add((origin, key))
    # A collection and every outer value used by a member scope must be ready
    # before that scope starts. No artificial operation is added to the wire.
    for e, event in enumerate(spec.events):
        if isinstance(event, ForEachSpec):
            for name in _local_names(event.collection):
                origin = definitions.get((None, name))
                if origin is not None:
                    for key in operations:
                        if key[0] == e and key[1] is not None:
                            edges.add((origin, key))
            if event.output is not None:
                producers = [key for key in operations if key[0] == e and key[1] is not None]
                for key, operation in operations.items():
                    if key[0] == e:
                        continue
                    if any(event.output in _local_names(ref) for ref in _dependencies(operation)):
                        edges.update((producer, key) for producer in producers)
    return edges


def precedence_edges(spec):
    edges = {(operation_key(item.before), operation_key(item.after)) for item in spec.precedence}
    edges |= structural_precedence(spec)
    from skillflow.processing.units.uses import request_precedence
    edges |= request_precedence(spec)
    if spec.order == "fixed":
        keys = list(operation_items(spec))
        edges.update(zip(keys, keys[1:]))
    return edges


def precedence_closure(spec):
    nodes = set(operation_items(spec))
    edges = precedence_edges(spec)
    following = {node: set() for node in nodes}
    for before, after in edges:
        following[before].add(after)
    changed = True
    while changed:
        changed = False
        for node in nodes:
            expanded = following[node] | set().union(*(following[child] for child in following[node]))
            if expanded != following[node]:
                following[node] = expanded
                changed = True
    return following


def validate_precedence(spec):
    nodes = set(operation_items(spec))
    pairs = [(operation_key(item.before), operation_key(item.after)) for item in spec.precedence]
    if len(pairs) != len(set(pairs)):
        raise structural_error("validate_precedence", "", "duplicate precedence constraint")
    if any(before not in nodes or after not in nodes for before, after in pairs):
        raise structural_error("validate_precedence", "", "precedence references a nonexistent operation")
    if any(before == after for before, after in pairs):
        raise structural_error("validate_precedence", "", "precedence cannot order an operation before itself")
    closure = precedence_closure(spec)
    if any(node in after for node, after in closure.items()):
        raise structural_error("validate_precedence", "", "cyclic precedence constraints")
    # References to the same member scope remain local. A body cannot depend
    # on a later external operation while earlier body work must precede it;
    # this would require interleaving a symbolic collection with shared state,
    # outside the single-level member model.
    for e, event in enumerate(spec.events):
        if isinstance(event, ForEachSpec):
            members = {key for key in nodes if key[0] == e and key[1] is not None}
            for outer in nodes - members:
                if any(outer in closure[member] for member in members) and any(member in closure[outer] for member in members):
                    raise structural_error("validate_precedence", "", "precedence requires unsupported scope/shared-state interleaving")


def schedule_dependencies(spec, *, outer_event=None):
    """Collapse member scopes for outer scheduling, retaining atomic granularity.

    Processing segments are never scheduling atoms: their primitive operations
    can interleave with operations of other segments if no constraint forbids it.
    """
    result = {}
    def project(key):
        e, b, o = key
        if outer_event is None:
            return (e, -1) if b is not None else (e, o)
        return (b, o) if e == outer_event and b is not None else None
    for key in operation_items(spec):
        target = project(key)
        if target is not None:
            result.setdefault(target, set())
    for before, after in precedence_edges(spec):
        left, right = project(before), project(after)
        if left is not None and right is not None and left != right:
            result[right].add(left)
    return result

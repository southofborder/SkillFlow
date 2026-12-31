"""Shared typed value uses and unambiguous request/response association.

This module does not evaluate data, parse evidence prose or identify calls by
tool names. A guard controls use of a value, never becomes a request parameter.
"""
from __future__ import annotations

from skillflow.common.validation import structural_error, validation_at

from dataclasses import dataclass
from typing import Any, Literal

from skillflow.common.llm.recording import canonical_sha256


@dataclass(frozen=True)
class ValueUse:
    value: Any
    when: Any | None = None
    role: Literal["value", "control", "receiver"] = "value"
    member_index: int | None = None


def selection_guards(operation):
    """A value-only choice must cover each test and the remaining domain."""
    if operation.op != "compute" or len(operation.inputs) != 1:
        return ()
    from skillflow.processing.units.values import AlternativesRef
    from skillflow.processing.units.evidence import SourceEvidence

    ref = operation.inputs[0]
    if not isinstance(ref, AlternativesRef) or ref.guard is not None:
        return ()
    guards = [v.guard for v in ref.items if isinstance(v, AlternativesRef) and v.guard is not None]
    if (guards and len(guards) == len(ref.items) == len(guards[0].tests) + 1
            and all(g == guards[0].model_copy(update={"outcome": i}) for i, g in enumerate(guards))
            and any(isinstance(e, SourceEvidence) for e in operation.evidences)):
        return guards
    return ()


def value_uses(operation) -> list[ValueUse]:
    """Indexed slots only. Conditional members visit guard then value."""
    from skillflow.processing.units.operations import BuildOp
    from skillflow.processing.units.operations import ReceiveOp
    from skillflow.processing.units.operations import DeliverOp
    from skillflow.processing.units.operations import RawDeliverOp
    from skillflow.processing.units.operations import ComputeOp
    from skillflow.processing.units.operations import PlaceholderOp
    from skillflow.processing.units.operations import WriteOp
    from skillflow.processing.units.operations import SelectPartOp
    from skillflow.processing.units.operations import ExcludePartsOp
    from skillflow.processing.units.operations import FilterItemsOp
    from skillflow.processing.units.operations import UpdateFieldsOp
    from skillflow.processing.units.operations import MergeOp, MemberOp, BranchOp, AppendOp
    if isinstance(operation, MergeOp):
        return [ValueUse(item.value) for item in operation.incoming]
    if isinstance(operation, BranchOp):
        return [ValueUse(operation.input, role="control")]
    if isinstance(operation, MemberOp):
        return [ValueUse(operation.input)]
    if isinstance(operation, AppendOp):
        return [ValueUse(operation.input), ValueUse(operation.value)]
    if isinstance(operation, BuildOp):
        uses = []
        for index, member in enumerate(operation.parts):
            if member.when is not None:
                uses.append(ValueUse(member.when, role="control", member_index=index))
            uses.append(ValueUse(member.value, when=member.when, member_index=index))
        return uses
    if isinstance(operation, (ReceiveOp, DeliverOp, RawDeliverOp, ComputeOp, PlaceholderOp)):
        guard = getattr(operation, "when", None)
        uses = [ValueUse(ref, when=guard) for ref in operation.inputs]
        if guard is not None:
            uses.append(ValueUse(guard, role="control"))
        return uses
    if isinstance(operation, WriteOp):
        uses = [] if operation.input is None else [ValueUse(operation.input)]
        uses.extend(ValueUse(ref, role="control") for ref in operation.controls)
        return uses
    if isinstance(operation, (SelectPartOp, ExcludePartsOp, FilterItemsOp)):
        return [ValueUse(operation.input)]
    if isinstance(operation, UpdateFieldsOp):
        return [ValueUse(operation.input), *(ValueUse(item.value) for item in operation.updates)]
    return []


def iter_value_uses(operation):
    """All dependencies, including the object used to execute a delivery."""
    yield from value_uses(operation)
    receiver = getattr(operation, "receiver", None)
    if receiver is not None:
        yield ValueUse(receiver, when=getattr(operation, "when", None), role="receiver")


def static_condition(ref, instruction=None):
    """Only explicit Boolean literals determine a static truth value."""
    from skillflow.processing.units.values import LiteralRef
    from skillflow.processing.units.values import InputRef
    from skillflow.processing.units.values import AlternativesRef
    if isinstance(ref, LiteralRef):
        if type(ref.value) is not bool:
            raise structural_error("static_condition", "", "condition must be Boolean, not Python truthiness")
        return ref.value
    if isinstance(ref, InputRef) and instruction is not None:
        operand = instruction.get("inputs", [])[ref.index]
        if operand["type"] == "literal":
            value = operand.get("literal_value")
            if type(value) is not bool:
                raise structural_error("static_condition", "", "condition input must be Boolean")
            return value
    if isinstance(ref, AlternativesRef):
        values = [static_condition(child, instruction) for child in ref.items]
        if values and all(value is True for value in values):
            return True
        if values and all(value is False for value in values):
            return False
    return None


def active_value_uses(operation, instruction=None):
    """A definitely false member has no value use; its control use remains."""
    return [use for use in iter_value_uses(operation)
            if use.role == "control" or use.when is None
            or static_condition(use.when, instruction) is not False]


def _identity(operation):
    target = getattr(operation, "target", getattr(operation, "location", None))
    return target, canonical_sha256([ref.model_dump(mode="json") for ref in operation.inputs])


def request_pairs(spec) -> dict[tuple[int, int | None, int], tuple[int, int | None, int]]:
    """Associate each declared response with one request in the same scope.

    Fixed serial calls consume requests once. Partial orders must determine a
    unique association; no FIFO/nearest-call inference or implicit call ID.
    Empty-input acquisitions need not have a request at all.
    """
    from skillflow.processing.compiler.order import operation_items
    from skillflow.processing.compiler.order import structural_precedence
    from skillflow.processing.compiler.order import operation_key
    operations = operation_items(spec)
    # A flat call is expanded by the program into one explicitly identified
    # request/response pair. Repeated identical arguments are still distinct.
    explicit = {}
    for key, operation in operations.items():
        identity = getattr(operation, "request_id", None)
        if identity is not None:
            scope = None if key[1] is None else key[0]
            explicit.setdefault((scope, identity), []).append((key, operation))
    result, paired = {}, set()
    for entries in explicit.values():
        requests = [(key, op) for key, op in entries if op.op == "deliver"]
        responses = [(key, op) for key, op in entries if op.op == "receive"]
        if len(requests) != 1 or len(responses) != 1 or _identity(requests[0][1]) != _identity(responses[0][1]):
            raise structural_error("request_pairs", "", "explicit call requires exactly one matching request and response")
        request, response = requests[0][0], responses[0][0]
        if spec.order == "fixed" and tuple(-1 if value is None else value for value in request) >= tuple(-1 if value is None else value for value in response):
            raise structural_error("request_pairs", "", "explicit call response precedes its request")
        result[response] = request
        paired.update((request, response))
    scopes = {}
    for key, operation in operations.items():
        if key in paired:
            continue
        if operation.op not in {"deliver", "receive"} or getattr(operation, "when", None) is not None:
            continue
        scope = None if key[1] is None else key[0]
        scopes.setdefault(scope, []).append((key, operation))
    if spec.order == "fixed":
        for entries in scopes.values():
            available = []
            declared_targets = {op.target for _, op in entries if op.op == "deliver"}
            for key, operation in entries:
                if operation.op == "deliver":
                    available.append((key, operation))
                    continue
                candidates = [(prior, request) for prior, request in available if _identity(request) == _identity(operation)]
                if len(candidates) > 1:
                    raise structural_error("request_pairs", "", "ambiguous request/receive association")
                if candidates:
                    prior, _ = candidates[0]
                    result[key] = prior
                    available = [(p, request) for p, request in available if p != prior]
                elif operation.location in declared_targets:
                    raise structural_error("request_pairs", "", "receive request inputs do not match an unconsumed delivery")
        return result
    edges = structural_precedence(spec) | {
        (operation_key(item.before), operation_key(item.after)) for item in spec.precedence}
    following = {key: set() for key in operations}
    for before, after in edges:
        following[before].add(after)
    changed = True
    while changed:
        changed = False
        for key in following:
            expanded = following[key] | set().union(*(following[child] for child in following[key]))
            if expanded != following[key]:
                following[key] = expanded
                changed = True
    for entries in scopes.values():
        requests = {key: op for key, op in entries if op.op == "deliver"}
        pending = {key: op for key, op in entries if op.op == "receive"}
        consumed = set()
        while pending:
            progressed = False
            for key, operation in list(pending.items()):
                if not any(request.target == operation.location for request in requests.values()):
                    del pending[key]
                    progressed = True
                    continue
                # A later mandatory response cannot consume a request before
                # an earlier unresolved response has established its pairing.
                if any(key in following[other] for other in pending if other != key):
                    continue
                matches = [prior for prior, request in requests.items()
                           if prior not in consumed and prior not in following[key]
                           and _identity(request) == _identity(operation)]
                if len(matches) != 1:
                    continue
                prior = matches[0]
                rivals = [other for other, candidate in pending.items() if other != key
                          and other not in following[key] and key not in following[other]
                          and _identity(candidate) == _identity(operation) and prior not in following[other]]
                if rivals:
                    continue
                result[key] = prior
                consumed.add(prior)
                del pending[key]
                progressed = True
            if not progressed:
                raise structural_error("request_pairs", "", "ambiguous or missing request/receive association in partial order")
    return result


def request_precedence(spec):
    return {(request, response) for response, request in request_pairs(spec).items()}

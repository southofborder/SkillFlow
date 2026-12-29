"""Typed operations, effects and result bindings for a single source computation."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, StrictStr, field_validator, model_serializer, model_validator

from skillflow.cfg.ir.references import OperandRef
from skillflow.common.json_values import _require_list
from skillflow.common.source.evidence import json_pointer
from skillflow.common.types import Index, StrictSpec, Text
from skillflow.processing.contracts.inputs import DemandTransfer, ToolInputContract, check_input_coverage
from skillflow.processing.sensitivity.annotations import SensitivityDeclaration
from skillflow.processing.units.evidence import (
    Effect, Evidences, Operator, OperatorEvidence, RawEffect, SourceEvidence, SpecEvidence,
)
from skillflow.processing.units.locations import AddressPolicy
from skillflow.processing.units.selectors import CaseGuard, Selector
from skillflow.processing.units.values import LiteralRef, LocalRef, ValueRef
from skillflow.task.targets import OperationExpression, OperationTaskGoal


# Source selectors are field/index paths. Element scopes remain program-owned.
SpecPath = Annotated[list[StrictStr | Index], BeforeValidator(_require_list), Field(min_length=1)]
LocationKind = Literal["runtime_context", "storage", "model_context", "remote", "tool", "user"]


class LocationSpec(AddressPolicy):
    kind: LocationKind
    name: Text
    operand_refs: list[OperandRef]
    access_scope: Literal["task", "recipient", "shared", "public"]
    retention: Literal["task", "persistent"] | None

    @model_validator(mode="after")
    def boundary_attributes(self) -> "LocationSpec":
        if self.kind in {"storage", "runtime_context"} and self.retention is None:
            raise ValueError("storage and runtime context require an explicit retention")
        if self.kind in {"model_context", "remote", "user"} and self.access_scope == "task":
            raise ValueError("model, remote and user boundaries cannot be task-internal")
        return self

    @field_validator("operand_refs")
    @classmethod
    def unique_operand_refs(cls, value: list[OperandRef]) -> list[OperandRef]:
        identities = [(ref.instruction_id, ref.side, ref.index) for ref in value]
        if len(set(identities)) != len(identities):
            raise ValueError("duplicate location operand reference")
        return value


class AtomicSpec(StrictSpec):
    evidences: Evidences

    @model_serializer(mode="wrap")
    def omit_empty_task_attachments(self, handler):
        result = handler(self)
        if not result.get("demands"):
            result.pop("demands", None)
        if result.get("expression") is None:
            result.pop("expression", None)
        for field in ("demand_transfer", "input_contract"):
            if result.get(field) is None:
                result.pop(field, None)
        return result


class ReadOp(AtomicSpec):
    op: Literal["read"]
    location: Text
    output: Text


class ReceiveOp(AtomicSpec):
    op: Literal["receive"]
    location: Text
    inputs: list[ValueRef]
    output: Text
    request_id: Text | None = None

    @model_serializer(mode="wrap")
    def omit_absent_request_id(self, handler):
        result = handler(self)
        if self.request_id is None:
            result.pop("request_id", None)
        return result


class DeliverOp(AtomicSpec):
    op: Literal["deliver"]
    inputs: list[ValueRef]
    target: Text
    receiver: ValueRef | None = Field(default=None, exclude_if=lambda ref: ref is None)
    when: ValueRef | None = None
    request_id: Text | None = None

    @model_serializer(mode="wrap")
    def omit_absent_condition(self, handler):
        result = handler(self)
        if self.when is None:
            result.pop("when", None)
        if self.request_id is None:
            result.pop("request_id", None)
        return result


class RawDeliverOp(AtomicSpec):
    """Conditional observations belong to the compiler, not the model."""
    op: Literal["deliver"]
    inputs: list[ValueRef]
    target: Text
    receiver: ValueRef | None = Field(default=None, exclude_if=lambda ref: ref is None)
    demands: list[OperationTaskGoal] = Field(default_factory=list)
    request_id: Text | None = None
    input_contract: ToolInputContract | None = None

    @model_validator(mode="after")
    def contract_input_coverage(self):
        if self.input_contract is not None:
            check_input_coverage(self.input_contract.inputs, len(self.inputs))
        return self

    @model_serializer(mode="wrap")
    def omit_absent_request_id(self, handler):
        result = handler(self)
        if self.request_id is None:
            result.pop("request_id", None)
        if not result.get("demands"):
            result.pop("demands", None)
        if self.input_contract is None:
            result.pop("input_contract", None)
        return result


class WriteOp(AtomicSpec):
    op: Literal["write"]
    target: Text
    mode: Literal["replace", "append", "delete"]
    input: ValueRef | None = None
    controls: list[ValueRef] = Field(default_factory=list, exclude_if=lambda refs: not refs)
    may: bool = False

    @model_serializer(mode="wrap")
    def optional_summary(self, handler):
        value = handler(self)
        if not self.may:
            value.pop("may", None)
        return value

    @model_validator(mode="after")
    def write_operand(self) -> "WriteOp":
        if self.mode == "delete" and self.input is not None:
            raise ValueError("delete write must not read a value")
        if self.mode != "delete" and self.input is None:
            raise ValueError("replace/append write requires input")
        return self


class SelectPartOp(AtomicSpec):
    op: Literal["select_part"]
    input: ValueRef
    path: SpecPath
    output: Text
    scalar: Literal[True] | None = Field(default=None, exclude_if=lambda v: v is None)
    on_missing: Literal["absent"] | LiteralRef | None = Field(default=None, exclude_if=lambda v: v is None)


class ExcludePartsOp(AtomicSpec):
    op: Literal["exclude_parts"]
    input: ValueRef
    paths: Annotated[list[SpecPath], Field(min_length=1)]
    output: Text

    @field_validator("paths")
    @classmethod
    def unique_paths(cls, value: list[SpecPath]) -> list[SpecPath]:
        if len({tuple(path) for path in value}) != len(value):
            raise ValueError("duplicate excluded path")
        return value


class FieldValue(StrictSpec):
    path: SpecPath
    value: ValueRef


class BuildMember(StrictSpec):
    path: SpecPath
    value: ValueRef
    when: ValueRef | None = None

    @model_validator(mode="after")
    def literal_condition(self):
        if isinstance(self.when, LiteralRef) and type(self.when.value) is not bool:
            raise ValueError("build member condition must be Boolean")
        return self


class UpdateFieldsOp(AtomicSpec):
    op: Literal["update_fields"]
    input: ValueRef
    updates: Annotated[list[FieldValue], Field(min_length=1)]
    output: Text


class BuildOp(AtomicSpec):
    op: Literal["build"]
    parts: list[BuildMember]
    output: Text
    container: Literal["object", "list"]

    @model_validator(mode="after")
    def conditional_members(self):
        if self.container == "list" and any(item.when is not None for item in self.parts):
            raise ValueError("conditional build members require an object container")
        return self


class ComputeOp(AtomicSpec):
    op: Literal["compute"]
    inputs: list[ValueRef]
    dependencies: list[Literal["derived", "possible"]]
    output: Text

    @model_validator(mode="after")
    def dependency_arity(self) -> "ComputeOp":
        if len(self.inputs) != len(self.dependencies):
            raise ValueError("compute dependencies must match inputs one-to-one")
        return self


class PlaceholderOp(AtomicSpec):
    """A source-located unknown relationship at a real operation position."""
    op: Literal["placeholder"]
    kind: Literal["value", "effect"]
    inputs: list[ValueRef]
    reason: Text
    output: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    location: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    may_write: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def declared_scope(self):
        if not any(isinstance(ref, SourceEvidence) for ref in self.evidences):
            raise ValueError("a placeholder requires evidence from the source")
        if self.kind == "value":
            if self.output is None or self.location is not None or self.may_write:
                raise ValueError("a value placeholder requires a local output and no state footprint")
        elif self.output is not None or (self.may_write and self.location is None):
            raise ValueError("an effect placeholder has no value output and a possible write needs a location")
        return self


def state_write_target(op):
    """Declared target for both a definite write and a scoped possible write."""
    if isinstance(op, WriteOp):
        return op.target
    if isinstance(op, PlaceholderOp) and op.may_write:
        return op.location
    return None


class FilterItemsOp(AtomicSpec):
    op: Literal["filter_items"]
    input: ValueRef
    predicate: Text
    output: Text


class MergeIncoming(StrictSpec):
    predecessor: Text
    value: ValueRef


class MergeOp(AtomicSpec):
    """An incoming-edge selection, never a simultaneous computation."""
    op: Literal["merge"]
    incoming: Annotated[list[MergeIncoming], Field(min_length=1)]
    output: Text

    @model_validator(mode="after")
    def unique_predecessors(self):
        if len({item.predecessor for item in self.incoming}) != len(self.incoming):
            raise ValueError("merge repeats an incoming predecessor")
        return self


class MemberOp(AtomicSpec):
    op: Literal["member"]
    input: ValueRef
    output: Text


class BranchOp(AtomicSpec):
    op: Literal["branch"]
    input: ValueRef
    predicate: Literal["truthy", "nonempty", "empty", "has_member", "selector"]
    selector: Selector | None = Field(default=None, exclude_if=lambda value: value is None)
    true_target: Text
    false_target: Text

    @model_validator(mode="after")
    def selector_matches_predicate(self):
        if (self.predicate == "selector") != (self.selector is not None):
            raise ValueError("only predicate=selector requires a typed selector")
        return self


class AppendOp(AtomicSpec):
    op: Literal["append"]
    input: ValueRef
    value: ValueRef
    mode: Literal["item", "items"]
    output: Text


AtomicOp = Annotated[
    ReadOp | ReceiveOp | DeliverOp | WriteOp | SelectPartOp | ExcludePartsOp
    | UpdateFieldsOp | BuildOp | ComputeOp | PlaceholderOp | FilterItemsOp | MergeOp | MemberOp | BranchOp | AppendOp,
    Field(discriminator="op"),
]


class RawReadOp(ReadOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawReceiveOp(ReceiveOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)
    input_contract: ToolInputContract | None = None

    @model_validator(mode="after")
    def contract_input_coverage(self):
        if self.input_contract is not None:
            check_input_coverage(self.input_contract.inputs, len(self.inputs))
        return self

    @model_serializer(mode="wrap")
    def optional_contract(self, handler):
        result = handler(self)
        if self.request_id is None:
            result.pop("request_id", None)
        if self.input_contract is None:
            result.pop("input_contract", None)
        return result


class RawWriteOp(WriteOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawSelectPartOp(SelectPartOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawExcludePartsOp(ExcludePartsOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawUpdateFieldsOp(UpdateFieldsOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawBuildOp(BuildOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawComputeOp(ComputeOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)
    expression: OperationExpression | None = None
    demand_transfer: DemandTransfer | None = None

    @model_validator(mode="after")
    def contract_input_coverage(self):
        if self.demand_transfer is not None:
            if self.expression is not None:
                raise ValueError("A compute must not supply both expression and demand_transfer")
            for rule in (*self.demand_transfer.rules, *self.demand_transfer.needs):
                check_input_coverage(rule.inputs, len(self.inputs))
        return self


class RawPlaceholderOp(PlaceholderOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawFilterItemsOp(FilterItemsOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)
    expression: OperationExpression | None = None


class RawMergeOp(MergeOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawMemberOp(MemberOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawBranchOp(BranchOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


class RawAppendOp(AppendOp):
    demands: list[OperationTaskGoal] = Field(default_factory=list)


RawAtomicOp = Annotated[
    RawReadOp | RawReceiveOp | RawDeliverOp | RawWriteOp | RawSelectPartOp | RawExcludePartsOp
    | RawUpdateFieldsOp | RawBuildOp | RawComputeOp | RawPlaceholderOp | RawFilterItemsOp
    | RawMergeOp | RawMemberOp | RawBranchOp | RawAppendOp,
    Field(discriminator="op"),
]


def compiled_operation(operation):
    """Task attachments are normalized once, not duplicated in compiled ops."""
    value = operation.model_dump(mode="json") if hasattr(operation, "model_dump") else dict(operation)
    return {key: item for key, item in value.items() if key not in {"demands", "expression", "demand_transfer", "input_contract"}}


class CaseLabel(StrictSpec):
    """A source-supported call outcome, not a measured execution trace."""
    group: Text
    id: Text
    name: Text
    phase: Literal["normal", "pre_request_error", "post_request_error", "local_error"]
    disposition: Literal["return", "throw"]
    condition: Text
    guard: CaseGuard | None = Field(default=None, exclude_if=lambda value: value is None)
    guard_evidences: list[SourceEvidence] = Field(default_factory=list, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def grounded_selector(self):
        if (self.guard is not None) != bool(self.guard_evidences):
            raise ValueError("a typed case guard requires frozen source evidence")
        return self


class EffectSpec(StrictSpec):
    effect: Effect | None
    case: CaseLabel | None = None
    requires_completion: list[Text] = Field(default_factory=list)
    evidences: list[SpecEvidence] = Field(default_factory=list)
    atomic_ops: list[AtomicOp]

    @model_validator(mode="after")
    def occurrence_evidence(self):
        if not self.atomic_ops and (self.effect is not None or self.case is None):
            raise ValueError("empty event requires an explicit null-effect case carrier")
        if self.effect is not None and not self.evidences:
            raise ValueError("each nonempty effect occurrence requires its own evidence")
        if self.effect is None and self.evidences:
            raise ValueError("null-effect events use operation evidence, not effect evidence")
        return self

    @model_serializer(mode="wrap")
    def omit_null_effect_evidence(self, handler):
        result = handler(self)
        if self.case is None:
            result.pop("case", None)
        if not self.requires_completion:
            result.pop("requires_completion", None)
        if self.effect is None:
            result.pop("evidences", None)
        return result


class RawEffectSpec(EffectSpec):
    effect: RawEffect | None
    atomic_ops: list[RawAtomicOp]


class ProcessingSpec(StrictSpec):
    kind: Literal["processing"]
    mode: Literal["model", "local", "default"]
    model_inputs: list[ValueRef] = Field(default_factory=list, exclude_if=lambda values: not values)
    events: list[RawEffectSpec]
    returns: list[ValueRef] = Field(default_factory=list)
    evidences: Evidences
    case: CaseLabel | None = None
    requires_completion: list[Text] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def optional_case(self, handler):
        result = handler(self)
        if self.case is None:
            result.pop("case", None)
        if not self.requires_completion:
            result.pop("requires_completion", None)
        return result

    @model_validator(mode="after")
    def explicit_local_boundary(self):
        if self.mode != "local" and self.returns:
            raise ValueError("returns belongs only to an explicit local processing boundary")
        if self.mode == "local":
            if "returns" not in self.model_fields_set:
                raise ValueError("local processing requires explicit returns, possibly empty")
            # Source/CFG mechanism categories are checked against the frozen
            # typed registry by the annotation service, never by ID spelling.
        if self.model_inputs and self.mode != "model":
            raise ValueError("Only model processing has explicit model inputs")
        if not self.events and not self.returns and not self.model_inputs:
            raise ValueError("processing requires operations or explicit returned content")
        return self


class RawForEachSpec(StrictSpec):
    sensitivity: list[SensitivityDeclaration] = Field(default_factory=list)
    kind: Literal["for_each"]
    collection: ValueRef
    item: Text
    body: Annotated[list[ProcessingSpec], Field(min_length=1)]
    evidences: Evidences
    yield_value: ValueRef | None = Field(default=None, alias="yield")
    output: Text | None = None
    completion_groups: list[Text] = Field(default_factory=list)
    requires_completion: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def collection_output(self):
        if (self.yield_value is None) != (self.output is None):
            raise ValueError("for_each yield and output must be supplied together")
        return self

    @model_serializer(mode="wrap")
    def collection_fields(self, handler):
        result = handler(self)
        for key in ("completion_groups", "requires_completion"):
            if not getattr(self, key):
                result.pop(key, None)
        result.pop("yield_value", None)
        if self.yield_value is not None:
            result["yield"] = self.yield_value.model_dump(mode="json")
        else:
            result.pop("yield", None)
            result.pop("output", None)
        return result


class ForEachSpec(StrictSpec):
    sensitivity: list[SensitivityDeclaration] = Field(default_factory=list)
    kind: Literal["for_each"]
    collection: ValueRef
    item: Text
    body: Annotated[list[EffectSpec], Field(min_length=1)]
    evidences: Evidences
    yield_value: ValueRef | None = Field(default=None, alias="yield")
    output: Text | None = None
    completion_groups: list[Text] = Field(default_factory=list)
    requires_completion: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def collection_output(self):
        if (self.yield_value is None) != (self.output is None):
            raise ValueError("for_each yield and output must be supplied together")
        return self

    @model_serializer(mode="wrap")
    def collection_fields(self, handler):
        result = handler(self)
        for key in ("completion_groups", "requires_completion"):
            if not getattr(self, key):
                result.pop(key, None)
        result.pop("yield_value", None)
        if self.yield_value is not None:
            result["yield"] = self.yield_value.model_dump(mode="json")
        else:
            result.pop("yield", None)
            result.pop("output", None)
        return result


class OutputBinding(StrictSpec):
    output_index: Index
    value: ValueRef
    evidences: Evidences


class OutcomeCase(StrictSpec):
    """One case's public value; __raised__ is reserved to a throwing case."""
    case_id: Text
    disposition: Literal["return", "throw"]
    value: ValueRef | None = None
    evidences: Evidences

    @model_serializer(mode="wrap")
    def omit_absent_value(self, handler):
        result = handler(self)
        if self.value is None:
            result.pop("value", None)
        return result


class OutcomeBinding(StrictSpec):
    """Conditional CFG output ports owned by one final protected case group."""
    group: Text
    completion_index: Index | None = None
    return_index: Index | None = None
    exception_index: Index | None = None
    cases: list[OutcomeCase] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_ports_and_cases(self):
        ports = [slot for slot in (self.completion_index, self.return_index, self.exception_index) if slot is not None]
        if len(ports) != len(set(ports)):
            raise ValueError("outcome output indexes must be distinct")
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("outcome case IDs must be unique")
        if self.return_index is not None and not any(c.disposition == "return" for c in self.cases):
            raise ValueError("return_index cannot invent a return outcome")
        if self.exception_index is not None and not any(c.disposition == "throw" for c in self.cases):
            raise ValueError("exception_index cannot invent an exception outcome")
        for case in self.cases:
            port = self.return_index if case.disposition == "return" else self.exception_index
            if (case.value is not None) != (port is not None):
                raise ValueError("each outcome case must provide exactly the value required by its output port")
            if (isinstance(case.value, LocalRef) and case.value.name == "__raised__"
                    and case.disposition != "throw"):
                raise ValueError("__raised__ belongs only to an outcome raise")
        return self

    @model_serializer(mode="wrap")
    def omit_absent_ports(self, handler):
        result = handler(self)
        for key in ("completion_index", "return_index", "exception_index"):
            if getattr(self, key) is None:
                result.pop(key, None)
        return result


class OutcomeBindings(StrictSpec):
    outcome_bindings: list[OutcomeBinding] = Field(default_factory=list, exclude_if=lambda value: not value)


class OperationPosition(StrictSpec):
    event_index: Index
    op_index: Index
    body_event_index: Index | None = None


class Precedence(StrictSpec):
    before: OperationPosition
    after: OperationPosition


class IRTransferSpec(OutcomeBindings):
    sensitivity: list[SensitivityDeclaration] = Field(default_factory=list)
    order: Literal["fixed", "partial"]
    precedence: list[Precedence]
    events: list[EffectSpec | ForEachSpec]
    output_bindings: list[OutputBinding]


class RawIRTransferSpec(OutcomeBindings):
    sensitivity: list[SensitivityDeclaration] = Field(default_factory=list)
    order: Literal["fixed", "partial"]
    events: list[Annotated[ProcessingSpec | RawForEachSpec, Field(discriminator="kind")]]
    output_bindings: list[OutputBinding]


def _has_effect(events):
    for event in events:
        if isinstance(event, (ForEachSpec, RawForEachSpec)):
            if _has_effect(event.body):
                return True
        elif isinstance(event, ProcessingSpec):
            if _has_effect(event.events):
                return True
        elif event.effect is not None:
            return True
    return False


class ActionSemantics(StrictSpec):
    operator: list[Operator] | None = None
    operator_evidences: list[OperatorEvidence] = Field(default_factory=list)
    empty_effect_evidences: Evidences | None = None

    @model_validator(mode="after")
    def supported_action_labels(self):
        if self.operator is not None and len(self.operator) != len(set(self.operator)):
            raise ValueError("operator: duplicate labels")
        expected = set(self.operator) if self.operator else ({None} if self.operator == [] else set())
        supplied = {item.value for item in self.operator_evidences}
        if supplied != expected:
            raise ValueError("operator evidence must cover exactly the actual labels or confirmed empty list")
        return self

    @model_serializer(mode="wrap")
    def omit_inapplicable_empty_evidence(self, handler):
        result = handler(self)
        if self.empty_effect_evidences is None:
            result.pop("empty_effect_evidences", None)
        return result


class IRSemantics(IRTransferSpec, ActionSemantics):
    """One compiled IR record, including action labels and its only timeline."""


class RawIRSemantics(RawIRTransferSpec, ActionSemantics):
    """One model-declared IR record before observation compilation."""


def iter_scoped_events(spec: IRTransferSpec):
    """Yield (outer event index, body index or None, effect) in semantic order."""
    for index, event in enumerate(spec.events):
        if isinstance(event, ForEachSpec):
            for body_index, child in enumerate(event.body):
                yield index, body_index, child
        else:
            yield index, None, event


def iter_effect_events(spec: IRTransferSpec):
    for _, _, event in iter_scoped_events(spec):
        yield event


def flatten_raw_spec(spec: RawIRTransferSpec) -> IRTransferSpec:
    """Remove processing boundaries solely for shared reference validation."""
    events = []
    edges = set()
    def extend_segment(segment, target, outer=None):
        start = len(target)
        target.extend(EffectSpec(effect=child.effect, evidences=child.evidences,
                                case=segment.case, requires_completion=segment.requires_completion,
                                atomic_ops=[compiled_operation(op) for op in child.atomic_ops]) for child in segment.events)
        positions = [(e if outer is None else outer, None if outer is None else e, o)
                     for e in range(start, len(target)) for o in range(len(target[e].atomic_ops))]
        edges.update(zip(positions, positions[1:]))
    for event in spec.events:
        if isinstance(event, ProcessingSpec):
            extend_segment(event, events)
        else:
            body = []
            for processing in event.body:
                extend_segment(processing, body, outer=len(events))
            events.append(ForEachSpec(kind="for_each", collection=event.collection, item=event.item,
                                     completion_groups=event.completion_groups, requires_completion=event.requires_completion,
                                     body=body, sensitivity=event.sensitivity,
                                      evidences=event.evidences, **({"yield": event.yield_value,
                                      "output": event.output} if event.output is not None else {})))
    def coordinate(key):
        return (key[0], -1 if key[1] is None else key[1], key[2])
    precedence = [Precedence(before=position_value(before), after=position_value(after))
                  for before, after in sorted(edges, key=lambda pair: (coordinate(pair[0]), coordinate(pair[1])))]
    return IRTransferSpec(order=spec.order, precedence=precedence, events=events, output_bindings=spec.output_bindings,
                          outcome_bindings=spec.outcome_bindings, sensitivity=spec.sensitivity)


def iter_located_spec_evidence(annotation: Any):
    """Yield each actual source/CFG/rule evidence with its candidate path."""
    def listed(items, path):
        for index, evidence in enumerate(items):
            yield path + f"/{index}", evidence
    def effects(events, path):
        for index, event in enumerate(events):
            position = path + f"/{index}"
            yield from listed(event.evidences, position + "/evidences")
            case = getattr(event, "case", None)
            if case and case.guard:
                yield from listed(case.guard_evidences, position + "/case/guard_evidences")
            if isinstance(event, (RawForEachSpec, ForEachSpec)):
                yield from effects(event.body, position + "/body")
            elif isinstance(event, ProcessingSpec):
                yield from effects(event.events, position + "/events")
            else:
                for op_index, operation in enumerate(event.atomic_ops):
                    yield from listed(operation.evidences, position + f"/atomic_ops/{op_index}/evidences")
    for ir_id, spec in annotation.ir_semantics.items():
        prefix = json_pointer("ir_semantics", ir_id)
        yield from listed(spec.operator_evidences, prefix + "/operator_evidences")
        yield from listed(spec.empty_effect_evidences or [], prefix + "/empty_effect_evidences")
        yield from effects(spec.events, prefix + "/events")
        for index, binding in enumerate(spec.output_bindings):
            yield from listed(binding.evidences, prefix + f"/output_bindings/{index}/evidences")
        for index, binding in enumerate(spec.outcome_bindings):
            for ci, case in enumerate(binding.cases):
                yield from listed(case.evidences, prefix + f"/outcome_bindings/{index}/cases/{ci}/evidences")


def iter_spec_evidence(annotation: Any):
    """Yield evidence values, retaining the existing enumeration order."""
    for _, evidence in iter_located_spec_evidence(annotation):
        yield evidence


def position_value(key):
    event, body, op = key
    return {"event_index": event, "body_event_index": body, "op_index": op}

"""Strict propagation records, without transfer rules or execution semantics.

States contain may-bindings to Data identities.  Event order is the order of
Security Profile occurrences, not a claim that partial-order stages execute in
that order.  Cross-record references are checked by the record container.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Literal, TypeVar

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    StringConstraints,
    field_serializer,
    model_serializer,
    model_validator,
)

from skillflow.processing.contracts.profiles import Effect
from skillflow.processing.units.operations import Precedence
from skillflow.processing.units.operations import SpecPath
from skillflow.processing.units.operations import CaseLabel
from skillflow.propagation.data.models import ElementStep


Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
LocationKind = Literal[
    "result", "runtime_context", "storage", "model_context", "remote", "tool", "user",
    "intermediate",
]


def _require_list(value: object) -> object:
    if type(value) is not list:
        raise ValueError("expected a list")
    return value


def _data_ids(value: object) -> frozenset[str]:
    """Accept the native set or its explicit JSON-array representation.

    A repeated ID in the wire array is rejected rather than silently erased.
    Strings, mutable sets and arbitrary iterables are not collection inputs.
    """
    if type(value) not in (frozenset, list):
        raise ValueError("data_ids must be a frozenset or a JSON list")
    if not value:
        raise ValueError("data_ids must not be empty")
    if any(type(item) is not str for item in value):
        raise ValueError("data_ids must contain only strings")
    if type(value) is list and len(value) != len(set(value)):
        raise ValueError("data_ids contains duplicate identities")
    return frozenset(value)


def _state_bindings(value: object) -> tuple:
    # Tuples are the internal representation.  Lists are the JSON and friendly
    # constructor representation; both are copied into the immutable sequence.
    if type(value) not in (list, tuple):
        raise ValueError("bindings must be a list or tuple")
    return tuple(value)


_Item = TypeVar("_Item")
StrictList = Annotated[list[_Item], BeforeValidator(_require_list)]
DataIDs = Annotated[frozenset[Text], BeforeValidator(_data_ids)]


class StrictRecord(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )


class FlowLocation(StrictRecord):
    """A hashable location whose category is part of its identity."""

    kind: LocationKind
    name: Text


class StateBinding(StrictRecord):
    location: FlowLocation
    data_ids: DataIDs

    @field_serializer("data_ids", when_used="json")
    def serialize_data_ids(self, values: frozenset[str]) -> list[str]:
        return sorted(values)


class FlowState(StrictRecord):
    """An indexed may-state; empty bindings do not mean unreachable.

    The binding tuple, locations and ID sets are immutable, so the private
    index cannot become stale through a mutable public binding list.
    """

    bindings: Annotated[
        tuple[StateBinding, ...], BeforeValidator(_state_bindings)
    ] = ()
    _location_index: dict[FlowLocation, frozenset[str]] = PrivateAttr(
        default_factory=dict
    )

    @model_validator(mode="after")
    def index_bindings(self) -> "FlowState":
        index: dict[FlowLocation, frozenset[str]] = {}
        for binding in self.bindings:
            if binding.location in index:
                raise ValueError("duplicate state location")
            index[binding.location] = binding.data_ids
        ordered = tuple(sorted(
            self.bindings, key=lambda item: (item.location.kind, item.location.name)
        ))
        object.__setattr__(self, "bindings", ordered)
        self._location_index = index
        return self

    @field_serializer("bindings", when_used="json")
    def serialize_bindings(self, values: tuple[StateBinding, ...]) -> list[dict]:
        return [binding.model_dump(mode="json") for binding in values]

    def get(self, location: FlowLocation) -> frozenset[str] | None:
        """Return the candidate identities, or None for an unrecorded location."""
        checked = FlowLocation.model_validate(location)
        return self._location_index.get(checked)

    @classmethod
    def from_mapping(
        cls, mapping: Mapping[FlowLocation, frozenset[str]]
    ) -> "FlowState":
        if not isinstance(mapping, Mapping):
            raise ValueError("state bindings must be a mapping")
        return cls(bindings=[
            StateBinding(location=location, data_ids=data_ids)
            for location, data_ids in mapping.items()
        ])


def _candidate_ids(value: object) -> frozenset[str]:
    if type(value) not in (frozenset, list):
        raise ValueError("candidate IDs must be a frozenset or a JSON list")
    if not value:
        return frozenset()
    return _data_ids(value)


CandidateIDs = Annotated[frozenset[Text], BeforeValidator(_candidate_ids)]
AtomicOperation = Literal[
    "read", "receive", "deliver", "write", "select_part", "exclude_parts",
    "update_fields", "build", "compute", "placeholder",
    "filter_items",
    "merge", "member", "branch", "append",
]


class StateChange(StrictRecord):
    location: FlowLocation
    before: CandidateIDs
    after: CandidateIDs
    update: Literal["strong", "weak", "delete"]

    @field_serializer("before", "after", when_used="json")
    def serialize_candidates(self, values: frozenset[str]) -> list[str]:
        return sorted(values)


class BuildMemberRecord(StrictRecord):
    """A member's payload/control slots; omitted values have no payload slot."""

    path: SpecPath
    value_input_index: Annotated[int, Field(strict=True, ge=0)] | None
    when_input_index: Annotated[int, Field(strict=True, ge=0)] | None


class OperationAlternative(StrictRecord):
    inputs: StrictList[CandidateIDs]
    receiver: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    outputs: StrictList[CandidateIDs] = Field(default_factory=list)
    bindings: dict[str, str] = Field(default_factory=dict)
    branch_targets: StrictList[Text] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def serialize_route(self, handler):
        value = handler(self)
        if not self.branch_targets:
            value.pop("branch_targets", None)
        return value

    @field_serializer("inputs", "outputs", when_used="json")
    def serialize_slots(self, values):
        return [sorted(ids) for ids in values]


class AtomicOpRecord(StrictRecord):
    op: AtomicOperation
    receiver: CandidateIDs = Field(default=frozenset(), exclude_if=lambda values: not values)
    placeholder_kind: Literal["value", "effect"] | None = Field(default=None, exclude_if=lambda value: value is None)
    possible_writes: CandidateIDs = Field(default=frozenset(), exclude_if=lambda values: not values)
    skipped_case_inputs: list[Text] = Field(default_factory=list, exclude_if=lambda value: not value)
    inputs: StrictList[CandidateIDs] = Field(default_factory=list)
    outputs: StrictList[DataIDs] = Field(default_factory=list)
    endpoints: StrictList[FlowLocation] = Field(default_factory=list)
    changes: StrictList[StateChange] = Field(default_factory=list)
    members: StrictList[BuildMemberRecord] | None = None
    when_input_index: Annotated[int, Field(strict=True, ge=0)] | None = None
    write_control_count: int = Field(default=0, strict=True, ge=0, exclude_if=lambda count: not count)
    may_state: bool = False
    alternatives: StrictList[OperationAlternative] = Field(default_factory=list)
    branch_targets: StrictList[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_consumption(self):
        if self.receiver and (self.op != "deliver" or self.skipped_case_inputs):
            raise ValueError("only an active delivery can use a receiver")
        if self.skipped_case_inputs:
            if (self.inputs or self.outputs or self.endpoints or self.changes or self.alternatives or self.possible_writes
                    or self.members is not None or self.when_input_index is not None or self.branch_targets):
                raise ValueError("an infeasible case operation cannot have effects, inputs, outputs or alternatives")
            return self
        if (self.op == "placeholder") != (self.placeholder_kind is not None):
            raise ValueError("a placeholder record requires its value or effect kind")
        if self.op == "placeholder":
            if (len(self.outputs) != int(self.placeholder_kind == "value")
                    or len(self.endpoints) > int(self.placeholder_kind == "effect")
                    or self.may_state != bool(self.changes)
                    or self.may_state != bool(self.possible_writes)):
                raise ValueError("placeholder record differs from its value or state footprint")
            if self.may_state and (not self.endpoints or self.endpoints[0].kind not in {"runtime_context", "storage"}
                    or any(change.update != "weak" or change.after != change.before | self.possible_writes
                           for change in self.changes)):
                raise ValueError("a possible write must preserve prior candidates and publish its symbolic versions")
        elif self.possible_writes:
            raise ValueError("possible write versions belong only to an effect placeholder")
        from skillflow.propagation.forward.conditions import validate_record_consumption
        validate_record_consumption(self)
        if self.op != "merge" and any(not values for values in self.inputs):
            raise ValueError("only merge may have an unavailable predecessor input slot")
        for alternative in self.alternatives:
            if alternative.receiver is not None and alternative.receiver not in self.receiver:
                raise ValueError("delivery choice refers to an unrelated receiver")
            if len(alternative.inputs) != len(self.inputs) or len(alternative.outputs) != len(self.outputs):
                raise ValueError("operation alternative slot arity must match the recorded operation")
            if self.op != "merge" and any(not values for values in alternative.inputs):
                optional = {member.value_input_index for member in self.members or ()
                            if member.when_input_index is not None}
                if self.when_input_index is not None:
                    optional.update(range(self.when_input_index))
                if any(not ids and i not in optional for i, ids in enumerate(alternative.inputs)):
                    raise ValueError("a required input slot is missing from an operation alternative")
            if any(not values <= allowed for values, allowed in zip(alternative.inputs, self.inputs)):
                raise ValueError("operation alternative input must belong to its recorded input slot")
            if any(not values <= allowed for values, allowed in zip(alternative.outputs, self.outputs)):
                raise ValueError("operation alternative output must belong to its recorded output slot")
            if not set(alternative.branch_targets) <= set(self.branch_targets):
                raise ValueError("operation alternative route must belong to the recorded branch targets")
        if self.alternatives and any(set().union(*(alternative.outputs[index] for alternative in self.alternatives)) != values
                for index, values in enumerate(self.outputs)):
            raise ValueError("operation alternatives must account for every recorded output")
        return self

    @model_serializer(mode="wrap")
    def serialize_consumption(self, handler):
        data = handler(self)
        if self.members is None:
            data.pop("members", None)
        if self.when_input_index is None:
            data.pop("when_input_index", None)
        if not self.may_state:
            data.pop("may_state", None)
        if not self.alternatives:
            data.pop("alternatives", None)
        if not self.branch_targets:
            data.pop("branch_targets", None)
        return data

    @field_serializer("inputs", "outputs", when_used="json")
    def serialize_bindings(self, values: list[frozenset[str]]) -> list[list[str]]:
        # Slot order and repeated parameter uses matter; only each may-set sorts.
        return [sorted(ids) for ids in values]

    @field_serializer("possible_writes", "receiver", when_used="json")
    def serialize_versions(self, values):
        return sorted(values)


def validate_placeholder_record(record, specification, locations, data):
    """Cross-check a scoped placeholder's declared input and address footprint."""
    from skillflow.processing.units.locations import locations_may_alias

    if record.placeholder_kind != specification["kind"] or len(record.inputs) != len(specification["inputs"]):
        raise ValueError("placeholder record differs from its declared kind or inputs")
    location_id = specification.get("location")
    endpoint = locations[location_id] if location_id else None
    actual = [(item.kind, item.name) for item in record.endpoints]
    expected = [(endpoint["kind"], endpoint["name"])] if endpoint else []
    if actual != expected or record.may_state != specification.get("may_write", False):
        raise ValueError("placeholder record differs from its declared endpoint or possible write")
    if record.may_state:
        targets = {(loc["kind"], loc["name"]) for loc in locations.values() if locations_may_alias(endpoint, loc)}
        actual_targets = [(change.location.kind, change.location.name) for change in record.changes]
        if set(actual_targets) != targets or len(actual_targets) != len(targets):
            raise ValueError("possible write must cover precisely its declared alias domain")
    # Case-guarded outputs may wrap a symbolic value in the ordinary selection
    # that carries control provenance. The symbolic value itself never acquires
    # external data or turns a candidate input into a definite dependency.
    pending = set(record.possible_writes).union(*record.outputs)
    visited = set()
    while pending:
        identity = pending.pop()
        if identity in visited:
            continue
        visited.add(identity)
        value = data.get(identity)
        if value is None or value.origin.at is None or value.origin.acquired_from is not None:
            raise ValueError("a placeholder must produce an operation value without an external acquisition")
        variants = value.content.variants if value.content.form == "loop_summary" else [value]
        for variant in variants:
            content = variant.content
            origin = variant if value.content.form == "loop_summary" else value.origin
            if content.form == "selection" and not content.path and content.base in origin.inputs:
                pending.add(content.base)
                continue
            if (content.form not in {"opaque", "known_parts"} or origin.acquired_from is not None
                    or {dep.data for dep in origin.dependencies} != set(origin.inputs)
                    or any(dep.relation != "possible" for dep in origin.dependencies)):
                raise ValueError("placeholder origin must retain possible input influence")


class EffectEvent(StrictRecord):
    effect: Effect | None
    atomic_ops: StrictList[AtomicOpRecord] = Field(default_factory=list)
    case: CaseLabel | None = None
    requires_completion: StrictList[Text] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def optional_case(self, handler):
        value = handler(self)
        if self.case is None:
            value.pop("case", None)
        if not self.requires_completion:
            value.pop("requires_completion", None)
        return value


class ForEachInstance(StrictRecord):
    """One collection candidate and one member, retaining paired body values."""

    collection: Text
    element: Text
    body: StrictList[EffectEvent]
    selector: Annotated[int, Field(strict=True, ge=0)] | ElementStep | None = None
    yielded: CandidateIDs = frozenset()

    @model_serializer(mode="wrap")
    def optional_collection_fields(self, handler):
        result = handler(self)
        if self.selector is None:
            result.pop("selector", None)
        if not self.yielded:
            result.pop("yielded", None)
        return result

    @field_serializer("yielded", when_used="json")
    def serialize_yield(self, values):
        return sorted(values)


class ForEachRecord(StrictRecord):
    """Symbolic member scopes, not runtime loop iterations or parameter unions."""

    kind: Literal["for_each"]
    collections: DataIDs
    instances: StrictList[ForEachInstance]
    outputs: CandidateIDs = frozenset()
    completion_groups: StrictList[Text] = Field(default_factory=list)
    requires_completion: StrictList[Text] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def optional_outputs(self, handler):
        result = handler(self)
        if not self.outputs:
            result.pop("outputs", None)
        for key in ("completion_groups", "requires_completion"):
            if not getattr(self, key):
                result.pop(key, None)
        return result

    @field_serializer("outputs", when_used="json")
    def serialize_outputs(self, values):
        return sorted(values)

    @field_serializer("collections", when_used="json")
    def serialize_collections(self, values: frozenset[str]) -> list[str]:
        return sorted(values)


class CaseOutcomeRecord(StrictRecord):
    """One protected invocation alternative, before joining public IR records."""

    group: Text
    case_id: Text
    completion: CandidateIDs = Field(default=frozenset(), exclude_if=lambda ids: not ids)
    values: CandidateIDs = frozenset()
    selectors: CandidateIDs = frozenset()

    @field_serializer("completion", "values", "selectors", when_used="json")
    def serialize_versions(self, values):
        return sorted(values)


def validate_public_outputs(ir, spec, record, data):
    """An outcome-owned slot exists exactly on the cases that produced it."""
    declared = spec.get("outcome_bindings", [])
    cases = {(group["group"], case["case_id"]): (group, case)
             for group in declared for case in group["cases"]}
    slots = {group[key]: set() for group in declared
             for key in ("completion_index", "return_index", "exception_index") if key in group}
    seen = set()
    for row in record.outcomes:
        pair = (row.group, row.case_id)
        if pair not in cases:
            raise ValueError("outcome record has no matching declared case")
        group, case = cases[pair]
        if bool(row.completion) != ("completion_index" in group):
            raise ValueError("completion evidence disagrees with the declared completion port")
        normal = case["disposition"] == "return"
        index = group.get("return_index" if normal else "exception_index")
        if bool(row.values) != (index is not None):
            raise ValueError("outcome values disagree with the selected case port")
        for identity in row.selectors | row.values | row.completion:
            if data.get(identity) is None:
                raise ValueError("unknown Data in protected outcome")
        for identity in row.completion:
            content = data.get(identity).content
            variants = [v.content for v in content.variants] if content.form == "loop_summary" else [content]
            if not variants or any(v.form != "literal" or v.value is not normal for v in variants):
                raise ValueError("completion Data disagrees with the selected case disposition")
        from skillflow.propagation.facts.outcomes import validate_outcome_evidence
        validate_outcome_evidence(ir, spec, record, data, row, case)
        seen.add(row.group)
        if "completion_index" in group:
            slots[group["completion_index"]].update(row.completion)
        if index is not None:
            slots[index].update(row.values)
    if seen != {group["group"] for group in declared}:
        raise ValueError("evaluated protected group has no feasible outcome record")
    for index, operand in enumerate(ir.get("outputs", [])):
        found = record.exit_state.get(FlowLocation(kind="result", name=operand["identifier"]))
        if index in slots:
            if (found or frozenset()) != slots[index]:
                raise ValueError("public slot disagrees with the recorded outcome values")
        elif found is None:
            raise ValueError("processed IR is missing a public output binding in its exit state")


class OutcomeRouteRecord(StrictRecord):
    group: Text
    case_id: Text
    target: Text


class IRFlowRecord(StrictRecord):
    """Computation/evidence state projections and per-spec events, not iteration logs.

    Null-effect events retain computations or tool acquisition without inventing
    security effects. Empty effects do not imply equal entry and exit states.
    """

    order: Literal["fixed", "partial"]
    precedence: StrictList[Precedence]
    entry_state: FlowState
    exit_state: FlowState
    events: StrictList[EffectEvent | ForEachRecord] = Field(default_factory=list)
    outcomes: StrictList[CaseOutcomeRecord] = Field(default_factory=list, exclude_if=lambda rows: not rows)
    outcome_routes: StrictList[OutcomeRouteRecord] = Field(default_factory=list, exclude_if=lambda rows: not rows)

    def used_placeholder(self) -> bool:
        for event in self.events:
            children = (child for instance in event.instances for child in instance.body) if isinstance(event, ForEachRecord) else (event,)
            if any(op.op == "placeholder" and not op.skipped_case_inputs for child in children for op in child.atomic_ops):
                return True
        return False


    @model_validator(mode="after")
    def validate_order_coordinates(self):
        from skillflow.processing.compiler.order import operation_key
        edges = []
        def check(position):
            if position.event_index >= len(self.events):
                raise ValueError("precedence event position does not exist")
            event = self.events[position.event_index]
            if isinstance(event, ForEachRecord):
                if position.body_event_index is None:
                    raise ValueError("precedence on a member scope requires a body position")
                # An explicitly empty collection has no evaluated body. Its
                # frozen specification is checked by the full-run loader.
                for instance in event.instances:
                    if position.body_event_index >= len(instance.body) or position.op_index >= len(instance.body[position.body_event_index].atomic_ops):
                        raise ValueError("precedence body operation does not exist")
            elif position.body_event_index is not None or position.op_index >= len(event.atomic_ops):
                raise ValueError("precedence operation position does not exist")
        for item in self.precedence:
            check(item.before)
            check(item.after)
            edges.append((operation_key(item.before), operation_key(item.after)))
        if len(edges) != len(set(edges)):
            raise ValueError("duplicate precedence constraint")
        # Atomic list order remains mandatory even when other event order is
        # partial. Include these inherent edges in the standalone DOE check,
        # otherwise an explicit op[1] -> op[0] could bypass cycle rejection.
        inherent = set()
        for e, event in enumerate(self.events):
            children = ((b, child) for instance in event.instances for b, child in enumerate(instance.body)) if isinstance(event, ForEachRecord) else [(None, event)]
            for b, child in children:
                inherent.update(((e, b, o - 1), (e, b, o)) for o in range(1, len(child.atomic_ops)))
        graph = {}
        for before, after in set(edges) | inherent:
            graph.setdefault(before, set()).add(after)
        visiting, visited = set(), set()
        def visit(node):
            if node in visiting:
                raise ValueError("cyclic precedence constraints")
            if node in visited:
                return
            visiting.add(node)
            for child in graph.get(node, ()):
                visit(child)
            visiting.remove(node)
            visited.add(node)
        for node in graph:
            visit(node)
        if self.order == "fixed":
            def ordering(key):
                return (key[0], -1 if key[1] is None else key[1], key[2])
            if any(ordering(before) >= ordering(after) for before, after in edges):
                raise ValueError("precedence contradicts fixed event order")
        return self

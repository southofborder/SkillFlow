"""Inputs, outputs, field relationships and observable effects."""
from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import Field, model_validator

from skillflow.cfg.ir.conditions import Condition
from skillflow.common.types import Index, StrictSpec, Text
from skillflow.processing.compiler.relations import (
    CopySource, Dependency, FieldRule, OutputNeed, UncertainDependency,
)
from skillflow.processing.contracts.inputs import DemandTransferRule, ToolInputContract
from skillflow.processing.generation import response as flat
from skillflow.processing.units.values import ValueRef
from skillflow.task.targets import DemandExpression, GoalPath


class SourceInput(StrictSpec):
    name: Text
    source: Text


class ResponseInput(StrictSpec):
    name: Text
    response: Index


Port = Index | Text | ValueRef
Input = Port | SourceInput | ResponseInput
FieldRef = Port | CopySource


class Relation(StrictSpec):
    output: Text
    path: GoalPath = Field(default_factory=list)
    property: Literal["value", "presence", "truth", "cardinality", "shape"] = "value"
    copy_from: CopySource | None = None
    depends: list[Dependency] = Field(default_factory=list)
    uncertain: list[UncertainDependency] = Field(default_factory=list)
    exact: bool = Field(default=False, exclude_if=lambda v: not v)
    needs: list[OutputNeed] = Field(default_factory=list, exclude_if=lambda rows: not rows)


class Formula(StrictSpec):
    output: Text
    path: GoalPath = Field(default_factory=list)
    expression: DemandExpression


class SpecialResult(StrictSpec):
    kind: Literal["undefined", "omit"]


class Selection(StrictSpec):
    condition: Condition = Field(alias="if")
    then: FieldRef | SpecialResult
    otherwise: FieldRef | SpecialResult | Selection = Field(alias="else")


class Choice(Selection):
    output: Text
    path: GoalPath = Field(default_factory=list)


class Deliver(StrictSpec):
    kind: Literal["deliver"]
    target: Text
    receiver: FieldRef | None = None
    fields: list[FieldRef]
    # Interface obligations are separate from the actual field list.
    required: list[Dependency] | None = None
    declared: list[Dependency] = Field(default_factory=list, exclude_if=lambda rows: not rows)
    relations: list[FieldRule] = Field(default_factory=list, exclude_if=lambda rows: not rows)
    input_contract: ToolInputContract | None = None
    result_needs: list[DemandTransferRule] = Field(default_factory=list, exclude_if=lambda rows: not rows)

    @model_validator(mode="after")
    def single_contract(self):
        if self.required is not None and self.input_contract is not None:
            raise ValueError("Use required or input_contract once per delivery")
        if sum(bool(rows) for rows in (self.relations, self.result_needs, self.input_contract and self.input_contract.result_needs)) > 1:
            raise ValueError("Declare response relations once per delivery")
        return self


class Append(StrictSpec):
    append: FieldRef


class Absent(StrictSpec):
    absent: Literal[True]


class Mutate(StrictSpec):
    kind: Literal["mutate"]
    target: Text
    # State versions are selected by the existing address/CFG solver.
    before: Literal["current", "absent"] = "current"
    after: FieldRef | Append | Absent
    controls: list[FieldRef] = Field(default_factory=list)
    may: bool = False

    @model_validator(mode="after")
    def changed(self):
        if self.before == "absent" and isinstance(self.after, Absent):
            raise ValueError("Removing an absent object does not describe a change")
        return self


Effect = Annotated[Deliver | Mutate, Field(discriminator="kind")]


class Unit(StrictSpec):
    inputs: list[Input] | None = None
    outputs: list[FieldRef] = Field(default_factory=list)
    relations: list[Relation | Choice | Formula] = Field(default_factory=list)
    effects: list[Effect] = Field(default_factory=list)
    reason: Text | None = None
    evidences: list[flat.WireEvidence] = Field(default_factory=list)
    mode: Literal["default", "local", "model"] = "default"
    returns: list[Port] | None = None
    action: Text | None = None


# The public grammar describes calculation units, not the compiler's catalogue
# of algorithms. Retain the exact CFG constructs for branching and iteration.
_CONTROL_OPS = [cls for cls in flat._OPS if cls.model_fields["op"].annotation in
                {Literal["branch"], Literal["merge"], Literal["member"], Literal["append"]}]


class Control(StrictSpec):
    action: Text | None = None
    mode: Literal["default", "local", "model"] = "default"
    ops: list[Annotated[Union[tuple(_CONTROL_OPS)],
                        Field(discriminator="op")]] = Field(min_length=1)
    returns: list[ValueRef] = Field(default_factory=list)
    evidences: list[flat.WireEvidence] = Field(default_factory=list)


class UnitCase(flat.FlatCase):
    segments: list[Unit | Control] = Field(default_factory=list)


class UnitCases(flat.FlatCaseSummary):
    action: Text | None = None
    cases: list[UnitCase] = Field(min_length=1)


class UnitLoop(StrictSpec):
    kind: Literal["for_each"]
    action: Text | None = None
    collection: ValueRef
    item: Text
    body: list[Unit | UnitCases | Control] = Field(min_length=1)
    yield_value: ValueRef | None = Field(default=None, alias="yield")
    output: Text | None = None
    evidences: list[flat.WireEvidence] = Field(default_factory=list)


class UnitSequence(StrictSpec):
    segments: list[Unit | UnitLoop | UnitCases | Control]
    output_bindings: list[flat.FlatBinding] = Field(default_factory=list)
    evidences: list[flat.WireEvidence] = Field(default_factory=list)
    order: Literal["fixed", "partial"] = "fixed"


class PrecisionNote(flat.FlatProcessingGap):
    unmodeled: Literal[False] = False


class UnitFragment(StrictSpec):
    ir_semantics: dict[Text, Unit | UnitSequence]
    locations: dict[Text, flat.FlatLocation] = Field(default_factory=dict)
    expressions: list[flat.FlatSupplement] = Field(default_factory=list)
    processing_gaps: list[PrecisionNote] = Field(default_factory=list)

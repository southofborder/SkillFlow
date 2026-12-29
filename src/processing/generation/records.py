"""Accepted processing records, including loops and mutually exclusive outcomes."""
from copy import deepcopy
from typing import Annotated, Literal, Union

from pydantic import Discriminator, Field, Tag, create_model, model_validator

from skillflow.common.types import StrictSpec, Text
from skillflow.processing.compiler.actions import ActionBindings, SourceAction
from skillflow.processing.generation import response as flat
from skillflow.processing.units.values import ValueRef


def _without_demands(base):
    return create_model("Processing" + base.__name__, __base__=StrictSpec,
        **{key: (item.annotation, deepcopy(item)) for key, item in base.model_fields.items() if key != "demands"})


ProcessingOp = Annotated[Union[tuple(
    [_without_demands(cls) for cls in [*flat._OPS, flat.FlatCall]])], Field(discriminator="op")]


class ProcessingSegment(StrictSpec):
    mode: Literal["default", "local", "model"] = "default"
    model_inputs: list[ValueRef] = Field(default_factory=list)
    ops: list[ProcessingOp] = Field(default_factory=list)
    returns: list[ValueRef] = Field(default_factory=list)
    evidences: list[flat.WireEvidence] = Field(default_factory=list)

    @model_validator(mode="after")
    def explicit_returns(self):
        return flat.FlatProcessing.explicit_returns(self)


class ProcessingCase(flat.FlatCase):
    segments: list[ProcessingSegment] = Field(default_factory=list,
        description="Actual additional processing only; [] is valid for a candidate that yields an existing value.")


class ProcessingCases(flat.FlatCaseSummary):
    cases: list[ProcessingCase] = Field(min_length=1)


ProcessingBodySegment = Annotated[Union[
    Annotated[ProcessingSegment, Tag("processing")],
    Annotated[ProcessingCases, Tag("cases")]], Discriminator(flat.segment_kind)]


class ProcessingForEach(StrictSpec):
    kind: Literal["for_each"]
    collection: ValueRef
    item: Text
    body: list[ProcessingBodySegment] = Field(min_length=1)
    yield_value: ValueRef | None = Field(default=None, alias="yield")
    output: Text | None = None
    evidences: list[flat.WireEvidence] = Field(default_factory=list)

    @model_validator(mode="after")
    def paired_result(self):
        return flat.FlatForEach.paired_result(self)


ProcessingTopSegment = Annotated[Union[
    Annotated[ProcessingSegment, Tag("processing")],
    Annotated[ProcessingForEach, Tag("for_each")],
    Annotated[ProcessingCases, Tag("cases")]], Discriminator(flat.segment_kind)]


class ProcessingIR(StrictSpec):
    action_bindings: ActionBindings | None = None
    source_actions: list[SourceAction] = Field(default_factory=list)
    order: Literal["fixed", "partial"] = "fixed"
    evidences: flat.WireEvidences
    segments: list[ProcessingTopSegment] = Field(default_factory=list)
    output_bindings: list[flat.FlatBinding] = Field(default_factory=list)

    @model_validator(mode="after")
    def protected_layout(self):
        return flat.checked_outcome_layout(self)


class ProcessingFragment(StrictSpec):
    ir_semantics: dict[Text, ProcessingIR]
    locations: dict[Text, flat.FlatLocation] = Field(default_factory=dict)
    expressions: list[flat.FlatSupplement] = Field(default_factory=list)
    processing_gaps: list[flat.FlatProcessingGap] = Field(default_factory=list)

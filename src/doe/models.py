"""Strict, stage-local sensitivity and sink comparisons.

The conclusion concerns supported preservation rules and declared sensitivity;
it is neither an execution observation nor an irreplacability proof.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, model_serializer

from skillflow.common.source.evidence import Text
from skillflow.processing.contracts.boundaries import SinkBoundary
from skillflow.task.models import TaskSourceSpan
from skillflow.propagation.data.models import PathStep
from skillflow.propagation.backward.results import BoundaryPayload, Derivation
from skillflow.propagation.backward.constraints.results import ConstraintSupport


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Each(Strict):
    kind: Literal["each"]


RangePath = list[PathStep | Each]
Property = Literal["value", "presence", "cardinality", "shape", "truth"]
Relation = Literal["direct", "derived", "possible"]
Index = Annotated[int, Field(strict=True, ge=0)]


class SensitivityDerivation(Strict):
    declaration_id: Text
    data_id: Text
    label: Text
    property: Property
    path: RangePath
    excluded_paths: list[RangePath]
    relation: Relation
    rules: list[Text]
    parents: list[Text]


class FieldReduction(Strict):
    kind: Literal["exclude_field"]
    path: Annotated[RangePath, Field(min_length=1)]


class InputReduction(Strict):
    """Remove this supplied input, without representing it as an empty field."""
    kind: Literal["remove_input"]


class DataReview(Strict):
    id: Text
    operation_id: Text
    input_index: Index
    derivation_id: Text
    conclusion: Literal["excess_supported", "possible_excess", "no_excess_established"]
    reason: Text
    demand_refs: list[Text]
    constraint_refs: list[Text]
    assessment_refs: list[Text] = Field(default_factory=list)
    limitation_refs: list[Text] | None = None
    reduction: Annotated[FieldReduction | InputReduction, Field(discriminator="kind")] | None

    @model_serializer(mode="wrap")
    def omit_empty_assessment_refs(self, handler):
        value = handler(self)
        if not self.assessment_refs:
            value.pop("assessment_refs", None)
        if self.limitation_refs is None:
            value.pop("limitation_refs", None)
        return value


class ResponseProjection(Strict):
    data_id: Text
    path: RangePath
    basis: Literal["signature", "adapter"]
    source: TaskSourceSpan


class ContentPurpose(Strict):
    """A Task selector in encoder coordinates, independent of member presence."""
    path: RangePath
    excluded_paths: list[RangePath]
    property: Property
    requirement_id: Text
    demand_ref: Text
    source_assessment_id: Text
    source_evidence: list[Index]
    required_when_present: list[ResponseProjection] = Field(default_factory=list, exclude_if=lambda v: not v)
    source_data_ids: list[Text]


class SensitivityMatch(Strict):
    review_ref: Text
    relation: Relation
    source_refs: list[Text] = Field(default_factory=list, exclude_if=lambda v: not v)
    dependency_refs: list[Text] = Field(default_factory=list, exclude_if=lambda v: not v)
    mixed: bool = Field(default=False, exclude_if=lambda v: not v)
    subfield: bool = Field(default=False, exclude_if=lambda v: not v)


class DeliveryRange(Strict):
    """Evidence offsets refer to the named assessment, never another use of its data."""
    operation_id: Text
    input_index: Index
    data_id: Text
    assessment_id: Text
    view: Literal["payload", "json", "text"]
    carrier_path: RangePath | None = Field(default=None, exclude_if=lambda value: value is None)
    part_index: Index | None = Field(default=None, exclude_if=lambda value: value is None)
    source_input_index: Index | None = Field(default=None, exclude_if=lambda value: value is None)
    property: Property
    path: RangePath
    excluded_paths: list[RangePath]
    presence: Literal["present", "conditional", "unknown"]
    member_evidence: dict[Literal["present", "absent", "optional", "unknown", "missing_index"], list[Text]] = Field(
        default_factory=dict, exclude_if=lambda value: not value)
    status: Literal["Required", "Unresolved", "Excess"]
    basis: Literal["necessary", "necessary_when_present", "common_request",
                   "joint_omission", "conditional_presence", "conflicting_evidence",
                   "retention_bound", "missing_evidence", "no_members", "required_member", "outside_purpose"]
    member_contract: Literal["required", "optional"] | None = Field(default=None, exclude_if=lambda v: v is None)
    member_type: Literal["string", "number", "boolean"] | None = Field(default=None, exclude_if=lambda v: v is None)
    value_basis: Literal["boolean", "empty_array", "ordered_members"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    evidence: list[Index]
    purposes: list[ContentPurpose] = Field(default_factory=list, exclude_if=lambda value: not value)
    independent_refs: list[Text] = Field(default_factory=list, exclude_if=lambda value: not value)
    sensitivity_refs: list[Text]
    sensitivity_evidence: list[SensitivityMatch] = Field(default_factory=list, exclude_if=lambda v: not v)
    source_operation: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    source_data_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    source_assessment_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    source_evidence: list[Index] = Field(default_factory=list, exclude_if=lambda value: not value)


class SinkReview(BoundaryPayload):
    related_requirements: list[Text]
    data_reviews: list[DataReview]
    limitations: list[Text]
    necessity: list[DeliveryRange]


class Diagnostic(Strict):
    id: Text
    code: Text
    reason: Text
    instruction_id: Text | None
    operation_id: Text | None
    blocking: bool
    affected_instruction_ids: list[Text] | None = None

    @model_serializer(mode="wrap")
    def omit_empty_scope(self, handler):
        result = handler(self)
        if self.affected_instruction_ids is None:
            result.pop("affected_instruction_ids", None)
        return result


class SharedDerivations(Strict):
    sensitivity: dict[Text, SensitivityDerivation]
    demand: dict[Text, Derivation]


class Coverage(Strict):
    declared_scopes: Index
    declarations: Index
    resolved_declarations: Index
    sinks: Index
    expected_sinks: Index
    sensitivity_basis: Literal["declared_ranges_only"]
    range_evidence: Literal["field"]
    demand_status: Literal["complete", "partial"]
    unresolved_boundaries: list[SinkBoundary] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def omit_empty_boundary_gaps(self, handler):
        result = handler(self)
        if not self.unresolved_boundaries:
            result.pop("unresolved_boundaries", None)
        return result


class SensitivityResult(Strict):
    schema_version: Literal["skillflow-sensitivity-review-v13"]
    declaration_aliases: dict[Text, list[Text]]
    status: Literal["complete", "partial"]
    sinks: list[SinkReview]
    derivations: SharedDerivations
    constraints: ConstraintSupport
    diagnostics: list[Diagnostic]
    coverage: Coverage


def resolve_data_review(review: dict, sink: dict, derivations: dict) -> dict:
    """Resolve a compact row for checks and display without mutating wire data.

    The original input_index is an operation slot, not an index in the filtered
    payload list. Range truth belongs to the referenced derivation. Current
    comparisons retain their recomputed local limitation references; legacy
    display-only rows without this field retain the boundary's complete list.
    """
    checked = DataReview.model_validate(review).model_dump(mode="json")
    identity = checked["derivation_id"]
    if identity not in derivations:
        raise ValueError("Dangling sensitivity review derivation")
    signal = SensitivityDerivation.model_validate(derivations[identity]).model_dump(mode="json")
    limitations = checked.get("limitation_refs", sink["limitations"])
    if len(limitations) != len(set(limitations)) or not set(limitations) <= set(sink["limitations"]):
        raise ValueError("Comparison limitations must reference distinct existing boundary limitations")
    return {**deepcopy(checked), **{key: deepcopy(signal[key]) for key in (
        "data_id", "label", "property", "path", "excluded_paths", "relation", "declaration_id")},
        "limitations": deepcopy(limitations)}

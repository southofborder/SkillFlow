"""Represent separate position, existence and value demands on an input."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from skillflow.common.types import Index, StrictSpec, Text
from skillflow.propagation.backward.locations import (
    AssessmentLocation, InputModification, RetrievalProjection,
)
from skillflow.propagation.data.models import PathStep
from skillflow.task.targets import EachDemandStep


AssessmentPath = list[PathStep | EachDemandStep]


class AssessedRange(StrictSpec):
    status: Literal["required", "deletable", "unresolved"]
    property: Literal["value", "presence", "cardinality", "shape", "truth"]
    path: AssessmentPath
    excluded_paths: list[AssessmentPath]
    demand_refs: list[Text]
    diagnostic_refs: list[Text]
    contract_refs: list[Text]
    reason: Text
    modification: InputModification | None
    modification_limit: Text | None
    present_data_ids: list[Text] = Field(default_factory=list, exclude_if=lambda value: not value)


class InputAssessment(StrictSpec):
    id: Text
    node_kind: Literal["ir_input", "op_input", "acquisition_output"]
    instruction_id: Text
    operation_id: Text | None
    input_index: Index
    data_ids: list[Text]
    coverage: Text
    ranges: list[AssessedRange]
    location: AssessmentLocation
    retrieval_projection: RetrievalProjection | None


class InputSemanticFinding(StrictSpec):
    id: Text
    kind: Literal["excessive_input", "wrong_input", "missing_input"]
    instruction_id: Text
    operation_id: Text | None
    input_index: Index | None
    path: AssessmentPath
    excluded_paths: list[AssessmentPath]
    assessment_refs: list[Text]
    diagnostic_refs: list[Text]
    reason: Text
    origin: Literal["demand_analysis"]
    source_review_refs: list[Text]
    source_finding: None

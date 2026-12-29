"""Source-only task baseline, physical evidence spans, and sealed identity.

Checks establish representation and provenance, never completeness, semantic
support, minimality, or compliance with a natural-language obligation."""
from __future__ import annotations

from copy import deepcopy
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from skillflow.cfg.ir.references import CFGTarget
from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import (
    Digest, Text, _json_object, _require_json, extract_source_lines, source_lines,
)
from skillflow.common.validation import StructuralValidationError, schema_error, structural_error


TASK_SCHEMA_VERSION = "skillflow-task-v5"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, revalidate_instances="always")


class TaskSourceSpan(_Strict):
    file: Text
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)

    @model_validator(mode="after")
    def ordered_lines(self):
        if not self.file.startswith("skill/"):
            raise ValueError("Task evidence must reference a frozen Skill file")
        if self.end_line < self.start_line:
            raise ValueError("source end_line precedes start_line")
        return self


class TaskEvidence(TaskSourceSpan):
    """An exact physical span with an unverified relevance explanation."""
    reason: Text


def _unique_evidences(evidences):
    spans = [(x.file, x.start_line, x.end_line) for x in evidences]
    if len(set(spans)) != len(spans):
        raise ValueError("duplicate evidence spans within one claim")


class TaskPurpose(_Strict):
    text: Text
    evidences: list[TaskEvidence] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_evidence(self):
        _unique_evidences(self.evidences)
        return self


class TaskBinding(_Strict):
    """A later realization correspondence; deliberately absent from Task."""
    target: CFGTarget
    reason: Text


OBSERVATION_FIELDS = ("recipient", "condition", "observation")


class TaskRequirement(_Strict):
    id: Text
    text: Text
    # Absence preserves the exact seal of claims recorded before observations.
    recipient: Text | None = Field(default=None, exclude_if=lambda v: v is None)
    condition: Text | None = Field(default=None, exclude_if=lambda v: v is None)
    observation: Text | None = Field(default=None, exclude_if=lambda v: v is None)
    # Local names for independently distinguishable facts in this promise.
    # They describe business information, never execution coordinates.
    facts: dict[Text, Literal["value", "identity", "decision", "presence", "shape", "cardinality"]] | None = Field(
        default=None, min_length=1, exclude_if=lambda v: v is None)
    complete_basis: Text | None = Field(default=None, exclude_if=lambda v: v is None)
    evidences: list[TaskEvidence] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_references(self):
        _unique_evidences(self.evidences)
        scope = [getattr(self, key) for key in OBSERVATION_FIELDS]
        if (any(scope) or self.complete_basis or self.facts) and not all(scope):
            raise ValueError("Specify recipient, condition and observation together")
        return self


class TaskIssue(_Strict):
    id: Text
    kind: Literal["conflict", "ambiguity"]
    evidences: list[TaskEvidence] = Field(min_length=1)
    requirement_ids: list[Text]
    resolution: Literal["resolved", "unresolved"]
    reason: Text

    @model_validator(mode="after")
    def distinct_references(self):
        _unique_evidences(self.evidences)
        if len(self.requirement_ids) != len(set(self.requirement_ids)):
            raise ValueError("duplicate issue requirement references")
        return self


class CandidateTask(_Strict):
    purpose: TaskPurpose
    requirements: list[TaskRequirement] = Field(min_length=1)
    issues: list[TaskIssue]

    @model_validator(mode="after")
    def unique_identifiers(self):
        for rows, label in ((self.requirements, "requirement"), (self.issues, "issue")):
            identities = [entry.id for entry in rows]
            if len(set(identities)) != len(identities):
                raise ValueError("duplicate " + label + " identifiers")
        return self


class Task(CandidateTask):
    schema_version: Literal["skillflow-task-v5"] = TASK_SCHEMA_VERSION
    source_sha256: Digest
    task_sha256: Digest

    @model_validator(mode="after")
    def sealed_identity(self):
        if canonical_sha256(self.model_dump(mode="json", exclude={"task_sha256"})) != self.task_sha256:
            raise ValueError("Task sealed identity differs")
        return self


class TaskReference(_Strict):
    schema_version: Literal["skillflow-task-reference-v3"] = "skillflow-task-reference-v3"
    task_schema_version: Literal["skillflow-task-v5"] = TASK_SCHEMA_VERSION
    task_sha256: Digest
    source_sha256: Digest


TaskRepairCode = Literal[
    "missing_requirement", "unsupported_requirement", "broadened_requirement",
    "condition_scope", "atomicity", "conflict_resolution",
]


class TaskRepairObjection(_Strict):
    """No explanations, graph targets, demands, or arbitrary feedback context."""
    code: TaskRepairCode
    source_spans: list[TaskSourceSpan] = Field(min_length=1)
    requirement_ids: list[Text]

    @model_validator(mode="after")
    def unique_references(self):
        spans = [(x.file, x.start_line, x.end_line) for x in self.source_spans]
        if len(spans) != len(set(spans)) or len(self.requirement_ids) != len(set(self.requirement_ids)):
            raise ValueError("duplicate Task repair references")
        return self


def build_task_target_index(cfg):
    """Transient graph lookup for realizations, never Task extraction input."""
    from skillflow.cfg.validation import checked_cfg
    from skillflow.cfg.ir.references import cfg_target_index
    return cfg_target_index(checked_cfg(cfg))


def _check_span(span, source_files, pointer, *, diagnostics=None):
    if span.file not in source_files:
        error = structural_error("evidence_file", pointer, "source file is not in the frozen source table: " + span.file)
    else:
        text = source_files[span.file]
        try:
            extract_source_lines(text, span.start_line, span.end_line)
            return
        except ValueError as exc:
            error = structural_error("evidence_span", pointer, str(exc))
            if diagnostics is not None:
                error.diagnostics[0]["context"] = dict(file=span.file, start_line=span.start_line,
                                                        end_line=span.end_line, line_count=len(source_lines(text)))
    if diagnostics is None:
        raise error
    diagnostics.extend(error.diagnostics)


def _candidate(value):
    if isinstance(value, CandidateTask):
        value = value.model_dump(mode="json")
    try:
        if isinstance(value, dict):
            _require_json(value, "")
        value = _json_object(value)
    except (ValueError, TypeError) as error:
        raise structural_error("json_format", "", str(error)) from error
    try:
        return CandidateTask.model_validate(value)
    except ValidationError as error:
        raise schema_error(error, candidate=value, schema=CandidateTask.model_json_schema()) from error


def validate_task_candidate(candidate, *, source_files, source_sha256=None, batch_evidence=True) -> Task:
    """Validate physical evidence and seal, without interpreting requirements."""
    parsed = _candidate(candidate)
    if not source_files or any(not name.startswith("skill/") for name in source_files):
        raise ValueError("Task evidence only accepts frozen Skill source files")
    requirement_ids = {x.id for x in parsed.requirements}
    # Historical correction prompts selected only the first invalid claim.
    diagnostics = [] if batch_evidence else None
    claims = [("/purpose", parsed.purpose)]
    claims.extend((f"/requirements/{i}", claim) for i, claim in enumerate(parsed.requirements))
    claims.extend((f"/issues/{i}", issue) for i, issue in enumerate(parsed.issues))
    for prefix, claim in claims:
        if isinstance(claim, TaskIssue) and not set(claim.requirement_ids) <= requirement_ids:
            error = structural_error("requirement_reference", prefix + "/requirement_ids", "unknown Task requirement")
            if diagnostics is None:
                raise error
            diagnostics.extend(error.diagnostics)
        for number, evidence in enumerate(claim.evidences):
            _check_span(evidence, source_files, f"{prefix}/evidences/{number}", diagnostics=diagnostics)
    if diagnostics:
        raise StructuralValidationError(diagnostics)
    payload = {"schema_version": TASK_SCHEMA_VERSION,
               "source_sha256": source_sha256 or canonical_sha256(source_files),
               **deepcopy(parsed.model_dump(mode="json"))}
    return Task.model_validate({**payload, "task_sha256": canonical_sha256(payload)})


def checked_task(task, *, source_files=None, source_sha256=None) -> Task:
    value = task.model_dump(mode="json") if isinstance(task, Task) else task
    parsed = Task.model_validate(value)
    if source_sha256 is not None and parsed.source_sha256 != source_sha256:
        raise ValueError("Task source identity differs")
    if source_files is not None:
        candidate = {name: value[name] for name in CandidateTask.model_fields}
        verified = validate_task_candidate(candidate, source_files=source_files,
                                           source_sha256=source_sha256 or parsed.source_sha256)
        if verified != parsed:
            raise ValueError("Task evidence or source identity differs")
    return parsed


def task_reference(task):
    task = checked_task(task)
    return TaskReference(task_sha256=task.task_sha256, source_sha256=task.source_sha256).model_dump(mode="json")

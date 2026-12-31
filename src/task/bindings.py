"""Grounding of an immutable source Task; expression is not enforcement."""
from __future__ import annotations
from collections import defaultdict

from typing import Literal
from pydantic import Field, model_validator, model_serializer, ValidationError
from skillflow.task.models import _Strict, TaskBinding, TaskEvidence, _check_span
from skillflow.common.source.evidence import Text, json_pointer
from skillflow.cfg.ir.references import OperandRef, OperationTarget, resolve_cfg_target, target_key
from skillflow.task.targets import GoalPath
from skillflow.common.validation import StructuralValidationError, structural_error, schema_error
from skillflow.task.constraints import TaskConstraint


class SelectionEvidence(_Strict):
    """Support for a positional selection at one recipient, independent of the layout."""
    basis: Text
    identity: Text
    aligned: bool | None = Field(default=None, exclude_if=lambda v: v is None)


class PurposeRange(_Strict):
    """Review of remaining Task uses for a particular output or consumed slot."""

    target: OperandRef | OperationTarget
    path: GoalPath = Field(default_factory=list)
    remainder: Literal["independent", "unresolved"]
    selection: SelectionEvidence | None = Field(default=None, exclude_if=lambda x: x is None)
    known: dict[Text, TaskEvidence] | None = Field(default=None, exclude_if=lambda v: v is None)
    inherit: Text | None = Field(default=None, exclude_if=lambda v: v is None)
    # A positive link to the same result, or an explicit content-free duty.
    # An omitted field leaves the existing list of goals authoritative.
    content: Literal["result", "none"] | None = Field(default=None, exclude_if=lambda x: x is None)
    scope: Literal["instance", "definition"] = "instance"
    reason: Text

    @model_validator(mode="after")
    def consumed_slot(self):
        if self.inherit and (self.content == "none" or not isinstance(self.target, OperandRef)):
            raise ValueError("Inherit a named result only at a CFG input with content.")
        if isinstance(self.target, OperationTarget):
            if self.target.slot.kind != "input" or self.target.phase is not None:
                raise ValueError("A delivery review identifies its consumed input slot.")
        elif self.target.side != "input":
            raise ValueError("Review a return input or a delivery's input slot.")
        return self


def explicit_purposes(realizations):
    return any(row.get("reviewed") is not None for row in realizations)


def missing_facts(facts, goals, reviews, declarations=None):
    """Compare declared distinctions to witnesses at one receiving use.

    A name is local to the promise. Never infer business meaning from a
    field name. Review evidence has already been checked against the source.
    """
    known = {name for review in reviews for name in review.get("known") or ()}
    for name, kind in facts.items():
        if name in known:
            continue
        named = [g for g in goals if g.get("fact") == name and g["preserve"] != "action"]
        values = [g for g in named if not g.get("fact_source") or g["fact_source"] == g.get("requirement_id")]
        # A local witness cannot be discharged by a homonym in another
        # component. A pure forwarding promise may adopt one typed witness.
        if not values and len(named) == 1:
            g = named[0]
            source, path = g["fact_source"], g.get("path", [])
            if ((declarations or {}).get(source, {}).get(name) == kind and any(
                    r.get("inherit") == source and path[:len(r.get("path", []))] == r.get("path", [])
                    for r in reviews)):
                values = named
        allowed = {"value", kind}
        if kind == "decision":
            allowed.add("truth")
        if not any(g["preserve"] in allowed and not g.get("upper_bound") for g in values):
            yield name, kind, values


def receiver_gaps(facts, goals, row, exits, *, declarations=None):
    """Compare each receiving port separately, before deduplicating witnesses."""
    if not facts:
        return
    fields, reviews, sites = defaultdict(list), defaultdict(list), {}
    for goal in goals:
        target = goal["target"]
        if goal["preserve"] != "action":
            fields[target_key(target)].append(goal)
    for binding in row.get("bindings", ()):
        target = binding["target"]
        if target.get("side") == "input" and target.get("instruction_id") in exits:
            sites[target_key(target)] = target
    for review in row.get("reviewed") or ():
        key = target_key(review["target"])
        reviews[key].append(review)
        if review.get("content") != "none" or review.get("known"):
            sites[key] = review["target"]
    explicit = bool(sites)
    for key, selected in fields.items():
        target = selected[0]["target"]
        if not explicit or target.get("side") == "input" and target.get("instruction_id") in exits:
            sites[key] = target
    for key, target in sites.items():
        for name, kind, support in missing_facts(facts, fields[key], reviews[key], declarations):
            yield target, name, kind, support


def bound_return_values(cfg, realizations, goals):
    """Legacy archives alone interpret a bound return operand as a value goal.

    This applies per requirement and port. An explicit field, presence or shape
    goal already defines the scope. Generic instruction bindings, internal
    returns and exceptional completions remain correspondence only.
    """
    if explicit_purposes(realizations):
        return
    exits = {ir["id"] for block in cfg["blocks"].values() for ir in block["instructions"][-1:]
             if ir["opcode"] == "return" and ir.get("metadata", {}).get("completion") != "throw"}
    covered = {(g["requirement_id"], target_key(g["target"])) for g in goals}
    for r, row in enumerate(realizations):
        if row.get("status") in {"retained_only", "unmapped"}:
            continue
        req = row["requirement_id"]
        for b, binding in enumerate(row.get("bindings", [])):
            target = binding["target"]
            if target.get("side") != "input" or target["instruction_id"] not in exits:
                continue
            if (req, target_key(target)) not in covered:
                yield r, b, {"requirement_id": req, "target": dict(target), "preserve": "value",
                             "path": [], "expected": None, "expected_path": [],
                             "reason": f"Bound normal return at /realizations/{r}/bindings/{b}."}


class RealizationGap(_Strict):
    reason: Text
    evidences: list[TaskEvidence] = Field(min_length=1)


class TaskRealization(_Strict):
    requirement_id: Text
    status: Literal["expressed", "partial", "retained_only", "unmapped"]
    bindings: list[TaskBinding]
    gaps: list[RealizationGap]
    constraints: list[TaskConstraint] = Field(default_factory=list)
    reviewed: list[PurposeRange] | None = Field(default=None, exclude_if=lambda x: x is None)

    @model_serializer(mode="wrap")
    def omit_empty_constraints(self, handler):
        result = handler(self)
        if not result.get("constraints"):
            result.pop("constraints", None)
        return result

    @model_validator(mode="after")
    def honest_expression(self):
        if self.status == "expressed" and self.gaps:
            raise ValueError("expressed realization cannot hide remaining gaps")
        if self.status != "expressed" and not self.gaps:
            raise ValueError("incomplete realization must describe its remaining limitation")
        if self.status == "unmapped" and self.bindings:
            raise ValueError("unmapped realization cannot claim graph bindings")
        keys = [target_key(binding.target) for binding in self.bindings]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate realization bindings")
        from skillflow.common.llm.recording import canonical_sha256
        constraints = [canonical_sha256(item.model_dump(mode="json")) for item in self.constraints]
        if len(constraints) != len(set(constraints)):
            raise ValueError("duplicate realization constraints")
        return self


def realization_coverage(known, ids):
    present = set(ids)
    if len(ids) == len(present) and present == known:
        return []
    return structural_error("realization_coverage", "/realizations",
        "Realizations must cover every Task requirement exactly once.",
        missing=sorted(known - present), unexpected=sorted(present - known)).diagnostics


def validate_realizations(values, *, task, cfg, source_files, goals, invalid_seed_requirements=()):
    rows, diagnostics = [], []
    for index, value in enumerate(values):
        try:
            rows.append(TaskRealization.model_validate(value))
        except ValidationError as error:
            diagnostics.extend(schema_error(error, f"/realizations/{index}", candidate=value,
                                            schema=TaskRealization.model_json_schema()).diagnostics)
    if diagnostics:
        # The row grammar is prerequisite to coverage/seed checks.
        raise StructuralValidationError(diagnostics)
    known = {item.id for item in task.requirements}
    diagnostics.extend(realization_coverage(known, [row.requirement_id for row in rows]))
    seeded = {goal.requirement_id for goal in goals}
    for index, row in enumerate(rows):
        prefix = f"/realizations/{index}"
        # One short syntax lesson per diagnostic batch, never a proposed seed.
        seed_hint = {} if any(item["code"] == "realization_seed" for item in diagnostics) else {
            "format_example": (
                'Status fragments: {"status":"expressed","gaps":[]} requires a supported positive demand or constraint; '
                '{"status":"partial"} requires an executable demand or constraint and nonempty gaps; '
                '{"status":"retained_only"} requires neither and nonempty gaps. '
                'These are fragments, not replacement realizations. Do not invent a demand or remove a supported demand to change status.')}
        seed_checkable = row.requirement_id not in invalid_seed_requirements
        has_expression = row.requirement_id in seeded or bool(row.constraints) or any(r.known for r in row.reviewed or ())
        if seed_checkable and row.requirement_id in known and row.status in {"expressed", "partial"} and not has_expression:
            diagnostics.extend(structural_error("realization_seed", prefix,
                "An expressed or partial requirement needs a real positive goal or supported constraint.",
                requirement_id=row.requirement_id, current=row.status,
                allowed="Supply a supported demand or constraint, or retain the remaining gap as retained_only/unmapped.",
                **seed_hint).diagnostics)
        if seed_checkable and row.status in {"retained_only", "unmapped"} and has_expression:
            diagnostics.extend(structural_error("realization_seed", prefix,
                "Retained-only or unmapped requirements cannot claim positive seeds or executable constraints.",
                requirement_id=row.requirement_id, current=row.status,
                allowed="Keep supported demands and choose expressed/partial consistently with remaining gaps.",
                **seed_hint).diagnostics)
        for binding_index, binding in enumerate(row.bindings):
            try:
                resolve_cfg_target(binding.target, cfg)
            except ValueError as error:
                diagnostics.extend(structural_error("realization_target",
                    prefix + f"/bindings/{binding_index}/target", str(error),
                    current=binding.target.model_dump(mode="json")).diagnostics)
        for gap_index, gap in enumerate(row.gaps):
            for evidence_index, evidence in enumerate(gap.evidences):
                _check_span(evidence, source_files, prefix + f"/gaps/{gap_index}/evidences/{evidence_index}",
                            diagnostics=diagnostics)
        for i, review in enumerate(row.reviewed or ()):
            for name, evidence in (review.known or {}).items():
                if not any(r.id == row.requirement_id and name in (r.facts or {}) for r in task.requirements):
                    diagnostics.extend(structural_error("unknown_fact", prefix + json_pointer("reviewed", i, "known", name),
                        "Cite existing knowledge only for a named fact of this promise.").diagnostics)
                _check_span(evidence, source_files, prefix + json_pointer("reviewed", i, "known", name),
                            diagnostics=diagnostics)
    if diagnostics:
        raise StructuralValidationError(diagnostics)
    return [row.model_dump(mode="json") for row in rows]

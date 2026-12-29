"""Source-backed semantic input requirements, separate from forward influence.

These contracts describe information needed to preserve a selected output or
fulfil a tool interface. New analyses consume compiled requirements directly.
Historical source review remains a separate input when reading old analyses.
"""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Annotated, Literal

from pydantic import Field, model_validator, model_serializer

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import extract_source_lines, json_pointer
from skillflow.common.validation import StructuralValidationError, structural_error
from skillflow.task.targets import GoalPath
from skillflow.task.models import TaskEvidence
from skillflow.common.types import StrictSpec, Text, Index


InformationProperty = Literal["value", "presence", "cardinality", "shape", "truth"]


class InformationRequirement(StrictSpec):
    property: InformationProperty
    path: GoalPath = Field(default_factory=list)


class InputInformationRequirement(InformationRequirement):
    """Source-supported optionality applies only to input information."""
    if_present: bool = False

    @model_serializer(mode="wrap")
    def omit_unconditional_default(self, handler):
        result = handler(self)
        if not self.if_present:
            result.pop("if_present", None)
        return result


def unspecific_gap_reason(text):
    generic = {"opaque", "unknown", "unresolved", "not known", "black box",
               "blackbox", "opaque computation", "insufficient information",
               "more information", "review source", "inspect source", "clarify",
               "resolve ambiguity", "check the source", "check source"}
    value = text.strip().lower().rstrip(".!")
    value = re.sub(r"^(?:the|this|an?)\s+", "", value)
    value = re.sub(r"^(?:computation|operation|function|calculation|implementation)\s+(?:is|remains)\s+", "", value)
    return value in generic


class InputRequirementGap(StrictSpec):
    code: Literal["missing_source", "missing_interface", "ambiguous_semantics",
                  "conflicting_evidence", "unsupported_relation", "unmatched_output"]
    reason: Text
    missing: Text
    resolution: Text
    evidences: list[TaskEvidence] = Field(min_length=1)

    @model_validator(mode="after")
    def concrete_barrier(self):
        if any(unspecific_gap_reason(text) for text in (self.reason, self.missing, self.resolution)):
            raise ValueError("An input-requirement gap must identify the specific missing fact and its resolution; generic opacity is not a reason")
        return self


class UnresolvedInputRange(StrictSpec):
    information: InformationRequirement
    gap: InputRequirementGap


def _selector_prefix(left, right):
    """Test intersecting selector prefixes, including each/index matches."""
    def step_overlap(a, b):
        return (a == b or a == {"kind": "each"} and type(b) is int
                or b == {"kind": "each"} and type(a) is int)
    return len(left) <= len(right) and all(step_overlap(a, b) for a, b in zip(left, right))


class InputRequirement(StrictSpec):
    input_index: Index
    required: list[InputInformationRequirement]
    remainder: Literal["independent", "unresolved"]
    reason: Text
    gap: InputRequirementGap | None = None
    unresolved_ranges: list[UnresolvedInputRange] = Field(default_factory=list)

    @model_validator(mode="after")
    def complete_accounting(self):
        if (self.remainder == "unresolved") != (self.gap is not None):
            raise ValueError("Only unresolved input remainders require a concrete gap")
        keys = [canonical_sha256({key: value for key, value in row.model_dump(mode="json").items()
                                  if key in {"property", "path"}}) for row in self.required]
        if len(keys) != len(set(keys)):
            raise ValueError("Required input information must not repeat")
        unknown = [canonical_sha256(row.information.model_dump(mode="json")) for row in self.unresolved_ranges]
        if len(unknown) != len(set(unknown)) or set(keys) & set(unknown):
            raise ValueError("Unresolved input ranges must be distinct from each other and from required ranges")
        # Two claims about the same property must not overlap by ancestry.
        # Different properties are independent coordinates, not equivalent
        # information merely because they have the same path.
        for left in self.unresolved_ranges:
            for right in [*self.required, *(x.information for x in self.unresolved_ranges if x is not left)]:
                a, b = left.information.model_dump(mode="json"), right.model_dump(mode="json")
                if a["property"] == b["property"] and (_selector_prefix(a["path"], b["path"]) or _selector_prefix(b["path"], a["path"])):
                    raise ValueError("Unresolved input ranges must not overlap required or other unresolved ranges")
        return self

    @model_serializer(mode="wrap")
    def omit_absent_gap(self, handler):
        result = handler(self)
        if self.gap is None:
            result.pop("gap", None)
        if not self.unresolved_ranges:
            result.pop("unresolved_ranges", None)
        return result


def check_input_coverage(rows, input_count):
    indexes = [row.input_index if hasattr(row, "input_index") else row["input_index"] for row in rows]
    if sorted(indexes) != list(range(input_count)):
        raise ValueError("Input requirements must account for every actual input index exactly once")


class CopyRelation(StrictSpec):
    """The one value source. Other requirements select or guard this copy."""
    kind: Literal["copy"]
    input_index: Index
    path: GoalPath


class DerivedRelation(StrictSpec):
    kind: Literal["derived"]
    # Earlier maps only established sufficiency. Keep their wire form intact.
    exact: bool = Field(default=False, exclude_if=lambda v: not v)


class DemandTransferRule(StrictSpec):
    output: InformationRequirement
    inputs: list[InputRequirement]
    reason: Text
    evidences: list[TaskEvidence] = Field(min_length=1)
    # Old transfers assert backward sufficiency only. Never interpret them
    # as an exhaustive statement of forward content or change their digest.
    relation: CopyRelation | DerivedRelation | None = Field(default=None, exclude_if=lambda x: x is None)

    @model_validator(mode="after")
    def distinct_inputs(self):
        if len({row.input_index for row in self.inputs}) != len(self.inputs):
            raise ValueError("A demand-transfer rule cannot repeat an input index")
        if isinstance(self.relation, CopyRelation):
            source = self.relation
            if self.output.property != "value" or not any(
                row.input_index == source.input_index and item.property == "value"
                and not item.if_present and item.path == source.path
                for row in self.inputs for item in row.required
            ):
                raise ValueError("A copy requires the declared source value and a value output")
        return self


def _unique_needs(rules):
    if len({canonical_sha256(rule.output.model_dump(mode="json")) for rule in rules}) != len(rules):
        raise ValueError("Reverse requirements must use distinct output selectors")


class DemandTransfer(StrictSpec):
    rules: list[DemandTransferRule] = Field(min_length=1)
    output_parts: list[InformationRequirement] | None = None
    # Optional reverse refinements do not change the forward decomposition.
    needs: list[DemandTransferRule] = Field(default_factory=list, exclude_if=lambda rows: not rows)

    @model_validator(mode="after")
    def exact_output_selectors(self):
        _unique_needs(self.needs)
        selectors = [canonical_sha256(rule.output.model_dump(mode="json")) for rule in self.rules]
        if len(set(selectors)) != len(selectors):
            raise ValueError("Demand-transfer output selectors must be distinct")
        if any(rule.relation is not None for rule in self.rules):
            if not all(rule.relation is not None for rule in self.rules):
                raise ValueError("All field rules must describe forward relations")
            if self.output_parts is None:
                if not any(r.output == InformationRequirement(property="value") for r in self.rules):
                    raise ValueError("Field relations need a whole value or a complete output decomposition")
            elif set(selectors) != {canonical_sha256(part.model_dump(mode="json")) for part in self.output_parts}:
                raise ValueError("Every field relation must be included in the output decomposition")
            paths = [rule.output.model_dump(mode="json")["path"] for rule in self.rules
                     if rule.output.property == "value"]
            if any(_selector_prefix(a, b) or _selector_prefix(b, a)
                   for i, a in enumerate(paths) for b in paths[i + 1:]):
                raise ValueError("Output value relations must not overlap")
        if self.output_parts is not None:
            parts = [canonical_sha256(part.model_dump(mode="json")) for part in self.output_parts]
            if not parts or len(parts) != len(set(parts)) or not set(parts) <= set(selectors):
                raise ValueError("Closed output parts must be nonempty, distinct and match authored output rules")
            if any(part.property == "value" and not part.path for part in self.output_parts):
                raise ValueError("Closed output parts cannot include the recursive whole-output value")
        return self

    @model_serializer(mode="wrap")
    def omit_absent_parts(self, handler):
        result = handler(self)
        if self.output_parts is None:
            result.pop("output_parts", None)
        return result


class AcquisitionReturnedRange(InformationRequirement):
    property: Literal["value"]


class AcquisitionProjectionCapability(StrictSpec):
    selection_input_index: Index
    selection_parameter_path: GoalPath
    returned_range: AcquisitionReturnedRange
    reason: Text
    evidences: list[TaskEvidence] = Field(min_length=1)


class ToolArgument(InputRequirement):
    # Compiled from declared containers. Only the invocation minimum is known
    # here. A response or a Task may still require the contents.
    content_paths: list[GoalPath] = Field(default_factory=list, exclude_if=lambda paths: not paths)


class ToolInputContract(StrictSpec):
    inputs: list[ToolArgument]
    reason: Text
    evidences: list[TaskEvidence] = Field(min_length=1)
    # Guaranteed JSON values on normal completion. [] as a path denotes
    # the result itself, never all its possible descendants.
    output_paths: list[list[Text | Index]] = Field(default_factory=list, exclude_if=lambda paths: not paths)
    acquisition_projections: list[AcquisitionProjectionCapability] = Field(default_factory=list)
    result_needs: list[DemandTransferRule] = Field(default_factory=list, exclude_if=lambda rows: not rows)

    @model_validator(mode="after")
    def distinct_inputs(self):
        if len({row.input_index for row in self.inputs}) != len(self.inputs):
            raise ValueError("A tool-input contract cannot repeat an input index")
        _unique_needs(self.result_needs)
        for rule in self.result_needs:
            check_input_coverage(rule.inputs, len(self.inputs))
        slots = {row.input_index for row in self.inputs}
        identities = []
        for capability in self.acquisition_projections:
            if capability.selection_input_index not in slots:
                raise ValueError("An acquisition projection must bind an actual request input index")
            identities.append(canonical_sha256({key: value for key, value in capability.model_dump(mode="json").items()
                                               if key not in {"reason", "evidences"}}))
        if len(identities) != len(set(identities)):
            raise ValueError("Acquisition projection coordinates must not repeat")
        return self

    @model_serializer(mode="wrap")
    def omit_absent_projections(self, handler):
        result = handler(self)
        if not self.acquisition_projections:
            result.pop("acquisition_projections", None)
        return result


class CompiledInputContract(StrictSpec):
    id: Text
    kind: Literal["compute", "tool"]
    instruction_id: Text
    raw_pointer: Text
    raw_path: list[str | Index]
    contract: DemandTransfer | ToolInputContract

    @model_validator(mode="after")
    def identity_and_kind(self):
        if (self.kind == "compute") != isinstance(self.contract, DemandTransfer):
            raise ValueError("Input contract kind differs from its payload")
        attachment = "demand_transfer" if self.kind == "compute" else "input_contract"
        if self.raw_pointer != json_pointer("ir_semantics", self.instruction_id, *self.raw_path, attachment):
            raise ValueError("Input contract pointer differs from its raw operation coordinate")
        expected = input_contract_id(self.kind, self.instruction_id, self.raw_path, self.contract.model_dump(mode="json"))
        if self.id != expected:
            raise ValueError("Input contract identity differs from its coordinates and content")
        return self


def input_contract_id(kind, instruction_id, raw_path, contract):
    return "input_contract_" + canonical_sha256([kind, instruction_id, raw_path, contract])[:20]


def _evidences(value, path=()):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "evidences":
                for index, evidence in enumerate(child):
                    yield [*path, key, index], evidence
            else:
                yield from _evidences(child, [*path, key])
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _evidences(child, [*path, index])


def validate_contract_evidence(contract, source_files, pointer=""):
    for path, evidence in _evidences(contract):
        target = pointer + json_pointer(*path)
        if evidence["file"] not in source_files:
            raise structural_error("input_contract_evidence", target + "/file", "Input requirements must cite a frozen source file")
        try:
            extract_source_lines(source_files[evidence["file"]], evidence["start_line"], evidence["end_line"])
        except ValueError as error:
            raise structural_error("input_contract_evidence", target, str(error)) from error


def required_contract_kind(op, location_kind, *, exact_expression):
    """Attachment required by one operation, shared with revision instructions."""
    if op == "compute" and not exact_expression:
        return "compute", "demand_transfer"
    if op in {"call", "deliver", "receive"} and location_kind in {"tool", "remote"}:
        return "tool", "input_contract"
    return None


def expected_input_contract_obligations(targets, locations, *, exact_expression_targets):
    """Inventory actual operation obligations, independent of Task and demands.

    Expression keys must come from already validated expressions. A CFG or
    output-slot expression key never exempts a different operation. The caller
    validates pairing; equal operands are not a request/response identity.
    """
    exact = set(exact_expression_targets)
    rows = []
    for key, target in targets.items():
        if target.get("domain") != "transfer" or target.get("kind") != "operation":
            continue
        operation = target["value"]
        boundary = operation.get("target", operation.get("location"))
        required = required_contract_kind(operation["op"], locations.get(boundary, {}).get("kind"),
                                          exact_expression=key in exact)
        if required is None:
            continue
        kind, attachment = required
        ir, path = target["instruction_id"], target["raw_path"]
        scope = target.get("scope_path") or []
        row = {"id": "input_obligation_" + canonical_sha256([kind, ir, path])[:20],
               "kind": kind, "instruction_id": ir, "raw_path": deepcopy(path),
               "raw_pointer": json_pointer("ir_semantics", ir, *path, attachment),
               "attachment": attachment, "input_count": len(operation["inputs"]),
               "scope_path": deepcopy(scope), "operation": operation["op"]}
        if kind == "tool":
            row["location_id"] = boundary
            if operation.get("request_id") is not None:
                row["request_id"] = operation["request_id"]
                row["request_pair_id"] = "input_request_pair_" + canonical_sha256([ir, scope, operation["request_id"]])[:20]
        if operation.get(attachment) is not None:
            row["contract_id"] = input_contract_id(kind, ir, path, operation[attachment])
        rows.append(row)
    return sorted(rows, key=lambda row: row["id"])


def validate_required_input_contract_coverage(obligations, supplied_contracts):
    """Strict current-route completeness, separate from legacy normalization."""
    supplied = {row["raw_pointer"]: row for row in supplied_contracts}
    diagnostics = []
    for row in obligations:
        contract = supplied.get(row["raw_pointer"])
        if contract is None or contract["kind"] != row["kind"] or contract["id"] != row.get("contract_id"):
            diagnostics.extend(structural_error("input_contract_required", row["raw_pointer"],
                "This actual operation requires an explicit source-backed " + row["attachment"]
                + "; account for every actual input, including zero-input interfaces. Missing facts require a specific scoped gap.",
                obligation_id=row["id"], input_count=row["input_count"]).diagnostics)
    if diagnostics:
        raise StructuralValidationError(diagnostics)


def normalize_input_contracts(targets, source_files, locations, *, exact_expression_targets=()):
    """Compile source-owned attachments without consulting Task or demands."""
    result = []
    request_contracts = {}
    exact = set(exact_expression_targets)
    for key, target in targets.items():
        if target.get("domain") != "transfer" or target.get("kind") != "operation":
            continue
        operation = target["value"]
        ir, path = target["instruction_id"], target["raw_path"]
        if operation["op"] in {"deliver", "receive"} and operation.get("request_id") is not None:
            pair = (ir, canonical_sha256(target.get("scope_path", [])), operation["request_id"])
            request_contracts.setdefault(pair, []).append((path, operation.get("input_contract"), operation["op"]))
        for field, kind, model in (("demand_transfer", "compute", DemandTransfer),
                                   ("input_contract", "tool", ToolInputContract)):
            if operation.get(field) is None:
                continue
            pointer = json_pointer("ir_semantics", ir, *path, field)
            if kind == "compute" and (operation["op"] != "compute" or operation.get("expression") is not None or key in exact):
                raise structural_error("input_contract_target", pointer, "Demand transfer requires a compute without an overlapping expression")
            if kind == "tool":
                boundary = operation.get("target", operation.get("location"))
                if operation["op"] not in {"deliver", "receive"} or locations.get(boundary, {}).get("kind") not in {"tool", "remote"}:
                    raise structural_error("input_contract_target", pointer, "Tool input contracts require an actual tool or remote request/response boundary")
            typed = model.model_validate(operation[field])
            if kind == "tool" and typed.acquisition_projections and operation.get("request_id") is None:
                raise structural_error("acquisition_projection_pair", pointer + "/acquisition_projections",
                    "An acquisition projection requires an existing exact request/response pair")
            if (kind == "tool" and (typed.result_needs or typed.output_paths)
                    and operation.get("request_id") is None):
                raise structural_error("input_contract_request_pair", pointer + "/result_needs",
                    "Result requirements need a paired request and response")
            rows = [rule.inputs for rule in (*typed.rules, *typed.needs)] if kind == "compute" else [typed.inputs]
            for inputs in rows:
                check_input_coverage(inputs, len(operation["inputs"]))
            contract = typed.model_dump(mode="json")
            validate_contract_evidence(contract, source_files, pointer)
            result.append({"id": input_contract_id(kind, ir, path, contract), "kind": kind,
                           "instruction_id": ir, "raw_pointer": pointer, "raw_path": deepcopy(path),
                           "contract": contract})
    for (ir, _, _), items in request_contracts.items():
        if len({canonical_sha256(contract) for _, contract, _ in items}) > 1:
            raise structural_error("input_contract_request_pair",
                json_pointer("ir_semantics", ir, *items[-1][0], "input_contract"),
                "The paired request and response must carry the same input contract")
        if sorted(op for _, _, op in items) != ["deliver", "receive"]:
            if any(contract and contract.get("acquisition_projections") for _, contract, _ in items):
                raise structural_error("acquisition_projection_pair",
                    json_pointer("ir_semantics", ir, *items[-1][0], "input_contract", "acquisition_projections"),
                    "An acquisition projection requires one delivery and its exact paired response")
            if any(contract and (contract.get("result_needs") or contract.get("output_paths")) for _, contract, _ in items):
                raise structural_error("input_contract_request_pair",
                    json_pointer("ir_semantics", ir, *items[-1][0], "input_contract", "result_needs"),
                    "Result requirements need a paired request and response")
    return sorted(result, key=lambda row: row["id"])


def validate_compiled_input_contracts(rows, source_files, instruction_ids):
    parsed = [CompiledInputContract.model_validate(row).model_dump(mode="json") for row in rows]
    if len({row["id"] for row in parsed}) != len(parsed) or len({row["raw_pointer"] for row in parsed}) != len(parsed):
        raise ValueError("Compiled input contract identities and source coordinates must be unique")
    for index, row in enumerate(parsed):
        if row["instruction_id"] not in instruction_ids:
            raise ValueError("Compiled input contract references an absent instruction")
        validate_contract_evidence(row["contract"], source_files, f"/input_contracts/{index}/contract")
    return parsed

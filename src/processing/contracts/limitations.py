"""Source-declared processing limits and explicit program validation barriers.

These records neither supply missing values nor prove source completeness. Task
gaps remain a separate, globally conservative requirement mechanism.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Literal

from pydantic import Field, model_validator

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import extract_source_lines
from skillflow.common.validation import structural_error
from skillflow.task.models import TaskEvidence
from skillflow.common.types import StrictSpec, Text, Index


class ValidationGapError(StrictSpec):
    code: Text
    path: str
    message: Text


class ProcessingGap(StrictSpec):
    instruction_id: Text
    reason: Text
    evidences: list[TaskEvidence] = Field(default_factory=list)
    outputs: list[Index] = Field(default_factory=list)
    locations: list[Text] = Field(default_factory=list)
    control: bool = False
    unmodeled: bool = False
    origin: Literal["source", "validation"] = "source"
    validation_errors: list[ValidationGapError] = Field(default_factory=list)

    @model_validator(mode="after")
    def supported_origin(self):
        if self.origin == "source" and (not self.evidences or self.validation_errors):
            raise ValueError("a source processing gap requires physical evidence and no validation-origin errors")
        if self.origin == "validation" and not self.validation_errors:
            raise ValueError("a validation processing gap requires program validation diagnostics")
        if len(set(self.outputs)) != len(self.outputs) or len(set(self.locations)) != len(self.locations):
            raise ValueError("processing gap footprints must not repeat references")
        return self


def validation_gap(instruction_id, diagnostics, *, unmodeled=True, reason=None):
    """Build a program-owned barrier without inventing source evidence."""
    errors = [{key: deepcopy(row[key]) for key in ("code", "path", "message")}
              for row in diagnostics]
    return ProcessingGap(instruction_id=instruction_id, origin="validation", unmodeled=unmodeled,
        reason=reason or ("The processing fragment for this instruction failed structural validation; its semantics were not replaced by empty operations."
                          if unmodeled else "A semantic fragment for this instruction failed structural validation; known processing facts remain available with incomplete coverage."),
        validation_errors=errors).model_dump(mode="json")


def gap_id(gap):
    value = ProcessingGap.model_validate(gap).model_dump(mode="json")
    return "processing_gap_" + canonical_sha256(value)[:20]


def unmodeled_ids(annotation):
    gaps = annotation.get("processing_gaps", []) if isinstance(annotation, dict) else annotation.processing_gaps
    return {gap["instruction_id"] if isinstance(gap, dict) else gap.instruction_id
            for gap in gaps if (gap.get("unmodeled", False) if isinstance(gap, dict) else gap.unmodeled)}


def validate_processing_gaps(cfg, gaps, locations, *, source_files=None):
    """Check actual references and optional frozen source spans, without Task."""
    instructions = {ir["id"]: ir for block in cfg["blocks"].values() for ir in block["instructions"]}
    parsed = [ProcessingGap.model_validate(value) for value in gaps]
    seen = set()
    for index, gap in enumerate(parsed):
        path = f"/processing_gaps/{index}"
        if gap.instruction_id not in instructions:
            raise structural_error("processing_gap_instruction", path + "/instruction_id", "Processing gap references an absent instruction.")
        if any(output >= len(instructions[gap.instruction_id]["outputs"]) for output in gap.outputs):
            raise structural_error("processing_gap_output", path + "/outputs", "Processing gap references an absent CFG output.")
        if not set(gap.locations) <= set(locations):
            raise structural_error("processing_gap_location", path + "/locations", "Processing gap references an absent declared location.")
        identity = gap_id(gap)
        if identity in seen:
            raise structural_error("processing_gap_duplicate", path, "Duplicate processing gap.")
        seen.add(identity)
        if source_files is not None:
            for position, evidence in enumerate(gap.evidences):
                if evidence.file not in source_files:
                    raise structural_error("evidence_file", path + f"/evidences/{position}", "Processing gap evidence is not in the frozen Skill.")
                try:
                    extract_source_lines(source_files[evidence.file], evidence.start_line, evidence.end_line)
                except ValueError as error:
                    raise structural_error("evidence_source_range", path + f"/evidences/{position}", str(error)) from error
    return parsed


def check_processing_coverage(cfg, annotation):
    """An explicit barrier is the only permitted replacement for an IR spec."""
    if hasattr(annotation, "model_dump"):
        annotation = annotation.model_dump(mode="json")
    expected = {ir["id"] for block in cfg["blocks"].values() for ir in block["instructions"]}
    actual = set(annotation["ir_semantics"])
    absent = unmodeled_ids(annotation)
    if actual & absent or actual | absent != expected:
        raise structural_error("instruction_coverage", "/ir_semantics",
            "Every actual IR requires exactly one modeled specification or explicit unmodeled processing coverage.",
            current={"modeled": sorted(actual), "unmodeled": sorted(absent)}, allowed=sorted(expected))


def diagnostic_applies(diagnostic, instructions, *, scoped_instructions=None):
    """Program scopes supplement existing global/IR-local diagnostic semantics."""
    affected = diagnostic.get("affected_instruction_ids")
    if affected is not None:
        # Forward closure already accounts for producers. Reapplying it to
        # every backward ancestor would contaminate independent sibling outputs.
        return bool(set(affected) & set(instructions if scoped_instructions is None else scoped_instructions))
    return diagnostic.get("instruction_id") is None or diagnostic["instruction_id"] in instructions


def instruction_successors(cfg):
    """IR successors including empty blocks, without interpreting conditions."""
    blocks = cfg["blocks"]
    outgoing = {block: set() for block in blocks}
    for edge in cfg["edges"]:
        outgoing[edge["source_block_id"]].add(edge["target_block_id"])

    def starts(block, seen):
        if block in seen:
            return set()
        values = blocks[block]["instructions"]
        if values:
            return {values[0]["id"]}
        return {item for target in outgoing[block] for item in starts(target, seen | {block})}

    result = {}
    for block, value in blocks.items():
        instructions = value["instructions"]
        for position, ir in enumerate(instructions):
            result[ir["id"]] = ({instructions[position + 1]["id"]} if position + 1 < len(instructions)
                                else {item for target in outgoing[block] for item in starts(target, set())})
    return result


def reachable_instructions(cfg, start):
    return set(_reachable(instruction_successors(cfg), start, set()))


def _reachable(successors, start, reached):
    pending = [start]
    while pending:
        ir = pending.pop()
        if ir not in reached:
            reached.add(ir)
            yield ir
            pending.extend(successors.get(ir, ()))


def processing_impacts(cfg, annotation):
    """Trace affected values, actual reads of reaching state and control.

    A send consumes its arguments, never the recipient's previous messages.
    Traverse a changed state only until a definite replacement on that path.
    """
    from collections import defaultdict
    from skillflow.cfg.ir.entries import initial_state_sources
    from skillflow.processing.units.locations import address_is_unknown, locations_may_alias

    if hasattr(annotation, "model_dump"):
        annotation = annotation.model_dump(mode="json")
    if not annotation.get("processing_gaps"):
        return {}
    instructions = {ir["id"]: ir for block in cfg["blocks"].values() for ir in block["instructions"]}
    successors = instruction_successors(cfg)
    locations = annotation["locations"]
    readers, writes, kills, consumers = (defaultdict(set) for _ in range(4))
    contexts = {loc["name"]: key for key, loc in locations.items() if loc["kind"] == "runtime_context"}
    anchors = defaultdict(set)
    for key, loc in locations.items():
        for ref in loc.get("operand_refs", ()):
            if ref["side"] == "input":
                anchors[ref["instruction_id"], ref["index"]].add(key)
    for ir, instruction in instructions.items():
        for slot, value in enumerate(instruction["inputs"]):
            if value["type"] == "result":
                consumers[value["identifier"]].add(ir)
            elif value["type"] == "context_key":
                if (ir, slot) in anchors:
                    readers[ir].update(anchors[ir, slot])
                elif value["identifier"] in contexts:
                    readers[ir].add(contexts[value["identifier"]])

    # A module supplies shared state to an independent entry. Its argument
    # slots are fresh, and its control flow does not follow the module.
    handoffs = defaultdict(dict)
    if "entry_block_id" in cfg:
        for root, source in initial_state_sources(cfg).items():
            last = cfg["blocks"][source]["instructions"][-1]["id"]
            first = cfg["blocks"][root]["instructions"][0]["id"]
            handoffs[last][first] = {(locations[k]["kind"], locations[k]["name"]) for k in readers[first]}

    def state_uses(ir, events, conditional=False):
        for event in events:
            guarded = conditional or event.get("case") or event.get("requires_completion")
            if event.get("kind") == "for_each":
                state_uses(ir, event["body"], True)
            elif event.get("kind") == "processing":
                state_uses(ir, event["events"], guarded)
            for op in event.get("atomic_ops", []):
                if op["op"] == "read":
                    readers[ir].add(op["location"])
                elif op["op"] == "write":
                    location = op["target"]
                    writes[ir].add(location)
                    if op["mode"] == "append":
                        readers[ir].add(location)
                    elif not guarded and not op.get("may") and not address_is_unknown(locations[location]):
                        kills[ir].add(location)

    for ir, spec in annotation["ir_semantics"].items():
        state_uses(ir, spec["events"])

    from functools import lru_cache

    @lru_cache(None)
    def state_consumers(origin, location):
        declaration = locations[location]
        identity = (declaration["kind"], declaration["name"])

        def follow(ir):
            pending.extend(successors[ir])
            if declaration["kind"] in {"runtime_context", "storage"} and ir in handoffs:
                pending.extend(first for first, parameters in handoffs[ir].items() if identity not in parameters)

        affected, seen = set(), set()
        pending = []
        follow(origin)
        while pending:
            ir = pending.pop()
            if ir in seen:
                continue
            seen.add(ir)
            if any(locations_may_alias(declaration, locations[key]) for key in readers.get(ir, ())):
                affected.add(ir)
            if not address_is_unknown(declaration) and any(
                    identity == (locations[key]["kind"], locations[key]["name"])
                    for key in kills.get(ir, ())):
                continue
            follow(ir)
        return affected

    result = {}
    for gap in annotation["processing_gaps"]:
        origin = gap["instruction_id"]
        # A rejected note on a retained rule does not establish uncertainty
        # about every value returned by that invocation.
        if gap.get("origin") == "validation" and not any(
                gap.get(k) for k in ("unmodeled", "control", "outputs", "locations")):
            result[gap_id(gap)] = [origin]
            continue
        affected, controlled = set(), set()
        pending = [origin]
        # Explicit control uncertainty or an absent implementation can affect
        # reachability. A local precision note has no such implication.
        if gap.get("control") or gap.get("unmodeled"):
            pending.extend(_reachable(successors, origin, controlled))
        while pending:
            ir = pending.pop()
            if ir in affected:
                continue
            affected.add(ir)
            if instructions[ir]["opcode"] == "dispatch":
                pending.extend(_reachable(successors, ir, controlled))
            outputs = instructions[ir]["outputs"]
            changed = writes.get(ir, set())
            if ir == origin:
                if gap.get("outputs"):
                    outputs = [outputs[i] for i in gap["outputs"]]
                elif gap.get("locations") and not gap.get("unmodeled"):
                    outputs = []
                if gap.get("locations"):
                    changed = gap["locations"]
                elif gap.get("outputs") and not gap.get("unmodeled"):
                    # A partial output limitation does not taint unrelated state.
                    changed = set()
            for output in outputs:
                pending.extend(consumers.get(output["identifier"], ()))
            for location in changed:
                pending.extend(state_consumers(ir, location))
        result[gap_id(gap)] = sorted(affected)
    return result

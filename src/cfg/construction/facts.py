"""Compile source-located facts into a canonical CFG, retaining incomplete drafts separately."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field, replace
import json
import re
from typing import Annotated, Any, Literal, get_args

from pydantic import Field, ValidationError

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import (
    SourceRef, StrictRecord, Text, extract_source_lines, json_pointer, validate_source_ref,
)
from skillflow.cfg.construction.candidate import IRAnalysisCandidate
from skillflow.cfg.construction.compiler import allocate_candidate_ids, compile_candidate
from skillflow.cfg.ir.cfg import ControlFlowGraph
from skillflow.cfg.ir.conditions import Condition

IDENTITY = "skillflow-graph-facts-v5"

BLOCK_KIND_RULES = (
    "Use source_kind=normal for ordinary operations and for a control-only block using existing results or literals. "
    "A context or external block contains exactly one acquisition before its exit, with at least one result. "
    "A context acquisition consumes only nonempty context_key inputs. Ordinary uses refer to its produced results. "
    "An external acquisition needs an actual external resource or prior result. Put later actions in a normal "
    "successor. Preserve their original order, versions and control conditions. "
    "Keep pure choices of values, defaults or optional object members in one value action with the tested "
    "input exposed for processing. When a test gates a call, read, write or delivery, keep the branch. "
    "For a direct binary test add if={input_index:0,test:'string'} (or missing, null, equals with value, "
    "truthy, etc.) selecting a conditions operand and optional path. Put the matching arm first, else second. "
    "Use successive branches for ordered tests with effects, including short-circuit reads. "
    "If evaluating an argument can throw before a later action, give that computation its own exception "
    "exit so failure bypasses the action, e.g. serialization before file writing."
)

OUTCOME_DISPATCH_RULES = (
    "When a protected operation can continue normally or transfer control on an exception, end its block "
    "immediately after that operation with kind=outcome_dispatch. Set producer to its local operation ref, "
    "on_return to its normal continuation, on_throw to the first applicable handler test or propagation exit, "
    "and source to the physical operation. Locate each typed catch at its physical handler clause and carry "
    "the same thrown value to the matching handler or past it to the next handler or outer exceptional exit. "
    "When an argument default depends on omission, distinguish the supplied argument from the sourced default "
    "on its absent path. Control uses that invocation's disposition. Expose the normal "
    "return value or raised exception only where the source uses it. For an effect-only call both payloads "
    "may be absent. Do not synthesize a Boolean result, a response key, an exception packet or a caller marker. "
    "If the source separately computes a Boolean or tests data, preserve that ordinary branch and its inputs. "
    "Keep source-backed arguments, predecessor-specific values, external effects and the actual exception object "
    "at their producer and consumer sites."
)


class ResultValue(StrictRecord):
    result: Text


class ContextValue(StrictRecord):
    context_key: Text


class ResourceValue(StrictRecord):
    external_resource: Text


class LiteralValue(StrictRecord):
    literal: Any


Value = ResultValue | ContextValue | ResourceValue | LiteralValue


SourceRole = Literal["call", "receive", "read", "write", "deliver", "branch", "loop", "value", "other"]
SOURCE_ROLES = get_args(SourceRole)


def source_action_role(action: dict) -> str | None:
    """Resolve explicit semantics or an exact protocol role."""
    explicit, kind = action.get("role"), action.get("kind")
    canonical = kind if kind in SOURCE_ROLES else None
    if explicit is not None and (explicit not in SOURCE_ROLES or canonical and canonical != explicit):
        raise ValueError("The explicit role must be a protocol role consistent with the canonical action kind.")
    return explicit or canonical


class SourceAction(StrictRecord):
    ref: Text
    kind: Text
    source: SourceRef
    role: SourceRole | None = Field(default=None,
        description="Required for a new free-text kind. Use the actual source role; only an exact role name in kind can supply it implicitly.")


class _ActionFields(StrictRecord):
    ref: Text
    opcode: Text
    inputs: list[Value]
    outputs: list[Text]
    source: SourceRef | None
    constraints: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Action(_ActionFields):
    local_entry: Text | None = Field(default=None, description="Block ref of a local definition. inputs are actual arguments only, in order.")
    role: SourceRole | None = Field(default=None,
        description="Required for a single free-text opcode without an explicit action inventory. For multiple actions specify the role of each item.")
    source_actions: list[SourceAction] = Field(default_factory=list, min_length=1,
        description="For several actions on the same control path, list them in source order. Each ref is local to this instruction. A single action inherits the operation ref, opcode and source.")


class Exit(StrictRecord):
    source: SourceRef | None
    constraints: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Jump(Exit):
    kind: Literal["jump"]
    target: Text


class Arm(StrictRecord):
    target: Text
    condition: Text | None


class Branch(Exit):
    kind: Literal["branch"]
    conditions: list[Value] = Field(min_length=1)
    arms: list[Arm] = Field(min_length=1)
    test: Condition | None = Field(default=None, alias="if")


class OutcomeDispatch(Exit):
    kind: Literal["outcome_dispatch"]
    producer: Text = Field(description="Local ref of the immediately preceding protected operation.")
    on_return: Text
    on_throw: Text
    inputs: list[ResultValue] = Field(default_factory=list,
        description="Existing data ports of that operation consumed at this exit. They do not select its successor.")


class Return(Exit):
    kind: Literal["return"]
    values: list[Value]


ExitFact = Annotated[Jump | Branch | Return | OutcomeDispatch, Field(discriminator="kind")]


class FormalRequirement(StrictRecord):
    index: int = Field(ge=0)
    path: list[str | int] = Field(default_factory=list)
    property: Literal["presence", "shape"]
    type: Text | None = None
    when: Condition | None = None
    uncertain: bool = False
    source: SourceRef


class FunctionEntry(StrictRecord):
    source: SourceRef
    public: bool
    requirements: list[FormalRequirement] = Field(default_factory=list)


class Block(StrictRecord):
    function: FunctionEntry | None = Field(default=None, description="Only on the entry block. Its receive outputs are the ordered formals.")
    ref: Text
    source_kind: Literal["normal", "context", "external"]
    operations: list[Action]
    exit: ExitFact
    name: Text | None = None
    constraints: list[str] = Field(default_factory=list)


class Facts(StrictRecord):
    entry: Text
    blocks: list[Block] = Field(min_length=1)
    constraints: list[str] = Field(default_factory=list)


GRAPH_FACTS_SCHEMA = Facts.model_json_schema()
# The nullable variant is reserved for importing old accepted records internally.
for _name in ("Action", "Jump", "Branch", "Return", "OutcomeDispatch"):
    GRAPH_FACTS_SCHEMA["$defs"][_name]["properties"]["source"] = {"$ref": "#/$defs/SourceRef"}
_arm_condition = GRAPH_FACTS_SCHEMA["$defs"]["Arm"]["properties"]["condition"]
GRAPH_FACTS_SCHEMA["$defs"]["Arm"]["properties"]["condition"] = _arm_condition["anyOf"][0]
GRAPH_FACTS_SCHEMA["$defs"]["Branch"]["properties"]["arms"]["maxItems"] = 2


@dataclass(frozen=True)
class GraphAssembly:
    facts: dict
    candidate: dict | None
    cfg: dict | None
    slots: dict
    gaps: list
    id_map: dict
    source_sha256: str
    patch_diagnostics: list = field(default_factory=list)
    block_layout: dict = field(default_factory=dict)
    require_local_definitions: bool = False
    defer_calls: bool = False

    def to_receipt(self):
        return {"identity": IDENTITY, "origin": "model_facts", "source_sha256": self.source_sha256,
            "facts_sha256": canonical_sha256(self.facts),
            "candidate_sha256": _digest(self.candidate), "cfg_sha256": _digest(self.cfg),
            "facts": deepcopy(self.facts),
            "id_map": deepcopy(self.id_map), "slots": deepcopy(self.slots), "gaps": deepcopy(self.gaps),
            "patch_diagnostics": deepcopy(self.patch_diagnostics),
            **({"defer_calls": True} if self.defer_calls else {}),
            **({"block_layout": deepcopy(self.block_layout)} if self.block_layout else {})}


def _digest(value):
    return None if value is None else canonical_sha256(value)


def _name(value):
    return isinstance(value, str) and value.strip() and value == value.strip()


def source_digest(files):
    if not isinstance(files, dict) or not files or any(
            not _name(key) or not isinstance(value, str) for key, value in files.items()):
        raise ValueError("Expected a complete frozen source file table")
    return canonical_sha256(files)


def instruction_ref(block, operation=None):
    return (json_pointer("blocks", block, "exit") if operation is None
            else json_pointer("blocks", block, "operations", operation))


def _raw_at(value, path):
    for part in path:
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and type(part) is int and 0 <= part < len(value):
            value = value[part]
        else:
            return False, None
    return True, value


def field_slot(facts, path):
    """Return a narrow edit permission with an unambiguous logical owner."""
    if not path:
        return None
    if path == ("entry",):
        owner = ["entry"]
    elif len(path) >= 3 and path[0] == "blocks" and type(path[1]) is int:
        blocks = facts.get("blocks")
        present, block = _raw_at(facts, path[:2])
        ref = block.get("ref") if present and isinstance(block, dict) else None
        if not _name(ref) or path[2] == "ref" or sum(
                isinstance(row, dict) and row.get("ref") == ref for row in blocks) != 1:
            return None
        owner = ["block", ref, *path[2:]]
        if path[2] == "operations" and len(path) >= 4:
            present, op = _raw_at(facts, path[:4])
            op_ref = op.get("ref") if present and isinstance(op, dict) else None
            if (not _name(op_ref) or (len(path) >= 5 and path[4] == "ref")
                    or sum(isinstance(row, dict) and row.get("ref") == op_ref
                           for row in block["operations"]) != 1):
                return None
            owner = ["action", ref, op_ref, *path[4:]]
    else:
        return None
    present, prior = _raw_at(facts, path)
    return {"slot_id": "cfg_slot_" + canonical_sha256(owner)[:24], "kind": "field",
        "path": list(path), "target": json_pointer(*owner),
        "present": present, **({"old_value": deepcopy(prior)} if present else {})}


def _validation_path(raw, loc):
    """Remove Pydantic union implementation names from a response locator."""
    result, value = [], raw
    for part in loc:
        if isinstance(value, dict) and (part == value.get("kind") or part in {
                "ResultValue", "ResourceValue", "ContextValue", "LiteralValue"}):
            continue
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and type(part) is int and 0 <= part < len(value):
            value = value[part]
        else:
            result.append(part)
            break
        result.append(part)
    return tuple(result)


def _add_gap(facts, slots, gaps, code, path, message, *, editable=True):
    slot = field_slot(facts, path) if editable else None
    if slot is not None:
        slots[slot["slot_id"]] = slot
    row = {"code": code, "path": json_pointer(*path), "message": message}
    if slot is not None:
        row["slot_id"] = slot["slot_id"]
    if row not in gaps:
        gaps.append(row)


def _validate_facts(raw, slots, gaps):
    try:
        return Facts.model_validate(raw)
    except ValidationError as error:
        # A union error at an operand is repaired by replacing the single operand,
        # not by editing a field that exists only in another union alternative.
        for row in error.errors():
            loc = tuple(row["loc"])
            if any(part in {"ResultValue", "ResourceValue", "ContextValue", "LiteralValue"}
                   for part in loc if isinstance(part, str)):
                prefix = next(i for i, part in enumerate(loc) if part in {
                    "ResultValue", "ResourceValue", "ContextValue", "LiteralValue"})
                path = _validation_path(raw, loc[:prefix])
                _add_gap(raw, slots, gaps, "invalid_operand", path,
                         "Supply exactly one typed operand value with its actual identity or literal.")
                continue
            path = _validation_path(raw, loc)
            _add_gap(raw, slots, gaps, row["type"], path, row["msg"],
                     editable=row["type"] != "extra_forbidden")
        return None


def _operand(value):
    selector, content = next(iter(value.model_dump(mode="json").items()))
    return ({"type": "literal", "literal_value": content} if selector == "literal"
            else {"type": selector, "identifier": content})


def _check_authored_roles(raw, slots, gaps):
    """Check all legible role obligations even when a sibling field fails schema validation."""
    def resolve(kind, explicit, path, required):
        if not isinstance(kind, str):
            return None
        try:
            role = source_action_role({"kind": kind, "role": explicit})
        except ValueError as error:
            _add_gap(raw, slots, gaps, "source_action_role", (*path, "role"), str(error))
            return None
        if required and role is None:
            _add_gap(raw, slots, gaps, "source_action_role", (*path, "role"),
                     "Supply the role supported by this source action: " + ", ".join(SOURCE_ROLES) + ".")
        return role

    blocks = raw.get("blocks")
    if not isinstance(blocks, list):
        return
    for bi, block in enumerate(blocks):
        if not isinstance(block, dict) or not isinstance(block.get("operations"), list):
            continue
        for oi, op in enumerate(block["operations"]):
            if not isinstance(op, dict):
                continue
            path = ("blocks", bi, "operations", oi)
            actions = op.get("source_actions")
            if actions is not None and not isinstance(actions, list):
                continue
            primary = resolve(op.get("opcode"), op.get("role"), path, not actions)
            roles = {resolve(a.get("kind"), a.get("role"), (*path, "source_actions", i), True)
                     for i, a in enumerate(actions or []) if isinstance(a, dict)}
            if (actions and None not in roles and all(isinstance(a, dict) for a in actions)
                    and primary in {"call", "receive", "read", "write", "deliver", "branch", "loop"} and primary not in roles):
                _add_gap(raw, slots, gaps, "source_action_role", (*path, "source_actions"),
                         "The source action inventory must contain the operation's declared role: " + primary)


def _acquisition_layout(facts):
    """Derive physical blocks only where the submitted actions determine the boundary."""
    layout = {}
    refs = Counter(block.ref for block in facts.blocks)
    names = {*refs, facts.entry}
    for block in facts.blocks:
        if isinstance(block.exit, Jump):
            names.add(block.exit.target)
        elif isinstance(block.exit, Branch):
            names.update(arm.target for arm in block.exit.arms)
        elif isinstance(block.exit, OutcomeDispatch):
            names.update((block.exit.on_return, block.exit.on_throw))
    for block in facts.blocks:
        if block.source_kind == "normal" or refs[block.ref] != 1:
            continue
        exit = block.exit
        values = exit.conditions if isinstance(exit, Branch) else exit.values if isinstance(exit, Return) else []
        if not block.operations:
            if all(isinstance(value, (ResultValue, LiteralValue)) for value in values):
                layout[block.ref] = {"kind": "control"}
            continue
        if len(block.operations) == 1 or block.constraints:
            continue
        first, *rest = block.operations
        # A read/receive action has an explicit source boundary. A call, inferred
        # name or composite action provides no unique place to separate it.
        if first.source_actions:
            if len(first.source_actions) != 1:
                continue
            action = first.source_actions[0]
            role = action.role or action.kind
        else:
            role = first.role or first.opcode
        if role not in {"receive", "read"} or not first.outputs or not first.inputs:
            continue
        if block.source_kind == "context" and not all(isinstance(v, ContextValue) for v in first.inputs):
            continue
        if block.source_kind == "external" and not any(isinstance(v, (ResourceValue, ResultValue)) for v in first.inputs):
            continue
        if any(isinstance(v, ContextValue) for op in rest for v in op.inputs) or any(
                isinstance(v, ContextValue) for v in values):
            continue
        stem = block.ref + ".body"
        continuation = stem
        suffix = 2
        while continuation in names:
            continuation = f"{stem}.{suffix}"
            suffix += 1
        names.add(continuation)
        layout[block.ref] = {"kind": "split", "continuation": continuation}
    return layout


def _lower(facts, raw, *, files, slots, gaps, block_layout):
    blocks, edges, contexts = [], [], []
    known_blocks = Counter(block.ref for block in facts.blocks)
    known_outputs = Counter(value for block in facts.blocks
                            for action in block.operations for value in action.outputs)
    locators, edge_paths = {}, {}
    if facts.entry not in known_blocks:
        _add_gap(raw, slots, gaps, "entry_not_found", ("entry",),
                 "The entry must refer to a declared block.")

    def add_edge(ref, target, condition, path):
        edges.append({"source_block_ref": ref, "target_block_ref": target, "condition_text": condition})
        if block_layout:
            edge_paths[id(edges[-1])] = path
        if target not in known_blocks:
            _add_gap(raw, slots, gaps, "target_not_found", path, "This target does not identify a declared block.")

    def instruction(ref, opcode, values, outputs, fact, path):
        metadata = deepcopy(fact.metadata)
        if "outcome_dispatch" in metadata:
            _add_gap(raw, slots, gaps, "generated_metadata", (*path, "metadata"),
                     "Declare this route in the source-located outcome_dispatch exit fact.")
        if "branch_test" in metadata:
            _add_gap(raw, slots, gaps, "generated_metadata", (*path, "metadata"),
                     "Provide the source test in the branch exit's if field.")
        actions = getattr(fact, "source_actions", [])
        if fact.source is None:
            _add_gap(raw, slots, gaps, "source_required", (*path, "source"),
                     "An authored action or exit needs its exact frozen source location.")
        else:
            try:
                span = validate_source_ref(fact.source.model_dump(), files)
            except ValueError as error:
                _add_gap(raw, slots, gaps, "source_span", (*path, "source"), str(error))
            else:
                generated = {"script_content", "_source_span", "source_span", "source_actions"}
                if generated & metadata.keys():
                    _add_gap(raw, slots, gaps, "generated_metadata", (*path, "metadata"),
                             "Source span, action metadata and exact script text are generated by the program.")
                metadata["source_span"] = span.model_dump()
                metadata["script_content"] = extract_source_lines(files[span.file], span.start_line, span.end_line)
                if actions:
                    refs = set()
                    for i, action in enumerate(actions):
                        if not _name(action.ref) or action.ref in refs:
                            _add_gap(raw, slots, gaps, "source_action_ref", (*path, "source_actions", i, "ref"),
                                     "Each local source action needs a unique reference.")
                        refs.add(action.ref)
                        try:
                            validate_source_ref(action.source.model_dump(), files)
                        except ValueError as error:
                            _add_gap(raw, slots, gaps, "source_action_span", (*path, "source_actions", i, "source"),
                                     str(error))
                    metadata["source_actions"] = [action.model_dump(mode="json", exclude_none=True) for action in actions]
                else:
                    role = ((fact.role or opcode) if isinstance(fact, Action)
                            else "branch" if isinstance(fact, (Branch, OutcomeDispatch)) else "other")
                    metadata["source_actions"] = [{"ref": getattr(fact, "ref", "exit"), "kind": opcode,
                                                   "source": span.model_dump(), "role": role}]
        inputs = [_operand(value) for value in values]
        if isinstance(fact, Branch) and fact.test is not None:
            if fact.test.input_index >= len(inputs) or len(fact.arms) != 2:
                _add_gap(raw, slots, gaps, "branch_test", (*path, "if"),
                         "An if test selects a conditions input and two arms in then/else order.")
            else:
                metadata["branch_test"] = fact.test.model_dump(mode="json", exclude_unset=True)
        input_field = "conditions" if isinstance(fact, Branch) else "values" if isinstance(fact, Return) else "inputs"
        for index, operand in enumerate(inputs):
            kind = operand["type"]
            if kind == "result" and operand["identifier"] not in known_outputs:
                _add_gap(raw, slots, gaps, "result_not_found", (*path, input_field, index),
                         "This input must name its declared result producer.")
            if kind == "context_key" and operand["identifier"] not in contexts:
                contexts.append(operand["identifier"])
        output_operands = [{"type": "result", "identifier": value} for value in outputs]
        return {"instruction_ref": ref, "opcode": opcode, "inputs": inputs,
            "outputs": output_operands, "constraints": fact.constraints, "metadata": metadata}

    for bi, block in enumerate(facts.blocks):
        path = ("blocks", bi)
        layout = block_layout.get(block.ref, {})
        continuation = layout.get("continuation")
        physical_index = len(blocks)
        if block_layout:
            locators["block", physical_index] = (*path, "operations")
        if not _name(block.ref) or known_blocks[block.ref] != 1:
            _add_gap(raw, slots, gaps, "ambiguous_block", (*path, "ref"),
                     "Block references must be unique and nonempty without surrounding space.", editable=False)
        refs = Counter(op.ref for op in block.operations)
        operations = []
        local_definitions = {output: index for index, op in enumerate(block.operations) for output in op.outputs
                             if known_outputs[output] == 1}
        for oi, op in enumerate(block.operations):
            op_path = (*path, "operations", oi)
            ref = instruction_ref(block.ref, op.ref)
            if not _name(op.ref) or refs[op.ref] != 1:
                _add_gap(raw, slots, gaps, "ambiguous_action", (*op_path, "ref"),
                         "Action references must be unique within the block.", editable=False)
            if op.opcode.strip() in {"dispatch", "return"}:
                _add_gap(raw, slots, gaps, "generated_exit", (*op_path, "opcode"),
                         "Describe exits only in the exit fact. The program emits its terminator.")
            for index, output in enumerate(op.outputs):
                if not _name(output) or known_outputs[output] != 1:
                    _add_gap(raw, slots, gaps, "ambiguous_result", (*op_path, "outputs", index),
                             "Each result reference must have one producer and no surrounding space.", editable=False)
            for index, value in enumerate(op.inputs):
                if isinstance(value, ResultValue) and local_definitions.get(value.result, -1) >= oi:
                    _add_gap(raw, slots, gaps, "result_read_before_definition", (*op_path, "inputs", index),
                             "This input refers to an action result at or after its own use in the same block.")
                if isinstance(value, ContextValue) and not (block.source_kind == "context" and oi == 0):
                    _add_gap(raw, slots, gaps, "context_acquisition_only", (*op_path, "inputs", index),
                             "A raw context key belongs to its context acquisition, not an ordinary use.")
            operations.append(instruction(ref, op.opcode, op.inputs, op.outputs, op, op_path))
            if continuation and oi > 0:
                locators[physical_index + 1, oi - 1] = op_path
            else:
                locators[physical_index, oi] = op_path
        exit, exit_path = block.exit, (*path, "exit")
        exit_block = continuation or block.ref
        if isinstance(exit, Jump):
            add_edge(exit_block, exit.target, None, (*exit_path, "target"))
        elif isinstance(exit, OutcomeDispatch):
            if not block.operations or block.operations[-1].ref != exit.producer:
                _add_gap(raw, slots, gaps, "outcome_producer", (*exit_path, "producer"),
                         "Identify the immediately preceding protected operation in this block.")
            else:
                for index, operand in enumerate(exit.inputs):
                    if operand.result not in block.operations[-1].outputs:
                        _add_gap(raw, slots, gaps, "outcome_operand", (*exit_path, "inputs", index),
                                 "Preserve only actual result ports of the protected operation at its outcome exit.")
            if exit.on_return == exit.on_throw:
                _add_gap(raw, slots, gaps, "outcome_targets", (*exit_path, "on_throw"),
                         "Normal and exceptional continuations must be distinct blocks.")
            for disposition in ("return", "throw"):
                key = "on_" + disposition
                target = getattr(exit, key)
                add_edge(exit_block, target, disposition, (*exit_path, key))
        elif isinstance(exit, Branch):
            if len(exit.arms) > 2:
                _add_gap(raw, slots, gaps, "binary_dispatch", (*exit_path, "arms"),
                         "The authored branch must name at most two outgoing arms.")
            for ai, arm in enumerate(exit.arms):
                if arm.condition is None:
                    _add_gap(raw, slots, gaps, "guarded_arm", (*exit_path, "arms", ai, "condition"),
                             "Supply the actual condition for this guarded arm.")
            for ai, arm in enumerate(exit.arms):
                add_edge(exit_block, arm.target, arm.condition, (*exit_path, "arms", ai, "target"))
        values = (exit.values if isinstance(exit, Return) else exit.conditions if isinstance(exit, Branch)
                  else exit.inputs if isinstance(exit, OutcomeDispatch) else [])
        for vi, value in enumerate(values):
            if isinstance(value, ContextValue):
                _add_gap(raw, slots, gaps, "context_acquisition_only",
                         (*exit_path, "values" if isinstance(exit, Return) else "conditions", vi),
                         "The exit must refer to the acquired result, not a raw context key.")
        operations.append(instruction(instruction_ref(block.ref), "return" if isinstance(exit, Return) else "dispatch",
            values, [], exit, exit_path))
        if isinstance(exit, OutcomeDispatch):
            operations[-1]["metadata"]["outcome_dispatch"] = {
                "producer": instruction_ref(block.ref, exit.producer), "on_return": exit.on_return, "on_throw": exit.on_throw}
        kind = None if block.source_kind == "normal" or layout.get("kind") == "control" else block.source_kind
        if continuation:
            # This instruction only connects the two physical blocks. It has no
            # source action, value operand, read, write or branch condition.
            bridge = {"instruction_ref": json_pointer("blocks", block.ref, "continuation"),
                      "opcode": "dispatch", "inputs": [], "outputs": [], "constraints": [], "metadata": {}}
            blocks.append({"block_ref": block.ref, "block_name": block.name or block.ref,
                           "data_source_kind": kind, "instructions": [operations[0], bridge], "constraints": []})
            edges.append({"source_block_ref": block.ref, "target_block_ref": continuation, "condition_text": None})
            blocks.append({"block_ref": continuation, "block_name": continuation, "data_source_kind": None,
                           "instructions": operations[1:], "constraints": []})
            locators[physical_index + 1, len(operations) - 2] = exit_path
            locators["block", physical_index + 1] = (*path, "operations")
            continue
        locators[physical_index, len(operations) - 1] = exit_path
        if kind is not None:
            if len(block.operations) != 1:
                _add_gap(raw, slots, gaps, "acquisition_shape", (*path, "operations"),
                         "A source block needs exactly one acquisition before its exit.")
            elif not block.operations[0].outputs:
                _add_gap(raw, slots, gaps, "acquisition_output", (*path, "operations", 0, "outputs"),
                         "This source acquisition needs a result output.")
        if kind == "context" and len(block.operations) == 1 and (not block.operations[0].inputs
                or any(not isinstance(value, ContextValue) for value in block.operations[0].inputs)):
            _add_gap(raw, slots, gaps, "context_acquisition_inputs", (*path, "operations", 0, "inputs"),
                     "Context acquisition needs its actual context keys.")
        if kind == "external" and (not operations[0]["inputs"] or not any(
                item["type"] in {"result", "external_resource"} for item in operations[0]["inputs"])):
            _add_gap(raw, slots, gaps, "external_acquisition_inputs",
                     (*path, "operations", 0, "inputs") if len(operations) > 1 else (*path, "operations"),
                     "External acquisition needs an actual resource or prior result input.")
        blocks.append({"block_ref": block.ref, "block_name": block.name or block.ref,
            "data_source_kind": kind, "instructions": operations, "constraints": block.constraints})

    locators.update({("edge", i): edge_paths[id(edge)] for i, edge in enumerate(edges) if id(edge) in edge_paths})
    return {"entry_block_ref": facts.entry, "blocks": blocks, "edges": edges,
            "constraints": facts.constraints, "declared_context_keys": contexts}, locators


def _compile_gap_path(row, locators):
    parts = tuple(int(value) if value.isdecimal() else value for value in re.findall(r"[^.\[\]]+", row.path))
    if parts and parts[0] == "blocks" and len(parts) >= 4 and parts[2] == "instructions":
        path = locators.get((parts[1], parts[3]))
        if path is not None:
            suffix = parts[4:]
            if suffix and suffix[0] == "inputs" and path[-1] == "exit":
                # The precise selector depends on whether the exit is guarded or returns.
                return path
            return (*path, *suffix)
    if parts == ("entry_block_ref",):
        return ("entry",)
    if len(parts) >= 2 and parts[0] == "edges":
        return locators.get(("edge", parts[1]))
    if len(parts) == 2 and parts[0] == "blocks":
        return locators.get(("block", parts[1]))
    return None


def assemble_graph_facts(value, *, files, canonical_ids=None,
                         require_local_definitions=False, defer_calls=False, compact=True):
    """Keep edits and receipts in authored coordinates, expand only the executable graph."""
    if isinstance(value, dict) and "instructions" in value:
        from skillflow.cfg.construction.ordered import ordered_facts
        value = ordered_facts(value, files)
    options = dict(files=files, canonical_ids=canonical_ids)
    if isinstance(value, dict) and isinstance(value.get("blocks"), list):
        from skillflow.cfg.instantiation.expansion import (
            declares_functions, expand_definitions, source_diagnostics,
        )
        if require_local_definitions or declares_functions(value):
            raw, slots, gaps = deepcopy(value), {}, []
            _check_authored_roles(raw, slots, gaps)
            if _validate_facts(raw, slots, gaps) is not None and not gaps:
                execution, origins = expand_definitions(raw, files, slots, gaps,
                                                        compact=compact, defer_calls=defer_calls)
                if not gaps:
                    compiled = _assemble(execution, explicit=True, **options)
                    if not origins:
                        return replace(compiled, require_local_definitions=True)
                    if compiled.gaps:
                        source_diagnostics(compiled, raw, origins, slots, gaps)
                    return replace(compiled, facts=raw, slots=slots, gaps=gaps,
                                   require_local_definitions=True, defer_calls=defer_calls)
            return GraphAssembly(raw, None, None, slots, gaps, deepcopy(canonical_ids or {}),
                                 source_digest(files), require_local_definitions=True, defer_calls=defer_calls)
    return _assemble(value, explicit=False, **options)


def _assemble(value, *, files, canonical_ids, explicit):
    """Lower complete facts and revalidate the entire CFG without synthesizing semantics."""
    sha = source_digest(files)
    if not isinstance(value, dict):
        raise ValueError("Graph facts require a JSON object")
    canonical_sha256(value)
    raw, slots, gaps = deepcopy(value), {}, []
    prior = deepcopy(canonical_ids or {})
    _check_authored_roles(raw, slots, gaps)
    facts = _validate_facts(raw, slots, gaps)
    if facts is None:
        return GraphAssembly(raw, None, None, slots, gaps, prior, sha)
    snapshots = {}
    from skillflow.cfg.construction.calls import bind_source_calls
    bind_source_calls(raw, files)
    if not gaps:
        from skillflow.cfg.instantiation.continuations import specialize_call_continuations
        for caller, entry in specialize_call_continuations(raw, files):
            bi = next(i for i, block in enumerate(raw["blocks"]) if block["ref"] == entry)
            _add_gap(raw, slots, gaps, "call_return_binding", ("blocks", bi, "operations", 0, "metadata"),
                     "Represent the inlined call and independent entry with separate callee blocks. "
                     "Each normal value must reach its own consumer and each exception its own handler or exit.")
            gaps[-1]["call_site"] = caller
        if not gaps:
            from skillflow.cfg.instantiation.activations import connect_local_calls
            from skillflow.cfg.instantiation.collections import connect_collection_updates
            if not explicit:
                connect_local_calls(raw, files)
            connect_collection_updates(raw, files)
            from skillflow.cfg.construction.python_handlers import split_handler_admission
            for target, path, message in split_handler_admission(raw, files):
                bi = next(i for i, b in enumerate(raw["blocks"]) if b["ref"] == target)
                _add_gap(raw, slots, gaps, "python_handler_admission", ("blocks", bi, *path), message)
            from skillflow.cfg.construction.python_arguments import explicit_argument_ports
            for bi, message in explicit_argument_ports(raw, files, snapshots):
                _add_gap(raw, slots, gaps, "python_argument_presence", ("blocks", bi, "exit"), message)
    facts = Facts.model_validate(raw)
    layout = _acquisition_layout(facts)
    options = {"block_layout": layout}
    from skillflow.cfg.construction.outcome_branches import needs_outcome_targets
    blocks_by_ref = {block.ref: block for block in facts.blocks}
    for bi, block in enumerate(facts.blocks):
        if needs_outcome_targets(block, files, blocks_by_ref):
            _add_gap(raw, slots, gaps, "outcome_targets_required", ("blocks", bi, "exit"),
                     "The two successor roles are unresolved. This straight-line operation supplies multiple "
                     "alternative result ports and has no data test here. Assign the source-backed return and throw targets.")
            if slot_id := gaps[-1].get("slot_id"):
                slots[slot_id].update(kind="outcome_targets", producer=block.operations[-1].ref,
                                      targets=[arm.target for arm in block.exit.arms])
    candidate, locators = _lower(facts, raw, files=files, slots=slots, gaps=gaps, block_layout=layout)
    from skillflow.cfg.construction.entries import occurrence_conflicts, signature_obligations
    draft = facts.model_dump(mode="json", exclude_none=True, by_alias=True)
    for bi, oi, scope, sites, spans, detail in occurrence_conflicts(draft, files):
        owners = signature_obligations(draft["blocks"], bi, oi, scope, sites, files)
        path = ("blocks", bi, "operations", oi, "inputs")
        _add_gap(raw, slots, gaps, "acquisition_occurrence", path, detail)
        gaps[-1].update(block_indices=scope, acquisition_block=bi, action_index=oi,
                        source_sites=owners or spans)
    for bi, block in enumerate(raw["blocks"]):
        for oi, op in enumerate(block["operations"]):
            if {"optional_context_inputs", "python_argument_defaults", "python_argument_snapshot", "python_raised_class"} & op.get("metadata", {}).keys() and op.get("source") is not None:
                _add_gap(raw, slots, gaps, "generated_metadata", ("blocks", bi, "operations", oi, "metadata"),
                         "Optional inputs, Python defaults and raised classes are derived from the physical source.")
    if not gaps:
        from skillflow.cfg.construction.call_region import call_sites
        by_ref = {b["ref"]: i for i, b in enumerate(raw["blocks"])}
        for site in call_sites(raw, files):
            if site["errors"]:
                bi = by_ref[site["caller"]]
                path = ("blocks", bi, "operations", len(raw["blocks"][bi]["operations"]) - 1, "inputs")
                if site["formal_error"]:
                    path = ("blocks", by_ref[site["formals"]], "operations", 0)
                    path += (("metadata", "predecessor_bindings", site["caller"]) if site["formal_error"] == "row"
                             else ("inputs",))
                _add_gap(raw, slots, gaps, "call_return_binding", path, " ".join(site["errors"]))
                gaps[-1]["call_site"] = site["caller"]
    if gaps:
        return GraphAssembly(raw, None, None, slots, gaps, prior, sha, **options)
    from skillflow.cfg.construction.entries import qualify_occurrence_keys
    from skillflow.cfg.construction.python_handlers import qualify_raised_classes
    qualify_occurrence_keys(candidate, files, snapshots=snapshots)
    qualify_raised_classes(candidate, files)
    try:
        parsed = IRAnalysisCandidate.model_validate(candidate)
    except ValidationError as error:
        for row in error.errors():
            path = tuple(row["loc"])
            if len(path) >= 4 and path[0] == "blocks" and path[2] == "instructions":
                locator = locators.get((path[1], path[3]))
                if locator is not None:
                    _add_gap(raw, slots, gaps, row["type"], locator, row["msg"])
                    continue
            _add_gap(raw, slots, gaps, row["type"], (), row["msg"], editable=False)
        return GraphAssembly(raw, None, None, slots, gaps, prior, sha, **options)
    ids = allocate_candidate_ids(parsed, canonical_ids)
    compiled = compile_candidate(parsed, canonical_ids=ids)
    for row in compiled.diagnostics:
        path = _compile_gap_path(row, locators)
        _add_gap(raw, slots, gaps, row.code, path or (), row.message, editable=path is not None)
        if path is None:
            gaps[-1]["compiler_path"] = row.path
    cfg = None
    if compiled.ok and not gaps:
        cfg = json.loads(compiled.cfg.to_json())
        ControlFlowGraph.model_validate(cfg).validate_integrity()
    return GraphAssembly(raw, candidate, cfg, slots, gaps, ids, sha, **options)

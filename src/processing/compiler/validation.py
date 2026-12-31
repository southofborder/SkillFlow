"""Check actual lexical scope, guards, outcomes and transfer use."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from skillflow.common.source.evidence import json_pointer
from skillflow.common.validation import StructuralValidationError, structural_error, validation_at
from skillflow.processing.compiler.order import _dependencies, _local_names, validate_precedence
from skillflow.processing.units.compatibility import (
    validate_event_operations, validate_operation_boundary,
)
from skillflow.processing.units.evidence import SourceEvidence
from skillflow.processing.units.operations import (
    BranchOp, BuildOp, ComputeOp, DeliverOp, FieldValue, ForEachSpec, MergeOp, PlaceholderOp,
    ProcessingSpec, RawIRTransferSpec, UpdateFieldsOp, WriteOp, flatten_raw_spec,
    iter_scoped_events,
)
from skillflow.processing.units.values import AlternativesRef, InputRef, LiteralRef, LocalRef, ValueRef
from skillflow.processing.units.uses import selection_guards


def _validate_ref(ref: ValueRef, instruction: dict, definitions: dict[str, int], position: int, *, uncertain: bool, inside_alternatives: bool = False) -> None:
    if isinstance(ref, InputRef):
        if ref.index >= len(instruction.get("inputs", [])):
            raise structural_error("validate_ref", "", f"input reference out of range: {instruction['id']}/{ref.index}",
                                   current=ref.model_dump(mode="json"),
                                   allowed_input_indexes=[index for index, value in enumerate(instruction.get("inputs", []))
                                                          if value["type"] != "external_resource"])
        if instruction["inputs"][ref.index]["type"] == "external_resource":
            raise structural_error("validate_ref", "", "resource identity is not a data payload; use an evidenced literal or read")
    elif isinstance(ref, LocalRef):
        if ref.name == "__raised__":
            raise structural_error("validate_ref", "", "__raised__ is reserved solely for an outcome raise")
        if ref.name not in definitions:
            raise structural_error("validate_ref", "", f"undefined local reference: {instruction['id']}/{ref.name}",
                                   current=ref.model_dump(mode="json"),
                                   available_locals=sorted(name for name, at in definitions.items() if at < position))
        if definitions[ref.name] >= position and not (uncertain and inside_alternatives):
            raise structural_error("validate_ref", "", f"local reference precedes definition: {instruction['id']}/{ref.name}")
    elif isinstance(ref, AlternativesRef):
        if ref.guard is not None:
            _validate_ref(ref.guard.reference, instruction, definitions, position, uncertain=False)
        for item in ref.items:
            _validate_ref(item, instruction, definitions, position, uncertain=uncertain, inside_alternatives=True)
        if uncertain and not any(not _local_names(item) or all(definitions[name] < position for name in _local_names(item)) for item in ref.items):
            raise structural_error("validate_ref", "", "uncertain alternatives must preserve an already available candidate")


def _validate_fields(fields: list[FieldValue], *, container: str | None = None) -> None:
    paths = [tuple(item.path) for item in fields]
    if len(paths) != len(set(paths)):
        raise structural_error("validate_fields", "", "duplicate field path")
    for left in paths:
        for right in paths:
            if left != right and len(left) < len(right) and right[:len(left)] == left:
                raise structural_error("validate_fields", "", "overlapping field paths require separate ordered operations")
        if container == "object" and not isinstance(left[0], str):
            raise structural_error("validate_fields", "", "object construction requires field-name root paths")
        if container == "list" and type(left[0]) is not int:
            raise structural_error("validate_fields", "", "list construction requires index root paths")
    if container is not None:
        children: dict[tuple, set] = {}
        for path in paths:
            for depth, member in enumerate(path):
                children.setdefault(path[:depth], set()).add(member)
        for members in children.values():
            indexes = {member for member in members if type(member) is int}
            if indexes and len(indexes) != len(members):
                raise structural_error("validate_fields", "", "construction cannot mix object fields and list indexes at one path")
            if indexes and indexes != set(range(len(indexes))):
                raise structural_error("validate_fields", "", "complete list construction requires consecutive indexes starting at zero")


def _raw_event_paths(raw_spec):
    """Map temporary flattened coordinates back to actual raw JSON paths."""
    paths, outer = {}, 0
    for index, event in enumerate(raw_spec.events):
        if isinstance(event, ProcessingSpec):
            for child in range(len(event.events)):
                paths[f"/events/{outer}"] = f"/events/{index}/events/{child}"
                outer += 1
        else:
            paths[f"/events/{outer}"] = f"/events/{index}"
            body = 0
            for segment_index, segment in enumerate(event.body):
                for child in range(len(segment.events)):
                    paths[f"/events/{outer}/body/{body}"] = f"/events/{index}/body/{segment_index}/events/{child}"
                    body += 1
            outer += 1
    return paths


def _outcome_errors(spec, instruction, definitions, count):
    diagnostics = []
    def error(path, message):
        diagnostics.extend(structural_error("outcome_binding", path, message).diagnostics)
    if not spec.outcome_bindings:
        return diagnostics
    if spec.order != "fixed" or len(spec.outcome_bindings) != 1:
        error("/outcome_bindings", "one final top-level protected group requires fixed order")
    local_cases = {}
    for _, _, event in iter_scoped_events(spec):
        for operation in event.atomic_ops:
            name = getattr(operation, "output", None)
            if name is not None:
                local_cases[name] = event.case.id if event.case else None
    for index, binding in enumerate(spec.outcome_bindings):
        path = f"/outcome_bindings/{index}"
        events = [(e, b, event) for e, b, event in iter_scoped_events(spec)
                  if event.case is not None and event.case.group == binding.group]
        labels = {event.case.id: event.case for _, _, event in events}
        case_locals = {name: owner for name, owner in local_cases.items() if owner in labels}
        normal = {case.case_id for case in binding.cases if case.disposition == "return"}
        for bi, ordinary in enumerate(spec.output_bindings):
            names = _local_names(ordinary.value) & case_locals.keys()
            if names and not (instruction.get("metadata", {}).get("protected_action") and len(normal) == 1
                              and all(case_locals[name] in normal for name in names)):
                error(f"/output_bindings/{bi}/value", "case-only locals of a protected outcome require its conditional output ports")
        for _, _, event in iter_scoped_events(spec):
            owner = event.case.id if event.case is not None else None
            for oi, operation in enumerate(event.atomic_ops):
                if any(case_locals.get(name, owner) != owner
                       for ref in _dependencies(operation) for name in _local_names(ref)):
                    error(path, "a protected case cannot consume another case's local value")
        if (not events or any(b is not None for _, b, _ in events)
                or max(e for e, _, _ in events) != len(spec.events) - 1
                or any(getattr(event, "case", None) is None or event.case.group != binding.group
                       for event in spec.events[min((e for e, _, _ in events), default=0):])):
            error(path, "protected outcomes must own one contiguous final top-level case group")
        if set(labels) != {case.case_id for case in binding.cases}:
            error(path + "/cases", "outcome cases must cover exactly their actual case group")
        for ci, case in enumerate(binding.cases):
            cp = path + f"/cases/{ci}"
            if case.case_id in labels and labels[case.case_id].disposition != case.disposition:
                error(cp, "outcome disposition differs from its actual case label")
            if case.value is None:
                continue
            names = _local_names(case.value)
            intrinsic = isinstance(case.value, LocalRef) and case.value.name == "__raised__"
            if intrinsic and case.disposition == "throw":
                continue
            if "__raised__" in names:
                error(cp + "/value", "__raised__ is allowed only as the complete value of an outcome raise")
                continue
            if any(local_cases.get(name) not in (None, case.case_id) for name in names):
                error(cp + "/value", "an outcome cannot export another case's local value")
                continue
            try:
                with validation_at(cp + "/value"):
                    _validate_ref(case.value, instruction, definitions, count, uncertain=False)
            except StructuralValidationError as exc:
                diagnostics.extend(exc.diagnostics)
    return diagnostics


def validate_specs(cfg: dict[str, Any], annotation: Any) -> None:
    """Validate independent IRs together; retain prerequisite scope failures."""
    if isinstance(annotation, dict):
        from skillflow.processing.contracts.profiles import AnnotationPayload
        annotation = AnnotationPayload.model_validate(annotation)
    locations, specs = annotation.locations, annotation.ir_semantics
    instructions = {item["id"]: item for block in cfg["blocks"].values() for item in block["instructions"]}
    blocks = {ir["id"]: name for name, block in cfg["blocks"].items() for ir in block["instructions"]}
    predecessors, successors = {}, {}
    for edge in cfg.get("edges", []):
        source, target = edge["source_block_id"], edge["target_block_id"]
        predecessors.setdefault(target, set()).add(source)
        successors.setdefault(source, set()).add(target)
    from skillflow.processing.contracts.limitations import (
        check_processing_coverage, validate_processing_gaps,
    )
    check_processing_coverage(cfg, annotation)
    validate_processing_gaps(cfg, annotation.processing_gaps, locations)
    diagnostics, identities = [], set()
    for location_id, location in locations.items():
        prefix = json_pointer("locations", location_id)
        if not location_id.strip():
            diagnostics.extend(structural_error("validate_specs", prefix, "location ID must not be blank").diagnostics)
        identity = location.kind, location.name
        if identity in identities:
            diagnostics.extend(structural_error("validate_specs", prefix, "duplicate location identity").diagnostics)
        identities.add(identity)
        for index, ref in enumerate(location.operand_refs):
            instruction = instructions.get(ref.instruction_id)
            if instruction is None or ref.index >= len(instruction.get(ref.side + "s", [])):
                diagnostics.extend(structural_error("validate_specs", prefix + f"/operand_refs/{index}",
                    "location operand reference does not exist", current=ref.model_dump(mode="json")).diagnostics)
    for ir_id, original in specs.items():
        paths = _raw_event_paths(original) if isinstance(original, RawIRTransferSpec) else {}
        try:
            spec = flatten_raw_spec(original) if paths or isinstance(original, RawIRTransferSpec) else original
            if spec.order != "fixed" and any(event.case is not None for _, _, event in iter_scoped_events(spec)):
                raise structural_error("case_order", "/order", "bounded call cases require fixed summary order")
            case_groups, label_ids, group_scopes = {}, {}, {}
            returning_guards = set()
            for e, b, event in iter_scoped_events(spec):
                for operation in event.atomic_ops:
                    returning_guards.update(guard.model_dump_json() for guard in selection_guards(operation))
                if event.case is None:
                    continue
                label = event.case
                scope = e if b is not None else None
                if label.group in group_scopes and group_scopes[label.group] != scope:
                    raise structural_error("case_scope", "/events", "one case group cannot cross member scopes")
                group_scopes[label.group] = scope
                if label.id in label_ids and label_ids[label.id] != label:
                    raise structural_error("case_identity", "/events", "one case identity must keep its condition and disposition")
                label_ids[label.id] = label
                case_groups.setdefault(label.group, set()).add(label.disposition)
            protected = {binding.group for binding in spec.outcome_bindings}
            if any("return" not in dispositions for group, dispositions in case_groups.items() if group not in protected):
                raise structural_error("case_result", "/events", "bounded call cases require at least one return candidate")
            returning_guards.update(label.guard.model_dump_json() for label in label_ids.values()
                                    if label.guard is not None and label.disposition == "return")
            for path, ref in _located_refs(spec):
                for subpath, guard in _guarded_choices(ref, path):
                    if guard.model_dump_json() not in returning_guards:
                        raise structural_error("selector_evidence", subpath,
                            "A guarded value needs a source-backed returning case or complete value selection.")
            for _, _, event in iter_scoped_events(spec):
                if not set(event.requires_completion) <= set(case_groups):
                    raise structural_error("case_completion", "/events", "normal completion references an undefined case group")
            if not isinstance(original, RawIRTransferSpec):
                validate_precedence(spec)
            instruction = instructions[ir_id]
            local_errors = []
            block_id = blocks[ir_id]
            incoming_blocks = predecessors.get(block_id, set())
            outgoing_blocks = successors.get(block_id, set())
            block_instructions = cfg["blocks"][block_id]["instructions"]
            defaults = instruction.get("metadata", {}).get("python_argument_defaults", [])
            for row in defaults:
                if not any(binding.output_index == row["output_index"] and isinstance(binding.value, InputRef)
                           and binding.value.index == row["input_index"] for binding in spec.output_bindings):
                    local_errors.extend(structural_error("python_parameter_default", "/output_bindings",
                        "A Python default binds the matching immutable invocation argument.").diagnostics)
            if block_instructions and block_instructions[0]["opcode"] == "python_handler_merge":
                from skillflow.common.source.python_exceptions import validate_handler_record
                reason = validate_handler_record(cfg, block_id, ir_id, spec, specs)
                if reason:
                    local_errors.extend(structural_error("python_handler_admission", "/events", reason).diagnostics)
            dispatch = block_instructions[-1].get("metadata", {}).get("outcome_dispatch")
            if instruction.get("metadata", {}).get("python_raised_class") and spec.outcome_bindings:
                if any(case.disposition != "throw" or (group.exception_index is not None and
                        (not isinstance(case.value, LocalRef) or case.value.name != "__raised__"))
                       for group in spec.outcome_bindings for case in group.cases):
                    local_errors.extend(structural_error("python_raise_outcome", "/outcome_bindings",
                        "An exact source raise throws this invocation's new exception.").diagnostics)
            routed_producer = dispatch is not None and len(block_instructions) >= 2 and block_instructions[-2]["id"] == ir_id
            if dispatch is not None and block_instructions[-1]["id"] == ir_id:
                if spec.events:
                    local_errors.extend(structural_error("outcome_dispatch", "/events",
                        "A typed outcome dispatch uses its producer case; its terminator has no operations.").diagnostics)
            if routed_producer and not spec.outcome_bindings:
                local_errors.extend(structural_error("outcome_dispatch", "/outcome_bindings",
                    "The producer of an outcome dispatch requires its protected return/throw case group.").diagnostics)
            for e, b, event in iter_scoped_events(spec):
                event_path = f"/events/{e}" + (f"/body/{b}" if b is not None else "")
                try:
                    with validation_at(event_path):
                        if event.atomic_ops or event.case is None or event.effect is not None:
                            validate_event_operations(event.effect, [operation.op for operation in event.atomic_ops])
                except StructuralValidationError as error:
                    local_errors.extend(error.diagnostics)
                for index, operation in enumerate(event.atomic_ops):
                    path = event_path + f"/atomic_ops/{index}"
                    if isinstance(operation, MergeOp) and not {item.predecessor for item in operation.incoming} <= incoming_blocks:
                        local_errors.extend(structural_error("merge_predecessor", path + "/incoming",
                            "merge predecessor must be an actual incoming CFG block").diagnostics)
                    if isinstance(operation, BranchOp):
                        if (operation.selector and operation.selector.tests[0].kind == "python_exception"
                                and block_instructions[0]["opcode"] != "python_handler_merge"):
                            local_errors.extend(structural_error("python_handler_admission", path + "/selector",
                                "Python exception matching requires the actual thrown version at a handler admission block.").diagnostics)
                        if operation.selector is not None and not any(isinstance(item, SourceEvidence) for item in operation.evidences):
                            local_errors.extend(structural_error("selector_evidence", path + "/evidences",
                                "A typed field discriminator requires a physical source span for the test.").diagnostics)
                        if {operation.true_target, operation.false_target} != outgoing_blocks:
                            local_errors.extend(structural_error("branch_targets", path,
                                "typed branch targets must cover exactly the outgoing CFG successors").diagnostics)
                        if cfg["blocks"][block_id]["instructions"][-1]["id"] != ir_id:
                            local_errors.extend(structural_error("branch_position", path,
                                "typed branch belongs to the block terminator").diagnostics)
            bindings = [item.output_index for item in spec.output_bindings]
            for outcome in spec.outcome_bindings:
                if outcome.completion_index is None and not routed_producer:
                    local_errors.extend(structural_error("outcome_dispatch", "/outcome_bindings",
                        "A protected group without a completion port requires its typed CFG outcome dispatch.").diagnostics)
                bindings.extend(slot for slot in (outcome.completion_index, outcome.return_index, outcome.exception_index)
                                if slot is not None)
            if sorted(bindings) != list(range(len(instruction.get("outputs", [])))):
                local_errors.extend(structural_error("validate_specs", "/output_bindings",
                    "output bindings must cover each actual output exactly once: " + ir_id,
                    current=bindings, allowed=list(range(len(instruction.get("outputs", []))))).diagnostics)
            try:
                definitions, count = _validate_scope(spec.events, instruction, locations,
                                                    uncertain=spec.order == "partial")
            except StructuralValidationError as error:
                local_errors.extend(error.diagnostics)
            else:
                local_errors.extend(_outcome_errors(spec, instruction, definitions, count))
                for index, binding in enumerate(spec.output_bindings):
                    try:
                        with validation_at(f"/output_bindings/{index}/value"):
                            _validate_ref(binding.value, instruction, definitions, count, uncertain=False)
                    except StructuralValidationError as error:
                        local_errors.extend(error.diagnostics)
                from skillflow.processing.units.uses import request_pairs
                try:
                    request_pairs(spec)
                except StructuralValidationError as error:
                    local_errors.extend(error.diagnostics)
            if local_errors:
                raise StructuralValidationError(local_errors)
        except StructuralValidationError as error:
            for row in error.diagnostics:
                path = row["path"]
                for old in sorted(paths, key=len, reverse=True):
                    if path == old or path.startswith(old + "/"):
                        path = paths[old] + path[len(old):]
                        break
                diagnostics.append({**row, "path": json_pointer("ir_semantics", ir_id) + path})
    if diagnostics:
        raise StructuralValidationError(diagnostics)
    if hasattr(annotation, "sink_boundaries"):
        from skillflow.processing.contracts.boundaries import derive_sink_boundaries
        if annotation.sink_boundaries != derive_sink_boundaries(locations, specs):
            raise structural_error("validate_specs", "/sink_boundaries", "sink boundaries must match the deterministic compiled derivation")


def _located_refs(value, path=""):
    """Locations of existing ValueRefs, excluding literal contents/evidence."""
    if isinstance(value, (InputRef, LocalRef, LiteralRef, AlternativesRef)):
        yield path, value
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _located_refs(child, path + f"/{index}")
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            if name not in {"evidences", "demands", "expression"}:
                yield from _located_refs(getattr(value, name), path + "/" + name)


def _guarded_choices(value, path):
    if isinstance(value, AlternativesRef):
        if value.guard is not None:
            yield path + "/guard", value.guard
            yield from _guarded_choices(value.guard.reference, path + "/guard/operand")
        for i, item in enumerate(value.items):
            yield from _guarded_choices(item, path + f"/items/{i}")


def _validate_scope(events, instruction, locations, *, uncertain, external=None,
                    in_foreach=False, path_prefix="/events"):
    definitions, positions, diagnostics = dict(external or {}), [], []
    group_entries = {}
    count = 0
    for event_index, event in enumerate(events):
        event_path = path_prefix + f"/{event_index}"
        if isinstance(event, ForEachSpec):
            if in_foreach:
                diagnostics.extend(structural_error("validate_scope", event_path, "nested for_each is not supported").diagnostics)
            positions.append((count, event, None, event_path))
            if event.output is not None:
                if event.output in definitions:
                    diagnostics.extend(structural_error("validate_scope", event_path + "/output",
                        "duplicate for_each output local: " + event.output).diagnostics)
                definitions[event.output] = count
            count += 1
        else:
            if event.case and event.case.guard:
                guard = event.case.guard
                entry = group_entries.setdefault(event.case.group, count)
                try:
                    with validation_at(event_path + "/case/guard/" + ("operand" if guard.operand else "input_index")):
                        _validate_ref(guard.reference, instruction, definitions, entry, uncertain=False)
                        if isinstance(guard.reference, InputRef) and instruction["inputs"][guard.reference.index]["type"] == "context_key":
                            raise structural_error("case_guard_operand", "", "Select a literal or immutable result operand; acquire the version before testing mutable context.")
                except StructuralValidationError as error:
                    diagnostics.extend(error.diagnostics)
            for op_index, operation in enumerate(event.atomic_ops):
                op_path = event_path + f"/atomic_ops/{op_index}"
                positions.append((count, event, operation, op_path))
                output = getattr(operation, "output", None)
                if output is not None:
                    if output == "__raised__":
                        diagnostics.extend(structural_error("validate_scope", op_path + "/output",
                            "__raised__ is a reserved outcome raise, not an operation-defined local").diagnostics)
                    if output in definitions:
                        diagnostics.extend(structural_error("validate_scope", op_path + "/output",
                            f"duplicate local definition: {instruction['id']}/{output}").diagnostics)
                    definitions[output] = count
                count += 1
    if diagnostics:
        # Scope identities must be unambiguous before reference/dependency checks.
        raise StructuralValidationError(diagnostics)
    dependencies = {}
    def check(path, function, *args, **kwargs):
        try:
            with validation_at(path):
                return function(*args, **kwargs)
        except StructuralValidationError as error:
            diagnostics.extend(error.diagnostics)
    for position, event, operation, path in positions:
        if isinstance(event, ForEachSpec):
            before = len(diagnostics)
            check(path + "/collection", _validate_ref, event.collection, instruction, definitions, position, uncertain=False)
            if event.item in definitions:
                diagnostics.extend(structural_error("validate_scope", path + "/item", "for_each item must not shadow an outer local").diagnostics)
            if len(diagnostics) == before:
                outer = {name: -1 for name, at in definitions.items() if at < position}
                outer[event.item] = -1
                inner = check("", _validate_scope, event.body, instruction, locations, uncertain=uncertain,
                      external=outer, in_foreach=True, path_prefix=path + "/body")
                if inner is not None and event.yield_value is not None:
                    check(path + "/yield", _validate_ref, event.yield_value, instruction,
                          inner[0], inner[1], uncertain=False)
            continue
        if isinstance(operation, WriteOp) and operation.may:
            location = locations.get(operation.target)
            if (operation.mode != "replace" or location is None
                    or location.kind != "runtime_context" or location.access_scope != "task"):
                diagnostics.extend(structural_error("state_summary", path,
                    "may writes require a task-local runtime-context replace").diagnostics)
        if in_foreach and isinstance(operation, WriteOp) and not operation.may:
            diagnostics.extend(structural_error("validate_scope", path, "for_each body must not write shared state").diagnostics)
        if event.case is not None and event.case.phase == "pre_request_error" and event.effect in {"net_send", "net_receive"}:
            diagnostics.extend(structural_error("case_phase", path,
                "a pre-request failure cannot contain a network delivery or response").diagnostics)
        effect = event.effect
        location_id = getattr(operation, "location", getattr(operation, "target", None))
        if location_id is not None and location_id not in locations:
            field = "location" if hasattr(operation, "location") else "target"
            diagnostics.extend(structural_error("validate_scope", path + "/" + field,
                f"undefined location: {location_id}", current=location_id, allowed=sorted(locations)).diagnostics)
        else:
            check(path, validate_operation_boundary, operation.op, effect,
                  None if location_id is None else locations[location_id].kind,
                  dependencies=operation.dependencies if isinstance(operation, ComputeOp) else None,
                  input_count=len(operation.inputs) if isinstance(operation, DeliverOp) else None)
            if (isinstance(operation, PlaceholderOp) and operation.may_write
                    and locations[location_id].kind not in {"storage", "runtime_context"}):
                diagnostics.extend(structural_error("placeholder_state", path + "/location",
                    "a possible state write requires a storage or runtime context location").diagnostics)
        if isinstance(operation, DeliverOp) and operation.when is not None:
            if effect != "model_observe":
                diagnostics.extend(structural_error("validate_scope", path + "/when", "conditional delivery is reserved for compiled model observation").diagnostics)
            if isinstance(operation.when, LiteralRef) and type(operation.when.value) is not bool:
                diagnostics.extend(structural_error("validate_scope", path + "/when", "observation condition must be Boolean").diagnostics)
        if isinstance(operation, UpdateFieldsOp):
            check(path + "/updates", _validate_fields, operation.updates)
        if isinstance(operation, BuildOp):
            check(path + "/parts", _validate_fields, operation.parts, container=operation.container)
        refs_valid = True
        for ref_path, ref in _located_refs(operation):
            before = len(diagnostics)
            check(path + ref_path, _validate_ref, ref, instruction, definitions, position, uncertain=uncertain)
            if in_foreach and len(diagnostics) == before:
                check(path + ref_path, _reject_context_input, ref, instruction)
            refs_valid &= len(diagnostics) == before
        if refs_valid and not isinstance(operation, WriteOp):
            from skillflow.processing.units.uses import value_uses, static_condition
            for use in value_uses(operation):
                if use.role == "control" and not (isinstance(operation, BranchOp) and operation.predicate == "selector"):
                    check(path, static_condition, use.value, instruction)
        output = getattr(operation, "output", None)
        if output is not None and refs_valid:
            dependencies[output] = set().union(*(_local_names(ref) for ref in _dependencies(operation)))
    if diagnostics:
        raise StructuralValidationError(diagnostics)
    visiting, visited = set(), set()
    def visit(name):
        if name in visiting:
            raise structural_error("validate_scope", path_prefix, f"cyclic local definitions: {instruction['id']}/{name}")
        if name in visited:
            return
        visiting.add(name)
        for parent in dependencies.get(name, set()):
            visit(parent)
        visiting.remove(name)
        visited.add(name)
    for name in definitions:
        visit(name)
    return definitions, count


def _reject_context_input(ref, instruction):
    if isinstance(ref, InputRef) and instruction["inputs"][ref.index]["type"] == "context_key":
        raise structural_error("reject_context_input", "", "for_each body must not depend on mutable context_key operands")
    if isinstance(ref, AlternativesRef):
        for child in ref.items:
            _reject_context_input(child, instruction)

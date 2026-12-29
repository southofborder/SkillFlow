"""Bind a computation expression to the operands it reads."""
from __future__ import annotations

from pydantic import TypeAdapter

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.validation import structural_error
from skillflow.processing.units.paths import compiled_event_position, split_semantics_path
from skillflow.processing.units.values import LiteralRef
from skillflow.task.targets import DemandExpression, _ref_leaves, expression_refs


_EXPRESSION = TypeAdapter(DemandExpression)


def bind_operation_expressions(expressions, event_mapping):
    """Attach compiled coordinates to the existing raw expression targets."""
    pending = {(target["instruction_id"], tuple(target["operation_path"])): item
               for item in expressions if "operation_path" in (target := item["target"])}
    if not pending:
        return
    for row in event_mapping:
        if row["kind"] in {"retained", "slice"}:
            ir, raw = split_semantics_path(row["raw_path"])
            start, end = row["raw_atomic_range"]
            for index in range(start, end):
                item = pending.pop((ir, (*raw, "atomic_ops", index)), None)
                if item is not None:
                    event, body = compiled_event_position(row["compiled_path"])
                    item["operation_position"] = {"event_index": event, "op_index": index - start}
                    if body is not None:
                        item["operation_position"]["body_event_index"] = body
    if pending:
        raise ValueError("Operation expression has no compiled operation position")


def operation_expressions(annotation):
    """Check and index the exact compiled operations available to the interpreter."""
    found = {}
    targets = set()
    for index, item in enumerate(annotation.get("expressions", [])):
        position = item.get("operation_position")
        if position is None:
            # Legacy supplements and CFG control expressions have no compiled
            # operation position. Their existing use remains unchanged.
            continue
        path = f"/expressions/{index}"
        ir = item["target"]["instruction_id"]
        target = canonical_sha256(item["target"])
        event_index, op_index = position["event_index"], position["op_index"]
        body_index = position.get("body_event_index")
        key = ir, event_index, body_index, op_index
        try:
            event = annotation["ir_semantics"][ir]["events"][event_index]
            if body_index is not None:
                event = event["body"][body_index]
            operation = event["atomic_ops"][op_index]
        except (KeyError, IndexError) as error:
            raise structural_error("expression_position", path + "/operation_position",
                                   "Expression position does not identify a compiled atomic operation") from error
        kind = operation["op"]
        if kind not in {"compute", "filter_items"} or key in found or target in targets:
            raise structural_error("expression_position", path + "/operation_position",
                                   "Expression requires a unique compiled compute or filter operation")
        operands = operation["inputs"] if kind == "compute" else [operation["input"]]
        declared = {leaf for operand in operands for leaf in _leaves(operand)}
        expression = item["expression"]
        for reference in expression_refs(_EXPRESSION.validate_python(expression)):
            for leaf in _ref_leaves(reference):
                if not isinstance(leaf, LiteralRef) and canonical_sha256(leaf.model_dump(mode="json")) not in declared:
                    raise structural_error("expression_input", path + "/expression",
                                           "Expression references an input not consumed by the compiled operation")
        found[key] = expression
        targets.add(target)
    return found


def _leaves(reference):
    if reference["kind"] == "alternatives":
        return {leaf for item in reference["items"] for leaf in _leaves(item)}
    return {canonical_sha256(reference)}


def expression_slots(reference, operands, *, include_alternatives=False):
    """Bind a lexical reference by declared coordinates, independent of its Data IDs."""
    identity = canonical_sha256(reference)
    if not include_alternatives:
        return tuple(slot for slot, actual in operands.items() if canonical_sha256(actual) == identity)
    leaves = _leaves(reference)
    return tuple(slot for slot, actual in operands.items() if leaves & _leaves(actual))


def expression_path_steps(expression):
    """Count declared selector steps for the backward finite-path budget."""
    op = expression["op"]
    if op in {"ref", "literal"}:
        return 0
    if op in {"field", "present", "count", "not"}:
        return len(expression.get("path", [])) + expression_path_steps(expression["arg"])
    children = expression["args"] if op in {"and", "or"} else [expression["left"], expression["right"]]
    return sum(expression_path_steps(child) for child in children)

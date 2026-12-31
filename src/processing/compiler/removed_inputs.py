"""Project a flat annotation onto a CFG with selected operand occurrences omitted."""
from collections import defaultdict
from copy import deepcopy

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import json_pointer
from skillflow.cfg.ir.references import cfg_instructions


def _retained_slots(size, removed):
    return {old: new for new, old in enumerate(i for i in range(size) if i not in removed)}


def _move_default_goals(wire, omitted, formal_defaults):
    """A copied default still has a concrete operation input for its Task goal."""
    retained = []
    origins = wire.get("_fragment_origins")
    for index, goal in enumerate(wire.get("demands", [])):
        target = goal["target"]
        ir, slot = target.get("instruction_id"), target.get("index")
        if (target.get("side") == "input" and slot in omitted.get(ir, {})
                and (ir, slot) not in formal_defaults):
            # Only an unconditional, unique copy can stand in for a CFG goal.
            # A coincident value on a sibling operation is not a binding.
            copies = []
            spec = wire["ir_semantics"].get(ir, {})
            for s, segment in enumerate(spec.get("segments", [])):
                for j, op in enumerate(segment.get("ops", [])):
                    if op["op"] != "relate":
                        continue
                    for field in op["fields"]:
                        source = field.get("copy_from")
                        if not source or source.get("path") or field.get("path"):
                            continue
                        pos = source["input_index"]
                        if op["inputs"][pos] == {"kind": "input", "index": slot}:
                            copies.append((s, j, op, pos))
            if omitted[ir][slot]["type"] != "literal" or len(copies) != 1:
                raise ValueError(f"{ir}[{slot}]: cannot preserve the Task goal on a unique copied default")
            s, j, op, pos = copies[0]
            goals = op.setdefault("demands", [])
            pointer = json_pointer("ir_semantics", ir, "segments", s, "ops", j, "demands", len(goals))
            goals.append({**goal, "target": {"kind": "input", "index": pos}})
        else:
            pointer = json_pointer("demands", len(retained))
            retained.append(goal)
        original = json_pointer("demands", index)
        if origins is not None and pointer != original:
            origins[pointer] = origins.pop(original, {"fragment": "task-correspondence", "path": original})
    if "demands" in wire:
        wire["demands"] = retained


def _compact_relation(op, ir, omitted, defaults):
    """Drop independent operation slots, keeping operation and CFG coordinates separate."""
    removed = {i for i, ref in enumerate(op["inputs"]) if ref["kind"] == "input"
               and ref["index"] in omitted and (ir, ref["index"]) not in defaults}
    if not removed:
        return
    slots = _retained_slots(len(op["inputs"]), removed)

    def shift(row, key):
        if row[key] not in slots:
            raise ValueError(f"{ir}: removed input is used by relation {op['output']} at slot {row[key]}")
        row[key] = slots[row[key]]

    for field in op["fields"]:
        if field.get("copy_from"):
            shift(field["copy_from"], "input_index")
        for rule in (field, *field.get("needs", [])):
            for row in (*rule.get("depends", []), *rule.get("uncertain", [])):
                shift(row, "input_index")
    for goal in op.get("demands", []):
        if goal["target"]["kind"] == "input":
            shift(goal["target"], "index")
    op["inputs"] = [op["inputs"][i] for i in slots]


def _drop_arguments(op, ir, omitted):
    """Omitted arguments leave the call. Write controls follow the stored value slot."""
    field = "controls" if op["op"] == "write" else "inputs"
    start = int(field == "controls" and op.get("input") is not None)
    removed = {i for i, ref in enumerate(op.get(field, ()), start)
               if ref.get("kind") == "input" and ref["index"] in omitted}
    if not removed:
        return
    slots = _retained_slots(start + len(op[field]), removed)
    if op.get("relations"):
        from skillflow.processing.compiler.choices import _field_references
        for relation in op["relations"]:
            for ref in _field_references(relation):
                if ref["input_index"] in removed:
                    raise ValueError(f"{ir}: removed argument is used by a response relation")
                ref["input_index"] = slots[ref["input_index"]]
    if op.get("declared"):
        if any(row["input_index"] in removed and not row.get("if_present") for row in op["declared"]):
            raise ValueError(f"{ir}: removed argument is required by the interface")
        op["declared"] = [{**row, "input_index": slots[row["input_index"]]}
                          for row in op["declared"] if row["input_index"] in slots]
    contract = op.get("input_contract") or {}
    for rule in (contract, *contract.get("result_needs", [])):
        for row in rule.get("inputs", []):
            if row["input_index"] in removed and any(not r.get("if_present") for r in row["required"]):
                raise ValueError(f"{ir}: removed argument is required by the interface")
        if rule:
            rule["inputs"] = [{**row, "input_index": slots[row["input_index"]]}
                              for row in rule["inputs"] if row["input_index"] in slots]
        relation = rule.get("relation") or {}
        if relation.get("kind") == "copy":
            relation["input_index"] = slots[relation["input_index"]]
    for cap in contract.get("acquisition_projections", []):
        if cap["selection_input_index"] in removed:
            raise ValueError(f"{ir}: removed parameter controls acquisition")
        cap["selection_input_index"] = slots[cap["selection_input_index"]]
    for goal in op.get("demands", []):
        target = goal["target"]
        if target["kind"] == "input":
            if target["index"] in removed:
                raise ValueError(f"{ir}: cannot drop the target of a Task demand")
            target["index"] = slots[target["index"]]
    op[field] = [op[field][i - start] for i in slots if i >= start]


def _omit_object_members(record, instruction, removed):
    """Keep a flat, one-port-per-member constructor in sync with source omissions."""
    segments = record.get("segments", [])
    ops = segments[0].get("ops", []) if len(segments) == 1 else []
    if len(ops) != 1 or ops[0].get("op") != "build" or ops[0]["container"] != "object":
        return
    parts, ports = ops[0]["parts"], instruction["inputs"]
    if len(parts) != len(ports):
        return
    # Lowering may have inlined a literal. Require the complete positional
    # correspondence, never search for a matching value in a nested object.
    for index, (part, port) in enumerate(zip(parts, ports)):
        ref = part["value"]
        if ref == {"kind": "input", "index": index}:
            continue
        if (port["type"] != "literal" or ref.get("kind") != "literal"
                or canonical_sha256(ref["value"]) != canonical_sha256(port["literal_value"])):
            return
    ops[0]["parts"] = [part for i, part in enumerate(parts) if i not in removed]


def rewrite_wire(wire, cfg, removals, *, defaults=None):
    """Use original CFG coordinates throughout. Recompile the returned wire on the edited graph."""
    instructions = cfg_instructions(cfg)
    omitted = defaultdict(dict)
    for ir, index in removals:
        if ir not in instructions or type(index) is not int or not 0 <= index < len(instructions[ir]["inputs"]):
            raise ValueError(f"{ir}[{index}]: no such original CFG input")
        omitted[ir][index] = instructions[ir]["inputs"][index]
    if defaults is None:
        defaults = {(ir, i) for ir, args in omitted.items() for i, arg in args.items() if arg["type"] == "literal"}
    calls = {ir: instructions[ir] for ir in omitted if instructions[ir]["opcode"] == "local_arguments"
             and instructions[ir].get("metadata", {}).get("local_call")}
    formal_defaults = {}
    for ir, op in calls.items():
        for ordinal, binding in enumerate(op["metadata"]["local_call"]["defaults"]):
            index = binding["index"]
            operand = omitted[ir].get(index)
            if (operand and operand["type"] == "literal"
                    and canonical_sha256(operand["literal_value"]) == canonical_sha256(binding["value"])):
                formal_defaults[ir, index] = ordinal
    slots = {ir: _retained_slots(len(instructions[ir]["inputs"]), drop) for ir, drop in omitted.items()}
    result = deepcopy(wire)
    _move_default_goals(result, omitted, formal_defaults)

    def retained(ir, index):
        if index not in slots[ir]:
            raise ValueError(f"{ir}[{index}]: cannot preserve an explicit CFG input reference")
        return slots[ir][index]

    def visit(value, ir=None, key=None):
        if isinstance(value, list):
            return [visit(item, ir, key) for item in value]
        if not isinstance(value, dict) or value.get("kind") == "literal" or value.get("op") == "literal":
            return value
        # Top-level goals and expressions resolve their ValueRefs in the target IR.
        target = value.get("target")
        if isinstance(target, dict):
            ir = target.get("instruction_id", ir)
        ir = value.get("instruction_id", ir)
        if ir in slots:
            if value.get("op") == "relate":
                _compact_relation(value, ir, omitted[ir], defaults)
            elif value.get("op") in {"call", "deliver", "receive"}:
                _drop_arguments(value, ir, omitted[ir])
            elif value.get("op") == "write" and value.get("controls"):
                _drop_arguments(value, ir, {i for i in omitted[ir] if (ir, i) not in defaults})
            if value.get("kind") == "input" and key not in {"target", "slot"}:
                index = value["index"]
                operand = omitted[ir].get(index)
                if operand and operand["type"] == "literal" and (ir, index) in (
                        formal_defaults if ir in calls else defaults):
                    return {"kind": "literal", "value": deepcopy(operand["literal_value"])}
                return {"kind": "input", "index": retained(ir, index)}
            if key in {"guard", "selector"} and "input_index" in value:
                # A computed input and its expression can share this reference.
                value = {**value, "input_index": retained(ir, value["input_index"])}
            if value.get("side") == "input":
                if (ir, value["index"]) in formal_defaults:
                    value["side"] = "output"
                else:
                    value["index"] = retained(ir, value["index"])
            if "instruction_id" in value and value.get("path", [])[:1] == ["inputs"] and len(value["path"]) > 1:
                path = value["path"]
                if path[2:3] == ["literal_value"] and (ir, path[1]) in formal_defaults:
                    # The runtime goal follows the formal output. A Task
                    # reference to literal content follows its declaration.
                    value["path"] = ["metadata", "local_call", "defaults", formal_defaults[ir, path[1]],
                                     "value", *path[3:]]
                else:
                    path[1] = retained(ir, path[1])
        return {name: visit(child, ir, name) for name, child in value.items()}

    for ir in slots:
        if ir in result["ir_semantics"]:
            record = result["ir_semantics"][ir]
            if ir in calls:
                # Only the argument bridge changes. The callee continues to
                # consume the very same formal outputs, including for sends.
                from skillflow.processing.compiler.calls import argument_transfer
                call = {**calls[ir], "inputs": [calls[ir]["inputs"][i] for i in slots[ir]]}
                record = {k: v for k, v in record.items() if k not in {"segments", "output_bindings"}}
                record = {**argument_transfer(call), **visit(record, ir)}
            else:
                _omit_object_members(record, instructions[ir], omitted[ir])
                record = visit(record, ir)
            result["ir_semantics"][ir] = record
    for key in ("demands", "expressions", "realizations", "locations"):
        if key in result:
            result[key] = visit(result[key])
    return result

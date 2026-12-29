"""Resolve definition-scoped observations through real return sites."""
from copy import deepcopy

from skillflow.cfg.ir.references import cfg_instructions
from skillflow.common.source.evidence import json_pointer
from skillflow.common.validation import StructuralValidationError, structural_error
from skillflow.processing.assembly.records import _operation


def _purpose_slots(op):
    if op["op"] == "write":
        return int(op.get("input") is not None)
    return len(op.get("inputs", ())) if op["op"] in {"deliver", "call", "compute"} else 0


def output_sites(cfg, processing, copies):
    """Show each terminal once with its invocation coordinates. Execution decides reachability."""
    from skillflow.processing.sensitivity.entries import _operations
    from skillflow.task.correspondence.observations import result_ports
    from skillflow.task.correspondence.return_sources import ReturnSources
    instructions = cfg_instructions(cfg)
    aliases = ReturnSources(cfg, processing)
    paired = {}
    for arg, returned in result_ports(instructions).items():
        paired.setdefault(returned, []).append(list(arg))
    callers = {(*meta.get("call_path", ()), meta["source_instruction"]): ir
               for ir, row in instructions.items()
               if (meta := row.get("metadata", {})).get("local_call") and meta.get("source_instruction")}
    sites, operations, recipients = [], {}, {}
    for ir, instruction in instructions.items():
        meta = instruction.get("metadata", {})
        if ir not in copies and instruction["opcode"] == "return" and meta.get("completion") != "throw":
            for n in range(len(instruction["inputs"])):
                site = {"instruction_id": ir, "side": "input", "index": n}
                if parts := [list(x) for x in aliases.components(site)]:
                    site["components"] = parts
                if (ir, n) in paired:
                    site["same_value"] = paired[ir, n]
                sites.append(site)
        spec = processing.get("ir_semantics", {}).get(ir, {})
        for path, _, _, op in _operations(spec.get("segments", []), ("segments",)):
            location = processing.get("locations", {}).get(op.get("target"), {})
            if op["op"] == "write" and (location.get("state_only") or
                    location.get("kind") == "runtime_context" and location.get("retention") != "persistent"):
                continue
            if op["op"] in {"call", "deliver", "write"}:
                recipient, slots = op.get("location", op.get("target")), _purpose_slots(op)
                key = (copies.get(ir, ir), path, op["op"], recipient, slots)
                if key not in operations:
                    operations[key] = {"instruction_id": ir, "operation_path": list(path),
                                       "recipient": recipient, "slots": slots}
                    if recipient and op["op"] in {"call", "deliver"}:
                        recipients.setdefault(recipient, {}).setdefault(key[0], ir)
                    sites.append(operations[key])
                caller = callers.get(tuple(meta.get("call_path", ())))
                if caller:
                    operations[key].setdefault("via", []).append([caller, ir])
                elif op["op"] in {"call", "deliver"} and ir not in copies and not meta.get("call_path"):
                    operations[key]["instruction_id"] = ir
                    if recipient:
                        recipients[recipient][key[0]] = ir
    # One list per registered recipient. Its members are comparison candidates,
    # never an extension of a declaration's scope.
    for (definition, _, kind, recipient, _), site in operations.items():
        if kind in {"call", "deliver"} and len(peers := recipients.pop(recipient, {})) > 1:
            site["other_definitions"] = [ir for key, ir in peers.items() if key != definition]
    return sites


def _definition_goals(wire, cfg, universal, origins, reviews, legacy):
    """Instantiate declared duties on the compiler's exact copies, never runtime values."""
    from skillflow.cfg.instantiation.templates import definition_groups

    groups = definition_groups(cfg)

    def operands(ir, op, action):
        target = op.get("target")
        # An action on parameterized state follows the address port of this
        # invocation. Its concrete state ID and version stay on the operation.
        if action and op["op"] == "write":
            state = wire["locations"].get(target, {})
            ports = sorted((p["side"], p["index"]) for p in state.get("operand_refs", ())
                           if p["instruction_id"] == ir)
            if state.get("state_only") and ports:
                target = (state.get("kind"), state.get("access_scope"), state.get("retention"),
                          ports, op.get("mode"), op.get("controls"))
        return op["op"], op.get("location"), target, op.get("receiver"), op.get("input"), op.get("inputs")

    def matching(record, source, *, action=False):
        ir, path = record["instruction_id"], record.get("operation_path")
        template = operands(ir, _operation(wire, ir, path), action) if path is not None else None
        for other in groups.get(ir, ()):
            if other == ir or other not in wire["ir_semantics"]:
                continue
            if path is None:
                yield other, None
                continue
            try:
                op = _operation(wire, other, path)
            except StructuralValidationError as error:
                raise structural_error("definition_demand", source + "/scope",
                    "This definition has a different operation path in another invocation. Bind individual uses.",
                    instruction_id=other) from error
            if operands(other, op, action) != template:
                raise structural_error("definition_demand", source + "/scope",
                    "This definition has different operands or recipients. Bind individual uses.", instruction_id=other)
            yield other, op

    def copy_goal(goal, target, source):
        copy = {**goal, "target": target}
        if copy not in wire["demands"]:
            origins[json_pointer("demands", len(wire["demands"]))] = {
                "fragment": "task-correspondence", "path": source}
            wire["demands"].append(copy)

    for r, review, source in reviews:
        items = wire["realizations"][r]["reviewed"]
        target, prefix = review["target"], review.get("path", [])
        # Archived tasks coupled a review to unscoped goals in the same subtree.
        goals = [(i, goal) for i, goal in legacy
                 if goal["target"] == target and goal["requirement_id"] == wire["realizations"][r]["requirement_id"]
                 and goal.get("path", [])[:len(prefix)] == prefix and not goal.get("expected")]
        for other, _ in matching(review["target"], source):
            item = {**review, "scope": "instance", "target": {**review["target"], "instruction_id": other}}
            if item not in items:
                origins[json_pointer("realizations", r, "reviewed", len(items))] = {
                    "fragment": "task-correspondence", "path": source}
                items.append(item)
            for i, goal in goals:
                copy_goal(goal, item["target"], json_pointer("demands", i))
    for record, goal, source in universal:
        path = record.get("operation_path")
        for other, op in matching(record, source, action=goal["preserve"] == "action"):
            if path is None:
                copy_goal(goal, {**record, "instruction_id": other}, source)
                continue
            goals = op.setdefault("demands", [])
            if goal not in goals:
                pointer = json_pointer("ir_semantics", other, *path, "demands", len(goals))
                origins[pointer] = {"fragment": "task-correspondence", "path": source}
                goals.append(deepcopy(goal))

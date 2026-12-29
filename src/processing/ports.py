"""Static CFG operand inventory shared by source review, correction and DOE.

Signals prioritize questions, never prove omission. Build before propagation
so a blocked instruction has exactly the same source-review opportunities.
"""
from collections import Counter, defaultdict

from pydantic import TypeAdapter

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import json_pointer
from skillflow.cfg.input_removal import synthetic_inputs
from skillflow.processing.units.operations import RawAtomicOp
from skillflow.processing.units.uses import value_uses


EDGE_PROTOCOL = "skillflow-input-edge-inventory-v1"


def cfg_slots(ref):
    """Return only actual CFG references. A local or literal has no CFG slot."""
    if ref and ref.get("kind") == "input":
        return [ref["index"]]
    if ref and ref.get("kind") == "alternatives":
        return sorted({i for item in ref["items"] for i in cfg_slots(item)})
    return []


def _references(value):
    if isinstance(value, list):
        for item in value:
            yield from _references(item)
    elif isinstance(value, dict):
        if value.get("kind") == "literal":
            return
        if value.get("kind") == "input" and type(value.get("index")) is int:
            yield value["index"]
        for key, child in value.items():
            if key in {"guard", "selector"} and isinstance(child, dict) and "input_index" in child:
                yield child["input_index"]
            if key not in {"demands", "input_contract", "demand_transfer", "evidences", "sensitivity",
                           "operator_evidences", "literal_value", "source_actions", "action_bindings"}:
                yield from _references(child)


def _ops(spec):
    for i, segment in enumerate(spec.get("events", [])):
        base = ("events", i)
        if segment.get("kind") == "for_each":
            for j, nested in enumerate(segment["body"]):
                yield from _segment_ops(nested, (*base, "body", j))
        else:
            yield from _segment_ops(segment, base)


def _segment_ops(segment, path):
    for k, event in enumerate(segment.get("events", [])):
        for j, operation in enumerate(event.get("atomic_ops", [])):
            yield (*path, "events", k, "atomic_ops", j), operation


def _identity(operand):
    if operand["type"] == "literal":
        return canonical_sha256(["literal", operand.get("literal_value")])
    if operand.get("identifier") is not None:
        return canonical_sha256([operand["type"], operand["identifier"]])
    return None


def _option_candidate(operand, i, inputs, independent):
    # Ordinary nonempty call arguments are not all option candidates.
    # Include switches/default sentinels, options objects and trailing
    # arguments of multi-argument calls. An interface can add others below.
    if operand["type"] == "literal":
        if independent and len(inputs) == 2 and i == 1:
            return True
        value = operand.get("literal_value")
        if value is None or isinstance(value, (bool, dict)) or value in (0, ""):
            return True
    return len(inputs) >= 3 and i == len(inputs) - 1


def _argument_members(blocks, semantics):
    """Index actual arguments by result, excluding receivers and written data."""
    required = defaultdict(set)

    def record(arg, requirements=()):
        if arg["type"] == "result":
            required[arg["identifier"]].update(
                tuple(r["path"]) for r in requirements
                if r.get("path") and not r.get("when") and not r.get("if_present"))

    for block in blocks:
        for ir in block["instructions"]:
            call = ir.get("metadata", {}).get("local_call")
            if call:
                for i, arg in enumerate(ir["inputs"]):
                    record(arg, (r for r in call.get("requirements", ()) if r["index"] == i))
            for _, op in _ops(semantics.get(ir["id"], {})):
                if op["op"] == "deliver":
                    contract = (op.get("input_contract") or {}).get("inputs", ())
                    for slot, ref in enumerate(op["inputs"]):
                        for i in cfg_slots(ref):
                            record(ir["inputs"][i], (r for row in contract
                                   if row["input_index"] == slot for r in row["required"]))
                for ref in op.get("controls", ()):
                    for i in cfg_slots(ref):
                        record(ir["inputs"][i])
    return required


def _member_slots(ir, spec, op, members):
    # A required object may contain optional members. Only ask about an
    # explicit member operand, not the inputs of a computation producing it.
    for binding in spec.get("output_bindings", ()):
        if binding["value"] != {"kind": "local", "name": op["output"]}:
            continue
        out = ir["outputs"][binding["output_index"]]
        required = members.get(out.get("identifier"))
        if required is not None:
            for part in op["parts"]:
                if part["value"]["kind"] == "input" and tuple(part["path"]) not in required:
                    yield part["value"]["index"]


def _internal(ir):
    # A predecessor, response projection or local version assignment has no
    # individually omissible argument. Keep its ports for field analysis.
    meta = ir.get("metadata", {})
    actions = meta.get("source_actions", ())
    return (ir["opcode"] == "return" or synthetic_inputs(ir)
            or any(meta.get(k) for k in ("transfer_predecessors", "predecessor_bindings",
                                        "ordered_argument_bindings", "ordered_arguments", "local_update"))
            or len(actions) == 1 and actions[0].get("kind") == "call_result_projection")


def input_edge_inventory(cfg, raw_annotation, mapping, *, independent=False):
    raw = raw_annotation or {}
    paths = (mapping or {}).get("wire_paths", {})
    locations, goals = defaultdict(set), defaultdict(set)
    for location in raw.get("locations", {}).values():
        for ref in location.get("operand_refs", []):
            if ref.get("side") == "input":
                locations[ref["instruction_id"]].add(ref["index"])
    for goal in raw.get("demands", []):
        target = goal.get("target", {})
        if target.get("side") == "input":
            goals[target["instruction_id"], target["index"]].add(goal["requirement_id"])
    adapter = TypeAdapter(RawAtomicOp)
    edges, operations = [], []
    physical = {}
    blocks = (cfg or {}).get("blocks", {}).values()
    members = _argument_members(blocks, raw.get("ir_semantics", {})) if independent else {}
    for block in blocks:
        for instruction in block["instructions"]:
            ir, inputs = instruction["id"], instruction["inputs"]
            metadata = instruction.get("metadata", {})
            internal = independent and _internal(instruction)
            spec = raw.get("ir_semantics", {}).get(ir)
            used = set(_references(spec)) | locations[ir]
            signals = defaultdict(set)
            spread = "..." in (metadata.get("script_content") or "")
            composition = spec is None or (spread and not independent)
            for path, op in _ops(spec or {}):
                if independent:
                    for control in op.get("controls", ()):
                        for i in cfg_slots(control):
                            signals[i].add("optional")
                    if op["op"] == "build" and op["container"] == "object":
                        composition |= spread
                        for i in _member_slots(instruction, spec, op, members):
                            signals[i].add("optional")
                pointer = json_pointer("ir_semantics", ir, *path)
                refs = [cfg_slots(use.value.model_dump(mode="json"))
                        for use in value_uses(adapter.validate_python(op))]
                if not independent and any(refs):
                    operations.append({"instruction_id": ir, "raw_pointer": pointer, "wire_pointer": paths.get(pointer, pointer),
                                       "slots": refs})
                for goal in op.get("demands", []):
                    target = goal.get("target", {})
                    if target.get("kind") == "input" and target["index"] < len(refs):
                        for slot in refs[target["index"]]:
                            goals[ir, slot].add(goal["requirement_id"])
                for slot, indices in enumerate(refs):
                    for i in indices:
                        if op["op"] in {"update_fields", "merge"}:
                            signals[i].add("composition")
                        if op["op"] == "build" and any(p.get("when") for p in op["parts"]):
                            signals[i].add("optional")
                        rules = (op.get("demand_transfer") or {}).get("rules", [])
                        rows = [r for rule in rules for r in rule["inputs"] if r["input_index"] == slot]
                        if rows and len(rows) == len(rules) and all(
                                not r.get("required") and not r.get("unresolved_ranges")
                                and r.get("remainder") == "independent" for r in rows):
                            signals[i].add("unused")
                            composition = True
                        contract = op.get("input_contract") or {}
                        if any(row.get("input_index") == slot and any(
                                r.get("if_present") for r in row.get("required", []))
                               for row in contract.get("inputs", [])):
                            signals[i].add("optional")
            identities = Counter(map(_identity, inputs))
            roles = {instruction["opcode"], *(a.get("role") for a in metadata.get("source_actions", []))}
            if "local_arguments" in roles:
                roles.add("call")
            for i, operand in enumerate(inputs):
                kind, identity = operand["type"], _identity(operand)
                if identity and identities[identity] > 1:
                    signals[i].add("repeated")
                if kind in {"result", "literal"}:
                    if "value" in roles and len(inputs) > 1 and composition:
                        signals[i].add("composition")
                    # An argument may override a default even when the call
                    # itself could not be modeled. Include false, 0 and null.
                    if "call" in roles and _option_candidate(operand, i, inputs, independent):
                        signals[i].add("optional")
                    if spec is not None and i not in used and not roles.intersection(
                            {"dispatch", "return", "receive"}) and not (
                            "call" in roles and i == 0 and kind == "literal" and
                            isinstance(operand.get("literal_value"), str)):
                        signals[i].add("unused")
                if independent:
                    if internal:
                        signals[i].clear()
                    elif instruction["opcode"] == "local_arguments":
                        signals[i] = {"optional"} if i in metadata["local_call"]["optional"] else set()
                row = {"instruction_id": ir, "input_index": i, "signals": sorted(signals[i]),
                       "task_requirements": sorted(goals[ir, i])}
                # A template may be shared by unrelated source calls. Only an
                # explicit physical instruction identity unifies their edits.
                if independent and metadata.get("source_instruction"):
                    key = metadata["source_instruction"], i
                    if key in physical:
                        original = physical[key]
                        original.setdefault("instance_ids", [original["instruction_id"]]).append(ir)
                        for field in ("signals", "task_requirements"):
                            original[field] = sorted(set(original[field]).union(row[field]))
                        continue
                    row["source_instruction"] = key[0]
                    physical[key] = row
                edges.append(row)
    return {"schema_version": EDGE_PROTOCOL, "edges": edges, "operations": operations}


def candidate_edges(inventory):
    return [row for row in inventory["edges"] if row["signals"]]


def edge_key(row):
    return row["instruction_id"], row["input_index"]


def compact_edges(inventory, *, wire):
    candidates = [[i, *edge_key(row), "".join(s[0] for s in row["signals"]), row["task_requirements"]]
                  for i, row in enumerate(candidate_edges(inventory))]
    bindings = [[op["wire_pointer" if wire else "raw_pointer"], index, indices]
                for op in inventory["operations"] for index, indices in enumerate(op["slots"])
                if indices and indices != [index]]
    return {"input_edge_candidates": candidates, "operation_cfg_bindings": bindings}

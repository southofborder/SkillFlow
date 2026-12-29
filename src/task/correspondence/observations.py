"""Check an intact-content claim against directly observable structure.

The compiler can identify an object at a particular port, not infer that a
recipient needs all of it. Opaque values stay opaque until propagation.
"""
from collections import defaultdict
import re

from skillflow.common.source.evidence import json_pointer, resolve_pointer
from skillflow.common.validation import structural_error
from skillflow.cfg.ir.references import cfg_instructions, target_key


def named_values(observation):
    """Read literal Value paths only. Plain business descriptions remain prose.

    Older templates allowed a bare field with its condition inside Value.
    These are candidates only: the binding must actually select that field.
    """
    for token in re.findall(r"\bValue\(([^()]*)\)", observation or ""):
        name = token.partition(" when ")[0].strip()
        literal = name.startswith("`") and name.endswith("`")
        parts = (name[1:-1] if literal else name).split(".")
        if all(p.isidentifier() or p == "*" for p in parts):
            yield [{"kind": "each"} if p == "*" else p for p in parts], literal


def result_ports(instructions):
    """Local argument -> unique normal return of the very same SSA value in this frame."""
    returned = defaultdict(list)
    arguments = {}
    for ir, instruction in instructions.items():
        meta = instruction.get("metadata", {})
        normal = instruction["opcode"] in {"return", "local_return"} and meta.get("completion") != "throw"
        if not (normal or meta.get("local_call")):
            continue
        for slot, port in enumerate(instruction.get("inputs", ())):
            if port.get("type") != "result":
                continue
            value = tuple(meta.get("call_path", ())), port["identifier"]
            if normal:
                returned[value].append((ir, slot))
            else:
                arguments[ir, slot] = value
    return {port: returned[value][0] for port, value in arguments.items() if len(returned[value]) == 1}


def result_links(wire, cfg, origins):
    """Pair a result consumer with the return whose observations it inherits."""
    links = [(r, i, row["requirement_id"], review) for r, row in enumerate(wire["realizations"])
             for i, review in enumerate(row.get("reviewed") or ()) if review.get("content") == "result"]
    if not links:
        return
    pairs = result_ports(cfg_instructions(cfg))
    for r, i, req, review in links:
        target = review["target"]
        dest = target["instruction_id"], target.get("index")
        sources = [pairs[dest]] if dest in pairs else []
        pointer = json_pointer("realizations", r, "reviewed", i)
        origin = origins.get(pointer, {"fragment": "task-correspondence", "path": pointer})
        if sources and origin["path"] != pointer:
            # An explicit shared result adds its common observations. It
            # cannot replace the return of this invocation or prove a match.
            template = resolve_pointer(wire, origin["path"])
            port = template["target"]
            common = pairs.get((port["instruction_id"], port.get("index")))
            if template.get("scope") == "definition" and common and common not in sources:
                sources.append(common)
        yield req, review, sources, origin


def adopted_field(goal, req, target, reason):
    """A receiving use changes the owner of the goal, not the name's declaration."""
    copy = dict(goal, requirement_id=req, target=target, reason=reason)
    if goal.get("fact"):
        copy.setdefault("fact_source", goal["requirement_id"])
    return copy


def already_bound(goals, copy):
    """Compare observations on one port before sharing an executable witness."""
    return any(g.get("path", []) == copy.get("path", [])
               and all(g.get(k) == copy.get(k) for k in
                       ("requirement_id", "preserve", "expected", "fact", "fact_source", "identifies"))
               and g.get("upper_bound", False) == copy.get("upper_bound", False) for g in goals)


def bind_results(wire, cfg, origins):
    """Expand a promised result at its receiving argument, without copying its review."""
    fields = defaultdict(list)
    for goal in wire["demands"]:
        port = goal["target"]
        if port.get("side") == "input" and goal["preserve"] != "action":
            fields[port["instruction_id"], port["index"]].append(goal)
    for req, review, sources, origin in result_links(wire, cfg, origins):
        target = review["target"]
        dest = target["instruction_id"], target.get("index")
        prefix = review.get("path", [])
        applicable = [(source, g) for source in sources for g in fields[source]
                      if (not review.get("inherit") or review["inherit"] == g["requirement_id"])
                      and g.get("path", [])[:len(prefix)] == prefix]
        # A symbolic comparison is local to its own instruction. Keep the
        # unresolved part open instead of rebinding its other operand here.
        if not applicable or any(g.get("expected") is not None for _, g in applicable):
            review["remainder"] = "unresolved"
            review["reason"] += " No complete matching set of return observations at this argument."
        for source, goal in applicable:
            copy = adopted_field(goal, req, target,
                f"Same result as {source[0]}.input[{source[1]}] under {goal['requirement_id']}. "
                + review["reason"])
            if goal.get("expected") is not None or already_bound(fields[dest], copy):
                continue
            origins[json_pointer("demands", len(wire["demands"]))] = origin
            fields[dest].append(copy)
            wire["demands"].append(copy)


def retain_shared_bindings(wire, task, operations):
    """Keep a shared address as location evidence, without inventing a duty.

    A binding alone cannot specify what part of a scalar a second promise
    constrains. Preserve that binding and expose the missing relation.
    """
    seeded = {g["requirement_id"] for row in operations for g in row["demands"]}
    values = defaultdict(set)
    for goal in wire["demands"]:
        seeded.add(goal["requirement_id"])
        if goal["preserve"] == "value" and not goal.get("path") and goal.get("expected") is None:
            values[target_key(goal["target"])].add(goal["requirement_id"])
    claims = {r["id"]: r for r in task["requirements"] if r.get("observation") and r.get("evidences")}
    for row in wire["realizations"]:
        req = row["requirement_id"]
        if (req not in claims or req in seeded or row.get("constraints") or row.get("gaps")
                or any(r.get("known") for r in row.get("reviewed") or ())):
            continue
        evidence = claims[req]["evidences"]
        if names := claims[req].get("facts"):
            row["gaps"] = [dict(evidences=evidence, reason=(
                "No field witness was bound for " + ", ".join(names) + " at this receiver."))]
            continue
        for binding in row.get("bindings", ()):
            target = binding["target"]
            if target.get("side") == "input" and (owners := values.get(target_key(target))):
                row["gaps"] = [dict(evidences=evidence, reason=(
                    f"{target['instruction_id']}.input[{target['index']}] already has a value goal under "
                    f"{', '.join(sorted(owners))}. This location alone establishes no independent "
                    "observation or constraint for this requirement."))]
                break


def _aggregate(op, path):
    if not path and op["op"] in {"build", "append", "filter_items", "update_fields", "exclude_parts"}:
        return True
    # A nested output with a strict descendant is itself a container.
    key = {"build": "parts", "update_fields": "updates", "relate": "fields"}.get(op["op"])
    return any(len(child) > len(path) and child[:len(path)] == path
               for part in op.get(key, ()) if isinstance(part, dict) and (child := part.get("path")))


def _structured(value, path):
    for step in path:
        if isinstance(value, dict) and isinstance(step, str):
            value = value.get(step)
        elif isinstance(value, list) and type(step) is int and step < len(value):
            value = value[step]
        else:
            return False
    return isinstance(value, (list, dict))


def sequence_observations(correspondence, material):
    """Lower a redundant sequence goal on a checked copy, never on the answer.

    Task each preserves order and duplicate occurrences. On a proven scalar
    array, an already required each value and count cover the same sequence.
    """
    from skillflow.common.source.files import task_source_files
    from skillflow.common.source.typescript import TS_FILES, source_facts

    partial = {r["id"] for r in material["task"]["requirements"]
               if r.get("observation") and not r.get("complete_basis")}
    groups = defaultdict(list)
    for g in correspondence.get("demands", ()):
        port = g["target"]
        if (g["requirement_id"] in partial and port.get("side") == "input" and port["index"] == 0
                and g.get("expected") is None and not g.get("upper_bound")):
            groups[g["requirement_id"], port["instruction_id"], g.get("scope", "instance")].append(g)
    arrays = set()
    functions = None
    instructions = cfg_instructions(material["cfg"])
    for (_, ir, _), group in groups.items():
        roots = [g for g in group if not g.get("path") and g["preserve"] == "value"]
        row = instructions.get(ir, {})
        meta = row.get("metadata", {})
        span = meta.get("source_span")
        if not roots or row.get("opcode") != "return" or meta.get("completion") == "throw":
            continue
        if any(g.get("path", [])[:1] == [{"kind": "each"}] for g in group):
            arrays.add(ir)
        if not span or not span["file"].endswith(TS_FILES):
            continue
        if functions is None:
            functions = source_facts(task_source_files(material["source"]))["functions"]
        owners = [f for f in functions if f["source"]["file"] == span["file"]
                  and f["source"]["start_line"] <= span["start_line"] <= span["end_line"] <= f["body_end"]]
        if len(owners) != 1 or "scalar_array" not in owners[0]:
            continue
        arrays.add(ir)
        if (owners[0]["scalar_array"]
                and any(g["preserve"] == "value" and g.get("path") == [{"kind": "each"}] for g in group)
                and any(g["preserve"] == "cardinality" and not g.get("path") for g in group)):
            for goal in roots:
                goal["path"] = [{"kind": "each"}]
    return arrays


def observation_diagnostics(task, cfg, processing, correspondence, operations, *, arrays=()):
    """Only flag known whole containers, never infer shape from field names."""
    partial = {r["id"] for r in task["requirements"] if r.get("observation") and not r.get("complete_basis")}
    if not partial:
        return
    from skillflow.processing.sensitivity.entries import _operations
    from skillflow.cfg.instantiation.templates import definition_groups

    instructions = cfg_instructions(cfg)
    groups = definition_groups(cfg)
    producers = {out["identifier"]: (ir, n) for ir, row in instructions.items()
                 for n, out in enumerate(row["outputs"]) if out["type"] == "result"}
    specs = processing["ir_semantics"]

    def output(ir, n):
        return next((b["value"] for b in specs.get(ir, {}).get("output_bindings", ())
                     if b["output_index"] == n), None)

    def aggregate(ir, ref, path):
        # Follow only direct port bindings. Loops, merges and alternate
        # producers are the province of the existing forward interpreter.
        seen = set()
        while ref and ref["kind"] == "input":
            key = ir, ref["index"]
            inputs = instructions.get(ir, {}).get("inputs", ())
            if key in seen or ref["index"] >= len(inputs):
                return False
            seen.add(key)
            port = inputs[ref["index"]]
            if port["type"] != "result" or port["identifier"] not in producers:
                return _structured(port.get("literal_value"), path)
            ir, n = producers[port["identifier"]]
            ref = output(ir, n)
        if not ref:
            return False
        if ref["kind"] == "literal":
            return _structured(ref["value"], path)
        if ref["kind"] != "local":
            return False
        segments = specs.get(ir, {}).get("segments", ())
        if not path and any(s.get("kind") == "for_each" and s.get("output") == ref["name"] for s in segments):
            return True
        matches = [op for _, _, _, op in _operations(segments)
                   if op.get("output") == ref["name"]]
        return len(matches) == 1 and _aggregate(matches[0], path)

    def is_container(goal, ir, op):
        slot, path = goal["target"], goal.get("path", [])
        if op is None and slot.get("side") == "input":
            whole = (ir in arrays and slot["index"] == 0 and not path) or aggregate(
                ir, {"kind": "input", "index": slot["index"]}, path)
        elif op is None and slot.get("side") == "output":
            whole = aggregate(ir, output(ir, slot["index"]), path)
        elif op and slot["kind"] in ("output", "self"):
            whole = _aggregate(op, path)
        elif op and slot["kind"] == "input":
            inputs = op.get("inputs", [op.get("input")])
            whole = slot["index"] < len(inputs) and aggregate(ir, inputs[slot["index"]], path)
        else:
            return
        return whole

    def check(goal, ir, source, op=None):
        if goal["requirement_id"] not in partial or goal["preserve"] != "value":
            return
        # A shared definition can be called with different input shapes.
        sites = groups.get(ir, (ir,)) if goal.get("scope") == "definition" else (ir,)
        for site in sites:
            if site in specs and is_container(goal, site, op):
                yield from structural_error("complete_content", source,
                    "This value includes a whole container. The sealed requirement has no complete_basis. "
                    "Bind its promised fields or structure and leave unsupported content unresolved.",
                    requirement_id=goal["requirement_id"], instruction_id=site,
                    field_path=goal.get("path", [])).diagnostics
                break

    for i, goal in enumerate(correspondence["demands"]):
        yield from check(goal, goal["target"].get("instruction_id"), f"/demands/{i}")
    for i, row in enumerate(correspondence["operation_demands"]):
        ir = row["instruction_id"]
        op = operations[ir, tuple(row["operation_path"])]
        for j, goal in enumerate(row["demands"]):
            yield from check(goal, ir, f"/operation_demands/{i}/demands/{j}", op)

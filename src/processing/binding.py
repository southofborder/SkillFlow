"""Bind checked definition rules to execution coordinates once, after correction."""
from collections import defaultdict
from copy import deepcopy

from skillflow.common.validation import StructuralValidationError
from skillflow.processing.contracts.limitations import validation_gap
from skillflow.processing.units.evidence import bind_evidence
from skillflow.cfg.ir.references import cfg_instructions
from skillflow.common.source.files import task_source_files


def deferred_ports(cfg):
    """These call and private formal ports acquire rules only at invocation."""
    return {k for k, ir in cfg_instructions(cfg).items()
            if ir["metadata"].get("definition_call") or ir["metadata"].get("definition_formals")}


def definition_scope(cfg):
    # Reuse the validator's exclusion parameter. These temporary entries never
    # enter the saved diagnostics, model answer, or execution graph.
    return [validation_gap(k, [{"code": "invocation_binding", "path": "/ir_semantics/" + k,
              "message": "Bound by the calling instruction."}], reason="Bound at invocation.")
            for k in sorted(deferred_ports(cfg))]


def _layout(cfg):
    ins, outs, blocks = defaultdict(list), defaultdict(list), {}
    for edge in cfg["edges"]:
        src, dst = edge["source_block_id"], edge["target_block_id"]
        ins[dst].append(src)
        outs[src].append(dst)
    for key, block in cfg["blocks"].items():
        for ir in block["instructions"]:
            blocks[ir["id"]] = key
    return blocks, ins, outs


def _origin(ir):
    meta = ir["metadata"]
    return meta.get("origin_ref") or meta.get("source_instruction", ir["draft_instruction_id"])


def _key(ir, instructions):
    # Splitting a block can give several dispatches the same source exit.
    # Each outcome belongs to the action that produced it.
    if outcome := ir["metadata"].get("outcome_dispatch"):
        return "outcome_dispatch", _origin(instructions[outcome["producer"]])
    # A split can move the instruction or add an error result. Neither
    # changes the source rule; synthetic transfers still have distinct roles.
    return _origin(ir), ir["opcode"], len(ir["inputs"]) if ir["opcode"] == "dispatch" else None


def _actions(instructions, copies):
    """An ordered action may acquire a different inferred opcode on recompilation."""
    actions = {}
    for key, row in instructions.items():
        ref = row["metadata"].get("origin_ref", "")
        if key not in copies and "/operations/" in ref:
            actions[ref] = key if ref not in actions else None
    return actions


def _ports(row):
    def port(p):
        if p["type"] == "literal":
            return ("literal", type(p["literal_value"]), p["literal_value"])
        return p["type"], p.get("semantic_name") or p["identifier"]
    raised = row["metadata"].get("throw_output")
    return ([port(p) for p in row["inputs"]], [port(p) for p in row["outputs"]
            if not raised or raised not in (p.get("semantic_name"), p.get("identifier"))])


def remap_control(row, inputs, outputs):
    for part in row.get("segments", ()):
        for op in part.get("ops", ()):
            if op.get("op") == "branch":
                for name in ("true_target", "false_target"):
                    op[name] = outputs.get(op[name], op[name])
            elif op.get("op") == "merge":
                for value in op["incoming"]:
                    p = value["predecessor"]
                    value["predecessor"] = inputs.get(p, p)
        for case in part.get("cases", ()):
            remap_control(case, inputs, outputs)
        if "body" in part:
            remap_control({"segments": part["body"]}, inputs, outputs)


def _bind_locations(locations, instructions, rules, ids):
    """A formal address becomes a different result in each caller. Bind its use before copying."""
    from skillflow.processing.compiler.actions import action_coordinates, _at

    anchored = {name for name, loc in locations.items() if any(
        ref["side"] == "output" for ref in loc.get("operand_refs", ()))}
    uses = defaultdict(list)
    for key in ids if anchored else ():
        inputs = instructions[key]["inputs"]
        results = [(i, p["identifier"]) for i, p in enumerate(inputs) if p["type"] == "result"]
        if not results or key not in rules:
            continue
        rule = rules[key]
        for path, _ in action_coordinates(rule):
            if path[-2] != "ops":
                continue
            op = _at(rule, path)
            name = op.get("location") or op.get("target")
            if isinstance(name, str) and name in anchored:
                for index, result in results:
                    uses[name, result].append({"instruction_id": ids[key], "side": "input", "index": index})
    for name, location in locations.items():
        if not location.get("operand_refs"):
            continue
        refs, extra = [], []
        for ref in location["operand_refs"]:
            key = ref["instruction_id"]
            if ref["side"] == "output":
                result = instructions[key]["outputs"][ref["index"]]["identifier"]
                extra.extend(uses[name, result])
            # A definition without a call has no execution port. Other users
            # of the same address still bind to their own occurrences.
            if key in ids:
                refs.append({**ref, "instruction_id": ids[key]})
        for actual in extra:
            if actual not in refs:
                refs.append(actual)
        location["operand_refs"] = refs


def bind_rules(value, before, after, files, gaps=(), *, rejected_owners=None):
    """Map only submitted source rules. Rebuild structural transfers on the destination."""
    from skillflow.processing.compiler.controls import program_processing_controls
    from skillflow.cfg.instantiation.templates import template_instances
    old, new = cfg_instructions(before), cfg_instructions(after)
    by_source = {}
    copies = template_instances(before)
    for k, ir in old.items():
        if k not in copies:
            by_source.setdefault(_key(ir, old), k)
    instances = template_instances(after)
    keys = {k: _key(ir, new) for k, ir in new.items()}
    prior = _actions(old, copies)
    for ref, dest in _actions(new, instances).items():
        prev = prior.get(ref)
        if dest and prev and keys[dest] not in by_source and _ports(old[prev]) == _ports(new[dest]):
            by_source[keys[dest]] = prev
    auto = program_processing_controls(after, files)
    reserved = deferred_ports(after)
    src, sin, sout = _layout(before)
    dst, din, dout = _layout(after)
    ids, rows, bindings = {}, {}, defaultdict(list)
    originals = value["ir_semantics"]
    for k, key in keys.items():
        prev = by_source.get(key)
        if not prev or k in reserved:
            continue
        bindings[prev].append(k)
        if k in instances:
            continue
        ids[prev] = k
        if k in auto or prev not in originals:
            continue
        row = deepcopy(originals[prev])
        remap_control(row, dict(zip(sin[src[prev]], din[dst[k]])), dict(zip(sout[src[prev]], dout[dst[k]])))
        rows[k] = row
    result = {name: deepcopy(obj) for name, obj in value.items() if name != "ir_semantics"}
    result["ir_semantics"] = rows
    # A citation may refer to a different instruction, including an automatic terminator.
    bind_evidence(result, ids)
    # Property slots are rederived at the destination's actual addresses.
    # A location disappears only with its last user.
    replaced = {k for k, dest in ids.items() if dest in auto and new[dest]["opcode"] in {"read", "write"}}
    replaced.update(originals.keys() - bindings.keys())
    obsolete = set()
    if replaced:
        from skillflow.processing.assembly.revision import _operations
        from skillflow.processing.compiler.lowering import location_references
        kept = set()
        for k, row in originals.items():
            refs = obsolete if k in replaced else kept
            refs.update(location_references(row))
            refs.update(name for op in _operations(row)
                        if isinstance(name := op.get("location", op.get("target")), str))
        obsolete -= kept
        for name in obsolete:
            result.get("locations", {}).pop(name, None)
    _bind_locations(result.get("locations", {}), old, originals, ids)
    supplements = []
    for expr in result.get("expressions", ()):
        target = expr["target"]
        if "instruction_id" in target:
            if target["instruction_id"] not in ids:
                continue
            target["instruction_id"] = ids[target["instruction_id"]]
            # An earlier submission can contain the same whole-result formula
            # now derived from syntax. Retain a conflicting formula for validation.
            rule = auto.get(target["instruction_id"], {})
            if not target.get("path") and any(
                    op.get("expression", {}).get("expression") == expr["expression"]
                    for s in rule.get("segments", ()) for op in s.get("ops", ())):
                continue
        supplements.append(expr)
    if "expressions" in result:
        result["expressions"] = supplements
    if "processing_gaps" in value:
        result["processing_gaps"] = [
            {**g, "instruction_id": ids[g["instruction_id"]]} for g in result["processing_gaps"]
            if g["instruction_id"] in ids and not (
                g["instruction_id"] in replaced and g.get("locations") and set(g["locations"]) <= obsolete
                and set(g) <= {"instruction_id", "reason", "locations", "evidences"})]
    rejected = [{**gap, "instruction_id": k} for gap in gaps for k in bindings[gap["instruction_id"]]
                if k not in auto]
    if rejected_owners is not None:
        for gap in rejected:
            k = gap["instruction_id"]
            rejected_owners[k] = by_source[keys[k]]
    return result, rejected


def execution_processing(definitions, facts, value, source, gaps=(), *, measure=None, rejected_owners=None):
    """Run only once for the selected definition answer, never on a correction draft."""
    from time import perf_counter
    from skillflow.cfg.construction.facts import assemble_graph_facts
    from skillflow.processing.assembly.fragments import validate_fragment
    files = task_source_files(source)
    start = perf_counter()
    assembly = assemble_graph_facts(facts, files=files, require_local_definitions=True)
    if not assembly.cfg:
        raise StructuralValidationError(assembly.gaps)
    graph = assembly.cfg
    if measure is not None:
        measure["execution_cfg"] = perf_counter() - start
    start = perf_counter()
    bound, rejected = bind_rules(value, definitions, graph, files, gaps, rejected_owners=rejected_owners)
    if measure is not None:
        measure["port_mapping"] = perf_counter() - start
    start = perf_counter()
    processing = validate_fragment("processing", bound, dict(cfg=graph, source=source,
        require_processing_records=True, execution_bindings=True), validation_gaps=rejected)
    if measure is not None:
        measure["instance_validation"] = perf_counter() - start
    return graph, processing, rejected

"""Proved actual/formal transfers, call-site instantiation and collection updates."""
import ast, re
from collections import defaultdict
from copy import deepcopy

from skillflow.cfg.construction.calls import (
    PROJECTION, _resolved_lexically, _signatures, local_target, projection_inputs, source_call,
    source_span, undefined_constant,
)
from skillflow.cfg.instantiation.templates import template_instances
from skillflow.common.source.javascript import direct_member_path
from skillflow.processing.compiler.projections import extended_projection
from skillflow.processing.compiler.records import _absent, _input, _inputs, _row
from skillflow.processing.units.evidence import bind_evidence


def _plain_function(text, call, span):
    names = [sig for sig in _signatures(span["file"], text) if sig.name == call.callee]
    if len(names) != 1 or names[0].variadic:
        return None
    sig = names[0]
    # Only ordinary module-level functions whose positional parameters are
    # all supplied at this physical call. Decorators and generators can change
    # whether invoking the value enters this body at all.
    tree = ast.parse(text)
    calls = [node for node in ast.walk(tree) if isinstance(node, (ast.Assign, ast.Return))
             and node.lineno == span["start_line"] and node.end_lineno == span["end_line"]
             and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
             and node.value.func.id == call.callee]
    if len(calls) != 1:
        return None
    if any((isinstance(node, ast.alias) and node.name == "*")
           or (isinstance(node, ast.ClassDef) and node.name == call.callee)
           or (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Del) and node.id == call.callee)
           or (isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name == call.callee)
           or (isinstance(node, ast.MatchMapping) and node.rest == call.callee)
           for node in ast.walk(tree)):
        return None
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name == call.callee and node.lineno == sig.first]
    if len(functions) != 1:
        return None
    node = functions[0]
    if (node.decorator_list or node.args.kwonlyargs or len(node.args.posonlyargs + node.args.args) != len(call.args)
            or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(node))):
        return None
    return sig, node


def local_call_inputs(cfg, instruction, action, files):
    """Return the ordered actual input indexes only for a proved CFG handoff."""
    meta = instruction.get("metadata", {})
    rows = meta.get("ordered_argument_bindings")
    span = source_span(instruction)
    if (instruction["opcode"] != "call" or not isinstance(rows, list) or not rows
            or not isinstance(span, dict) or action.get("source") != span
            or not isinstance(span.get("file"), str) or not span["file"].endswith(".py")):
        return None
    call = source_call(span, files)
    if (not call or call.receiver or call.path or call.callee != meta.get("callee")
            or not all(name.isidentifier() for name in call.args)):
        return None
    target = _plain_function(files[span["file"]], call, span)
    if target is None or not _resolved_lexically(span, target[0], files):
        return None
    sig, definition = target
    blocks = cfg["blocks"]
    caller = next((b for b in blocks.values() if len(b["instructions"]) >= 2
                   and b["instructions"][-2]["id"] == instruction["id"]), None)
    if caller is None or caller.get("data_source_kind") or caller["instructions"][-1]["opcode"] != "dispatch":
        return None
    exit_op = caller["instructions"][-1]
    edges = [e for e in cfg["edges"] if e["source_block_id"] == caller["block_id"]]
    if len(edges) != 1 or edges[0].get("condition_text") or exit_op["inputs"] or exit_op.get("metadata", {}).get("outcome_dispatch"):
        return None
    entry_id = edges[0]["target_block_id"]
    entry = blocks[entry_id]
    if entry_id == caller["block_id"] or sum(e["target_block_id"] == entry_id for e in cfg["edges"]) != 1:
        return None
    if entry.get("data_source_kind") == "context" or not entry["instructions"]:
        return None
    first = entry["instructions"][0]
    body = source_span(first)
    if (not isinstance(body, dict) or body.get("file") != sig.file
            or body.get("start_line") != definition.body[0].lineno
            or not isinstance(body.get("end_line"), int)
            or not body["start_line"] <= body["end_line"] <= sig.body_end):
        return None
    ins, outs = instruction["inputs"], instruction["outputs"]
    if (len(ins) != len(rows) + 1 or len(outs) != len(rows) or len(call.args) != len(rows)
            or any(port["type"] != "result" for port in [*ins, *outs])):
        return None
    # The leading port must carry this unique function's physical declaration.
    decl = [op for b in blocks.values() for op in b["instructions"]
            if any(port.get("identifier") == ins[0]["identifier"] for port in op["outputs"])]
    if (len(decl) != 1 or decl[0]["opcode"] != "value" or len(decl[0]["outputs"]) != 1
            or source_span(decl[0]) != {"file": sig.file, "start_line": sig.first, "end_line": sig.body_end}):
        return None
    for i, (row, actual, formal) in enumerate(zip(rows, call.args, sig.parameters, strict=True)):
        a, f = ins[i+1].get("semantic_name"), outs[i].get("semantic_name")
        if (not a or not f or row != {"actual": a, "formal": f}
                or re.split(r"[.:/]", a)[-1] != actual or re.split(r"[.:/]", f)[-1] != formal[0]):
            return None
    if not _confined_uses(cfg, entry_id, outs, sig, definition):
        return None
    return tuple(range(1, len(ins)))


def _confined_uses(cfg, entry_id, outs, sig, definition):
    """Follow the represented body; each observed formal use must belong to that activation."""
    def inside(op):
        span = source_span(op) or {}
        return (span.get("file") == sig.file and isinstance(span.get("start_line"), int)
                and isinstance(span.get("end_line"), int)
                and sig.first < span["start_line"] <= span["end_line"] <= sig.body_end)

    successors = {}
    for edge in cfg["edges"]:
        successors.setdefault(edge["source_block_id"], []).append(edge["target_block_id"])
    reachable, pending = set(), [entry_id]
    while pending:
        block = pending.pop()
        if block not in reachable and any(inside(op) for op in cfg["blocks"][block]["instructions"]):
            reachable.add(block)
            pending.extend(successors.get(block, ()))
    formals = {out["identifier"]: name for out, (name, _) in zip(outs, sig.parameters, strict=True)}
    reads = [(node.id, node.lineno) for node in ast.walk(definition)
             if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)]
    witnessed = set()
    for block, row in cfg["blocks"].items():
        for op in row["instructions"]:
            used = {p["identifier"] for p in op["inputs"] if p["type"] == "result"} & formals.keys()
            if not used:
                continue
            if block not in reachable or not inside(op):
                return False
            span = source_span(op)
            local_names = {name for name, line in reads if span["start_line"] <= line <= span["end_line"]}
            if any(formals[version] not in local_names for version in used):
                return False
            witnessed.update(formals[version] for version in used)
    # Unused physical parameters still receive the caller's actual value.
    return (set(formals.values()) & {name for name, _ in reads}) <= witnessed


def binding_errors(record, indexes):
    """The callable is resolved locally; the only effects here are value transfers."""
    refs = {row["output_index"]: row["value"] for row in record.get("output_bindings", [])}
    if (record.get("segments") or record.get("order", "fixed") != "fixed"
            or len(record.get("output_bindings", [])) != len(indexes)
            or refs != {i: {"kind": "input", "index": j} for i, j in enumerate(indexes)}):
        return ["This source call enters its represented function body. Bind each positional actual "
                "directly to the corresponding formal output. The body owns its effects and result."]
    return []


def argument_bindings(ir):
    """Keep explicit undefined in its argument slot, then default it like an omission."""
    call = ir["metadata"]["local_call"]
    defaults = {row["index"]: row["value"] for row in call["defaults"]
                if row["index"] not in call.get("defaults_in_body", ())}
    ops, refs = [], []
    for i in range(len(ir["outputs"])):
        supplied = i < len(ir["inputs"])
        if supplied and i not in call.get("undefined", ()):
            refs.append(_input(i))
        elif not supplied and i not in call["optional"]:
            raise ValueError(f"Missing required formal {i} at {call['entry']}")
        elif i in defaults:
            refs.append({"kind": "literal", "value": defaults[i]})
        else:
            name = f"omitted_{i}"
            ops.append(_absent(name))
            refs.append({"kind": "local", "name": name})
    return ops, refs


def argument_transfer(ir):
    from skillflow.common.source.signatures import _EXTENSIONS
    from skillflow.processing.compiler.defaults import apply_defaults
    row = _row(ir, *argument_bindings(ir))
    call = ir["metadata"]["local_call"]
    if not (call.get("source") or source_span(ir))["file"].endswith(_EXTENSIONS):
        return row
    return apply_defaults(row, (d for d in call["defaults"]
                                if (i := d["index"]) < len(ir["inputs"]) and ir["inputs"][i]["type"] != "literal"
                                and i not in call.get("undefined", ()) and i not in call.get("defaults_in_body", ())))


def _projection_text(ir, files):
    """A span can start in the signature and end after the first declaration."""
    from skillflow.common.source.signatures import _JS_DECLARATION, _JS_NONCODE, _masked_js
    from skillflow.cfg.construction.calls import _runtime_declarations, _text

    span = source_span(ir)
    raw = ir["metadata"].get("script_content", "").strip()
    if ")" not in raw or "{" not in raw:
        return raw
    file = span["file"]
    for site in _signatures(file, files.get(file, "")):
        if site.first < span["start_line"] <= site.last:
            raw = _text({**span, "start_line": site.first}, files)
            break
    masked = _JS_NONCODE.sub(_masked_js, _runtime_declarations(file, raw))
    signature = _JS_DECLARATION.match(masked)
    if signature:
        body = re.match(r"\s*(?::\s*[\w$., |&\[\]<>]+\s*)?\{", masked[signature.end():])
        if body:
            return raw[signature.end() + body.end():].strip()
    return raw


def destructured_members(raw):
    """A dynamic initializer belongs to its own member of the declaration."""
    from skillflow.cfg.construction.calls import _arguments
    from skillflow.common.source.javascript import _ID
    match = re.fullmatch(rf"(?:const|let|var)\s*\{{(.*)\}}\s*=\s*{_ID}\s*;?", raw, re.S)
    if not match:
        return []
    return [re.fullmatch(rf"({_ID})(?:\s*:\s*{_ID})?(?:\s*=\s*(.+))?", field, re.S)
            for field in _arguments(match[1]) or ()]


def _projection(ir, files, default_branches):
    """Keep simple member reads and ordered object destructuring executable."""
    from skillflow.common.source.signatures import _EXTENSIONS
    from skillflow.cfg.instantiation.activations import _data
    if not source_span(ir)["file"].endswith(_EXTENSIONS):
        return None
    raw = _projection_text(ir, files)
    path = direct_member_path(raw)
    if path and projection_inputs(ir["inputs"], path) and len(ir["outputs"]) == 1 + bool(ir["metadata"].get("throw_output")):
        member = {"op": "select_part", "input": _input(), "path": path, "output": "selected"}
        protected = ir["metadata"].get("protected_action")
        if len(path) == 1 or protected:
            member["on_missing"] = "absent"
        row = _row(ir, [member], [{"kind": "local", "name": "selected"}])
        if protected:
            from skillflow.processing.compiler.outcomes import complete_outcomes
            complete_outcomes(ir, row, {})
            cases = row["segments"][-1]["cases"]
            normal, error = cases
            guard = {"input_index": 0, "path": path[:-1], "tests": [{"kind": "missing"}, {"kind": "null"}]}
            normal["guard"] = dict(guard, outcome=2)
            error.update(guard=dict(guard, outcome=0), condition="The parent is missing.")
            cases.append(dict(error, name="null_parent", guard=dict(guard, outcome=1), condition="The parent is null."))
        return row
    if len(ir["inputs"]) != 1:
        return None
    fields = destructured_members(raw)
    if not fields or len(fields) != len(ir["outputs"]):
        return None
    ops, refs = [], []
    for i, item in enumerate(fields):
        if not item:
            return None
        fallback = "absent"
        # If this very declaration tests and merges the supplied member in
        # the CFG, its initializer belongs to that branch. Leave missing
        # observable until the test, including for a nonliteral initializer.
        supplied = ir["outputs"][i]["identifier"]
        if item[2] and default_branches.get(supplied) != source_span(ir):
            try:
                fallback = {"kind": "literal", "value": _data(item[2])}
            except (SyntaxError, ValueError):
                return None
        name = f"member_{i}"
        ops.append({"op": "select_part", "input": _input(), "path": [item[1]],
                    "on_missing": fallback, "output": name})
        refs.append({"kind": "local", "name": name})
    return _row(ir, ops, refs)


def _constant_transfer(ir):
    """A literal used in an expression is not necessarily that expression's result."""
    from skillflow.common.llm.recording import canonical_sha256
    from skillflow.common.source.signatures import _EXTENSIONS
    from skillflow.cfg.instantiation.activations import _data

    if (len(ir["inputs"]) != 1 or ir["inputs"][0]["type"] != "literal" or len(ir["outputs"]) != 1
            or not source_span(ir)["file"].endswith(_EXTENSIONS)):
        return None
    text = ir["metadata"].get("script_content", "").strip().rstrip(";,")
    match = re.fullmatch(r"(?:(?:export\s+)?(?:const|let|var)\s+)?[\w$]+(?:\s*:[^=]+)?\s*=\s*(.+)", text, re.S)
    try:
        value = _data(match[1] if match else text)
    except (ValueError, SyntaxError):
        return None
    if canonical_sha256(value) == canonical_sha256(ir["inputs"][0].get("literal_value")):
        return _row(ir, [], [_input()])


def _known_options(cfg, generated):
    """Specialize a destructured default only on an invocation supplying a known object."""
    from skillflow.cfg.instantiation.activations import _data
    from skillflow.common.source.javascript import _ID

    known = {}
    instructions = [ir for b in cfg["blocks"].values() for ir in b["instructions"]]
    for ir in instructions:
        if ir["opcode"] != "local_arguments" or ir["id"] not in generated or ir["metadata"].get("local_call"):
            continue
        for binding in generated[ir["id"]]["output_bindings"]:
            ref = binding["value"]
            value = (ir["inputs"][ref["index"]].get("literal_value")
                     if ref["kind"] == "input" else ref.get("value"))
            if isinstance(value, dict):
                known[ir["outputs"][binding["output_index"]]["identifier"]] = value
    if not known:
        return
    for ir in instructions:
        if ir["opcode"] != "value" or len(ir["outputs"]) != 1 or not ir["inputs"]:
            continue
        obj = known.get(ir["inputs"][0].get("identifier"))
        if obj is None or any(v["type"] != "literal" for v in ir["inputs"][1:]):
            continue
        raw = ir["metadata"].get("script_content", "").strip()
        match = re.search(rf"(?:^|\n)\s*(?:const|let|var)\s*\{{\s*({_ID})(?:\s*:\s*{_ID})?"
                          rf"\s*(?:=\s*([^{{}};]+?))?\s*\}}\s*=\s*({_ID})\s*;?$", raw)
        if not match or not ir["inputs"][0].get("semantic_name", "").split(".")[-1] == match[3]:
            continue
        if match[1] in obj:
            yield ir["id"], _row(ir, [{"op": "select_part", "input": _input(),
                "path": [match[1]], "output": "selected"}], [{"kind": "local", "name": "selected"}])
        elif match[2]:
            try:
                default = _data(match[2])
            except (ValueError, SyntaxError):
                continue
            yield ir["id"], _row(ir, [], [{"kind": "literal", "value": default}])


def program_transfers(cfg, files):
    """Exact wire rows. Leave complex expressions and effects to their real source units."""
    from skillflow.processing.compiler.conditions import array_results, normalize_choices
    from skillflow.cfg.construction.facts import instruction_ref
    from skillflow.cfg.instantiation.activations import argument_plan
    from skillflow.cfg.instantiation.collections import _PUSH
    from skillflow.processing.compiler.updates import update_transfer
    from skillflow.processing.compiler.values import value_transfer
    from skillflow.processing.compiler.defaults import apply_defaults

    arrays = array_results(cfg, files)
    generated = {}
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for edge in cfg.get("edges", []):
        incoming[edge["target_block_id"]].append(edge["source_block_id"])
        outgoing[edge["source_block_id"]].append(edge["target_block_id"])
    by_exit = {b["instructions"][-1].get("draft_instruction_id"): k
               for k, b in cfg["blocks"].items() if b["instructions"]}
    tested = defaultdict(list)
    for block in cfg["blocks"].values():
        for row in block["instructions"]:
            if row["opcode"] == "dispatch" and len(row["inputs"]) == 1 and row["inputs"][0]["type"] == "result":
                tested[row["inputs"][0]["identifier"]].append(source_span(row))
    default_branches = {v["identifier"]: source_span(r)
                        for b in cfg["blocks"].values() for r in b["instructions"]
                        if r["opcode"] == "value" and r.get("metadata", {}).get("transfer_predecessors")
                        for v in r["inputs"] if v["type"] == "result" and source_span(r) in tested.get(v["identifier"], ())}
    val = {"kind": "local", "name": "selected"}
    for key, block in cfg["blocks"].items():
        for ir in block["instructions"]:
            opcode = ir["opcode"]
            span = source_span(ir)
            if not span:
                if (opcode == "dispatch" and not ir["inputs"] and not ir["metadata"]
                        and len(outgoing[key]) == 1 and len(block["instructions"]) > 1):
                    previous = block["instructions"][-2]
                    if previous["metadata"].get("source_instruction") and source_span(previous):
                        generated[ir["id"]] = _row(previous, [], [])
                continue
            meta = ir.get("metadata", {})
            actions = meta.get("source_actions", [])
            kind = meta.get("collection_operation")
            ops, refs = [], [val]
            if "local_update" in meta or "local_transfer" in meta:
                generated[ir["id"]] = update_transfer(ir)
                continue
            if (opcode == "receive" and meta.get("origin_ref")
                    and len(ir["inputs"]) == len(ir["outputs"])
                    and all(p["type"] == "context_key" for p in ir["inputs"])):
                generated[ir["id"]] = _row(ir, [], [_input(i) for i in range(len(ir["inputs"]))])
                continue
            if (meta.get("source_instruction") and len(actions) == 1 and actions[0].get("role") == "other"
                    and (opcode == "return" or opcode == "dispatch" and not ir["inputs"]
                         and len(outgoing[key]) == 1)):
                # The CFG already encodes these exits and their value ports.
                generated[ir["id"]] = _row(ir, [], [])
                continue
            if opcode == "value" and meta.get("parameter_defaults"):
                defaults = meta["parameter_defaults"]
                refs = [_input(d.get("input_index", d["index"])) for d in defaults]
                generated[ir["id"]] = apply_defaults(_row(ir, [], refs), defaults)
                continue
            if opcode == "local_arguments" and meta.get("local_call"):
                generated[ir["id"]] = argument_transfer(ir)
                continue
            elif undefined_constant(ir):
                generated[ir["id"]] = _row(ir, [_absent("selected")], [val])
                continue
            elif (opcode == "value" and meta.get("origin_ref") and not meta.get("transfer_predecessors")
                    and not kind and len(actions) <= 1 and len(ir["outputs"]) == 1
                    and (transfer := value_transfer(ir, files))):
                generated[ir["id"]] = transfer
                continue
            elif (opcode == "value" and not meta.get("transfer_predecessors") and len(actions) == 1
                    and (meta.get("source_instruction") or meta.get("origin_ref") and meta.get("protected_action"))):
                projection = _projection(ir, files, default_branches) or _constant_transfer(ir)
                if projection:
                    normalize_choices(ir, projection.get("segments", []), arrays, projection["evidences"])
                    generated[ir["id"]] = projection
                    continue
            if opcode == "local_arguments":
                site = local_target(span, files)
                plan = site and argument_plan(_inputs(ir), source_call(span, files), site, files)
                if not plan:
                    continue
                ops, refs = plan
            elif meta.get("local_bridge") and opcode == "dispatch":
                refs = []
            elif (opcode in {"local_return", "collection_merge"}
                  or opcode == "value" and meta.get("transfer_predecessors")):
                if (opcode == "local_return" and "transfer_predecessors" not in meta
                        and meta.get("call_path") and len(ir["inputs"]) == len(ir["outputs"]) == 1):
                    generated[ir["id"]] = _row(ir, [], [_input()])
                    continue
                preds = [by_exit.get(instruction_ref(ref)) for ref in meta.get("transfer_predecessors", [])]
                if (not preds or set(preds) != set(incoming[key]) or len(preds) != len(ir["inputs"])
                        or len(ir["outputs"]) != 1):
                    continue
                if len(preds) == 1:
                    refs = [_input()]
                else:
                    ops = [{"op": "merge", "incoming": [
                        {"predecessor": pred, "value": _input(i)} for i, pred in enumerate(preds)],
                        "output": "selected"}]
            elif len(actions) == 1 and actions[0]["kind"] == PROJECTION:
                if extended_projection(ir, actions[0]):
                    continue  # The source also computes fields on the selected result.
                call = source_call(actions[0]["source"], files)
                if not call or not call.path or not projection_inputs(ir["inputs"], call.path):
                    continue
                ops = [{"op": "select_part", "input": _input(), "path": list(call.path), "output": "selected"}]
            elif kind == "has_member" and opcode == "dispatch" and len(outgoing[key]) == 2:
                yes = [t for t in outgoing[key] if any(
                    row.get("metadata", {}).get("collection_operation") == "member"
                    and source_span(row) == span for row in cfg["blocks"][t]["instructions"])]
                if len(yes) != 1:
                    continue
                no = next(t for t in outgoing[key] if t != yes[0])
                ops = [{"op": "branch", "predicate": "has_member", "input": _input(),
                        "true_target": yes[0], "false_target": no}]
                refs = []
            elif kind == "member" and len(ir["inputs"]) == 1 and opcode == "value":
                ops = [{"op": "member", "input": _input(), "output": "selected"}]
            elif kind == "append" and len(ir["inputs"]) == 2 and len(ir["outputs"]) == 1 and opcode == "value":
                match = _PUSH.fullmatch(meta.get("script_content", "").strip())
                if not match or not re.fullmatch(r"[a-zA-Z_$][\w$]*", match[2].strip()):
                    continue
                ops = [{"op": "append", "mode": "item", "input": _input(), "value": _input(1),
                        "output": "selected"}]
            elif opcode == "call" and meta.get("ordered_argument_bindings") and len(actions) == 1:
                indexes = local_call_inputs(cfg, ir, actions[0], files)
                if indexes is None:
                    continue
                refs = [_input(i) for i in indexes]
            else:
                continue
            if len(refs) == len(ir["outputs"]):
                generated[ir["id"]] = _row(ir, ops, refs)
    generated.update(_known_options(cfg, generated))
    return generated


def result_merges(cfg, records):
    """Bind a join of protected results by the exit that defines each port.

    Splitting a producer can reorder the incoming edges. Only a one-to-one
    correspondence determines a new order. Keep any consumer of the merge.
    """
    from skillflow.cfg.ir.references import cfg_instructions
    from skillflow.processing.assembly.revision import _operations

    instructions = cfg_instructions(cfg)
    owner = {}
    for block, body in cfg["blocks"].items():
        steps = body["instructions"]
        if steps and (route := steps[-1]["metadata"].get("outcome_dispatch")):
            source = instructions[route["producer"]]
            error = source["metadata"].get("throw_output")
            for out in source["outputs"]:
                raised = error and error in (out["identifier"], out.get("semantic_name"))
                target = route["on_throw" if raised else "on_return"]
                owner[target, out["identifier"]] = block
    if not owner:
        return
    for block, body in cfg["blocks"].items():
        for ir in body["instructions"]:
            key = ir["id"]
            if not ir["metadata"].get("transfer_predecessors") or key not in records:
                continue
            ports = {i: owner.get((block, p["identifier"])) for i, p in enumerate(ir["inputs"])
                     if p["type"] == "result"}
            if not any(ports.values()):
                continue
            row = deepcopy(records[key])
            for op in _operations(row):
                if op.get("op") != "merge":
                    continue
                incoming = op["incoming"]
                bound = [ports.get(p["value"].get("index")) if p["value"].get("kind") == "input" else None
                         for p in incoming]
                if len(set(bound)) == len(incoming) and set(bound) == {p["predecessor"] for p in incoming}:
                    for item, pred in zip(incoming, bound):
                        item["predecessor"] = pred
            if row != records[key]:
                yield key, row


def instantiate_transfers(value, cfg, *, fixed=()):
    """Instantiate operations, location operands and control targets. Never copy evaluation results."""
    from skillflow.processing.binding import remap_control
    copies = template_instances(cfg)
    if not copies:
        rows = value["ir_semantics"]
        return {**value, "ir_semantics": {**rows, **dict(result_merges(cfg, rows))}}
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for edge in cfg["edges"]:
        incoming[edge["target_block_id"]].append(edge["source_block_id"])
        outgoing[edge["source_block_id"]].append(edge["target_block_id"])
    by_ir = {ir["id"]: (key, ir) for key, b in cfg["blocks"].items() for ir in b["instructions"]}
    def activation(key):
        block, ir = by_ir[key]
        return tuple(ir["metadata"].get("call_path", ())) or block

    # The first copy of two neighboring instructions need not be in the same invocation.
    peers = defaultdict(dict)
    for dest, source in copies.items():
        peers[activation(dest)][source] = dest
    result = deepcopy(value)
    rows = result["ir_semantics"]
    skipped = set(fixed)
    gaps = defaultdict(list)
    for gap in result.get("processing_gaps", []):
        if isinstance(gap, dict):
            gaps[gap.get("instruction_id")].append(gap)
            if gap.get("unmodeled"):
                skipped.add(gap.get("instruction_id"))
    expressions = defaultdict(list)
    for expr in result.get("expressions", []):
        expressions[expr["target"].get("instruction_id")].append(expr)
    for dest, source in copies.items():
        if dest in skipped:
            continue
        original, before = by_ir[source]
        current, after = by_ir[dest]
        for gap in gaps[source]:
            instance = {**deepcopy(gap), "instruction_id": dest}
            if source_span(before) != source_span(after):
                instance["evidences"].append({**source_span(after), "reason": "This call uses the same source body."})
            if instance not in gaps[dest]:
                result["processing_gaps"].append(instance)
        if dest in rows or source not in rows or source in skipped:
            continue
        for expr in expressions[source]:
            instance = deepcopy(expr)
            instance["target"]["instruction_id"] = dest
            result["expressions"].append(instance)
        row = deepcopy(rows[source])
        targets = dict(zip(outgoing[original], outgoing[current]))
        sources = dict(zip(incoming[original], incoming[current]))
        refs = {a["ref"]: b["ref"] for a, b in zip(
            before["metadata"]["source_actions"], after["metadata"]["source_actions"])}
        if row.get("action_bindings"):
            row["action_bindings"] = {refs.get(k, k): v for k, v in row["action_bindings"].items()}
        remap_control(row, sources, targets)
        if source_span(before) != source_span(after):
            row["evidences"] = [{**source_span(after),
                                 "reason": "This invocation runs the same source function on its own active path."},
                                *row["evidences"]]
        for location in result.get("locations", {}).values():
            operands = location.get("operand_refs", [])
            for operand in list(operands):
                if operand.get("instruction_id") == source:
                    actual = {**operand, "instruction_id": dest}
                    if actual not in operands:
                        operands.append(actual)
        rows[dest] = row
    for key, row in rows.items():
        if key in by_ir and (ids := peers.get(activation(key))):
            bind_evidence(row, ids)
    rows.update(result_merges(cfg, rows))
    return result

"""Compile a source choice to the same selector for CFG and local results."""
import re
from copy import deepcopy

from skillflow.cfg.ir.conditions import selector


def array_results(cfg, files=None):
    """Index array paths supported by formal types or a bound local return."""
    from functools import cache
    from skillflow.common.source.signatures import (
        _JS_DECLARATION, _JS_NONCODE, _TS_EXTENSIONS, _masked_js,
    )
    from skillflow.processing.compiler.calls import destructured_members
    from skillflow.common.source.javascript import _ID
    from skillflow.cfg.construction.calls import _text, local_target, source_call

    array = re.compile(r"(?:readonly\s+)?(?:[\w$.]+(?:\[\])+|(?:Readonly)?Array<(?:[^<>]|<[^<>]+>)+>)")

    @cache
    def returned(file, start, end):
        span = dict(file=file, start_line=start, end_line=end)
        site = local_target(span, files)
        if not site or not site.file.endswith(_TS_EXTENSIONS):
            return None, ()
        call = source_call(span, files)
        header = _JS_NONCODE.sub(_masked_js, _text(site.source, files))
        signature = _JS_DECLARATION.match(header)
        annotation = re.match(r"\s*:\s*([^{};]+)\s*\{", header[signature.end():]) if signature else None
        if not annotation or call.path:
            return None, ()
        name = annotation[1].strip()
        if (name.startswith("Promise<") and name.endswith(">") and
                re.search(r"\bawait\s+", _JS_NONCODE.sub(_masked_js, _text(span, files)))):
            name = name[8:-1].strip()
        return call.assigned, typed_paths(site.file, name)

    @cache
    def typed_paths(file, name):
        if array.fullmatch(name):
            return ((),)
        if not files or file not in files or not re.fullmatch(_ID, name):
            return ()
        text = _JS_NONCODE.sub(_masked_js, files[file])
        bodies = re.findall(rf"\binterface\s+{re.escape(name)}\s*\{{([^{{}}]*)\}}", text)
        if len(bodies) != 1:
            return ()
        members = re.findall(rf"(?:^|[;,\n])\s*(?:readonly\s+)?({_ID})\??\s*:\s*([^;,\n]+)", bodies[0])
        return tuple((k,) for k, value in members if array.fullmatch(value.strip()))

    result = set()
    names, filters, merges, projections = {}, [], [], []
    for block in cfg["blocks"].values():
        for ir in block["instructions"]:
            meta = ir.get("metadata", {})
            span = meta.get("source_span") or {}
            for item in meta.get("formal_requirements", ()):
                if item["index"] < len(ir["outputs"]):
                    key = ir["outputs"][item["index"]]["identifier"]
                    file = (item.get("source") or span).get("file")
                    for suffix in typed_paths(file, (item.get("type") or "").strip()):
                        result.add((key, tuple(item.get("path", ())) + suffix))
            if ir.get("opcode") == "value" and len(ir["inputs"]) == 1 and "{" in meta.get("script_content", ""):
                fields = destructured_members(meta["script_content"].strip())
                if len(fields) == len(ir["outputs"]):
                    for part, out in zip(fields, ir["outputs"]):
                        if part and (not part[2] or re.fullmatch(r"\[[^\[\]]*\]", part[2])):
                            projections.append((ir["inputs"][0].get("identifier"), part[1], out["identifier"]))
            if not files or len(ir["outputs"]) != 1 or span.get("file") not in files:
                continue
            key = ir["outputs"][0]["identifier"]
            if meta.get("definition_call") or ir["opcode"] == "local_return":
                names[key], paths = returned(span["file"], span["start_line"], span["end_line"])
                result.update((key, path) for path in paths)
            elif meta.get("transfer_predecessors"):
                merges.append((key, ir["inputs"]))
            elif ir["opcode"] == "value" and ".filter" in meta.get("script_content", ""):
                line = _JS_NONCODE.sub(_masked_js, meta["script_content"]).strip()
                match = re.fullmatch(rf"(?:(?:const|let|var)\s+)?{_ID}\s*=\s*({_ID})\.filter\((?:[^();]|\([^()]*\))*\);?", line)
                if match:
                    filters.append((key, match[1], ir["inputs"]))
    for source, field, key in projections:
        if (source, (field,)) in result:
            result.add((key, ()))
    for key, receiver, operands in filters:
        if any(names.get(v.get("identifier")) == receiver and (v["identifier"], ()) in result for v in operands):
            result.add((key, ()))
    for key, operands in merges:
        if operands and all((v.get("identifier"), ()) in result or isinstance(v.get("literal_value"), list)
                            for v in operands):
            result.add((key, ()))
    return result


def _array_size(ir, ref, path, arrays):
    if not path or path[-1] != "length":
        return False
    if ref["kind"] == "literal":
        return len(path) == 1 and isinstance(ref["value"], list)
    if ref["kind"] != "input":
        return False
    source = ir["inputs"][ref["index"]]
    return ((source.get("identifier"), tuple(path[:-1])) in arrays or
            len(path) == 1 and isinstance(source.get("literal_value"), list))


def _subject(ref, path, aliases):
    if ref["kind"] == "local" and ref["name"] in aliases:
        original, prefix = aliases[ref["name"]]
        return original, [*prefix, *path]
    return ref, path


def copied_source(op):
    """A single unmodified copy, possibly projected from one of the unit inputs."""
    if len(op["fields"]) == 1:
        field = op["fields"][0]
        source = field.get("copy_from")
        if source and not any(field.get(k) for k in ("path", "depends", "uncertain")):
            return op["inputs"][source["input_index"]], source.get("path", [])


def normalize_choices(ir, segments, arrays, evidence):
    """Resolve simple aliases, leaving a real acquired or calculated value in its own scope."""
    from skillflow.common.source.signatures import _EXTENSIONS
    from skillflow.processing.compiler.calls import destructured_members
    meta = ir.get("metadata", {})
    js = (meta.get("source_span") or {}).get("file", "").endswith(_EXTENSIONS)
    members = {m[1] for m in destructured_members(meta.get("script_content", "").strip()) if m and not m[2]} if js else set()

    def normalize_guard(guard, aliases):
        from skillflow.processing.units.selectors import guard_operand
        ref, path = _subject(guard_operand(guard), guard.get("path", []), aliases)
        if ref["kind"] == "input":
            guard.pop("operand", None)
            guard["input_index"] = ref["index"]
        else:
            guard["operand"] = ref
        guard["path"] = path
        if js and _array_size(ir, ref, path, arrays):
            guard.update(path=path[:-1], property="cardinality")

    def walk(steps, aliases):
        for step in steps:
            for op in step.get("ops", []):
                if op["op"] == "select_part":
                    ref, path = _subject(op["input"], op["path"], aliases)
                    if js and _array_size(ir, ref, path, arrays):
                        arg = {"op": "ref", "value": ref}
                        if len(path) > 1:
                            arg = {"op": "field", "arg": arg, "path": path[:-1]}
                        output = op["output"]
                        op.clear()
                        op.update(op="compute", inputs=[ref], dependencies=["derived"], output=output,
                                  expression={"expression": {"op": "count", "arg": arg}, "evidences": evidence})
                    elif len(path) == 1 and path[0] in members and ref == {"kind": "input", "index": 0}:
                        op.setdefault("on_missing", "absent")
                    if op["op"] == "select_part" and "on_missing" not in op:
                        aliases[op["output"]] = ref, path
                elif op["op"] == "relate" and (source := copied_source(op)):
                    aliases[op["output"]] = _subject(*source, aliases)
                elif op["op"] == "compute":
                    for arg in op["inputs"]:
                        if arg["kind"] == "alternatives":
                            for item in arg["items"]:
                                if item.get("guard"):
                                    normalize_guard(item["guard"], aliases)
            for case in step.get("cases", []):
                if case.get("guard"):
                    normalize_guard(case["guard"], aliases)
                walk(case.get("segments", []), aliases.copy())
            if "body" in step:
                # A whole copy preserves the actual members, including an empty list.
                # A projection or a derived batch must keep its own collection.
                ref, path = _subject(step["collection"], [], aliases)
                if not path:
                    step["collection"] = ref
                walk(step["body"], aliases.copy())

    aliases = {}
    walk(segments, aliases)
    return aliases


def negated_condition(block):
    """The unary expression and its consuming branch must share the source test."""
    instructions = block["instructions"]
    if len(instructions) < 2:
        return None
    value, branch = instructions[-2:]
    meta = value.get("metadata", {})
    span = meta.get("source_span") or {}
    if not (span.get("file", "").endswith(".py") and span == branch["metadata"].get("source_span")
            and branch["metadata"].get("branch_test") == {"input_index": 0, "test": "truthy"}
            and value["opcode"] == "value" and len(value["inputs"]) == len(value["outputs"]) == 1
            and len(branch["inputs"]) == 1 and value["outputs"][0]["type"] == "result"
            and value["outputs"][0]["identifier"] == branch["inputs"][0].get("identifier")
            and re.fullmatch(r"(?:if|elif|while)\s+not\s+[^\W\d]\w*\s*:", meta.get("script_content", "").strip())):
        return None
    guard = {"input_index": 0, "path": [], "tests": [{"kind": "python_truthy"}]}
    choice = conditional_cases("test", guard, {"kind": "literal", "value": False},
                                {"kind": "literal", "value": True})
    return value["id"], {"evidences": [{**span, "reason": "Python negation tests the value before branching."}],
                         "segments": [choice], "output_bindings": [
                             {"output_index": 0, "value": {"kind": "local", "name": "test"}}]}


def branch_transfers(cfg, files=None):
    from skillflow.common.source.signatures import _EXTENSIONS
    arrays = array_results(cfg, files)
    outgoing = {}
    for edge in cfg["edges"]:
        outgoing.setdefault(edge["source_block_id"], []).append(edge["target_block_id"])
    for block_id, block in cfg["blocks"].items():
        if not block["instructions"]:
            continue
        ir = block["instructions"][-1]
        condition = ir["metadata"].get("branch_test")
        if condition is None or ir["opcode"] != "dispatch":
            continue
        if negated := negated_condition(block):
            yield negated
        yes, no = outgoing[block_id]
        op = {"op": "branch", "predicate": "selector",
              "input": {"kind": "input", "index": condition["input_index"]},
              "selector": {**selector(condition, ir), "outcome": 0},
              "true_target": yes, "false_target": no}
        path = op["selector"]["path"]
        if (ir["metadata"]["source_span"]["file"].endswith(_EXTENSIONS)
                and _array_size(ir, op["input"], path, arrays)):
            op["selector"].update(path=path[:-1], property="cardinality")
        yield ir["id"], {"evidences": [{**ir["metadata"]["source_span"], "reason": "Source branch test."}],
                         "segments": [{"mode": "local", "ops": [op], "returns": []}]}


def conditional_cases(output, guard, *values):
    """Ordered tests followed by their exact remainder. No unguarded fallback."""
    cases = []
    for outcome, value in enumerate(values):
        name = "else" if outcome == len(values) - 1 else ("then" if not outcome else f"then_{outcome}")
        cases.append({"name": name, "phase": "normal", "disposition": "return",
                      "condition": name, "guard": {**deepcopy(guard), "outcome": outcome},
                      "yield": value})
    return {"kind": "cases", "output": output, "cases": cases}

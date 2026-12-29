"""Refine direct whole-value relations using literal source paths."""
import json
import re

from skillflow.common.source.signatures import _EXTENSIONS
from skillflow.common.source.javascript import _ID
from skillflow.cfg.construction.calls import _arguments, _parse_call, source_span


def direct_map(ir, row, files):
    """Use an explicit member relation as the body of a standard one-to-one array map."""
    from skillflow.common.source.typescript import calls_at

    steps = row.get("segments", [])
    if len(steps) != 1 or len(steps[0].get("ops", [])) != 1 or "action_bindings" in row:
        return
    op = steps[0]["ops"][0]
    if op["op"] != "relate" or len(op["fields"]) != 2 or steps[0]["mode"] != "local" or steps[0].get("returns"):
        return
    count, member = sorted(op["fields"], key=lambda f: len(f["path"]))
    each = {"kind": "each"}
    if (count["property"] != "cardinality" or count["path"] or len(count["depends"]) != 1
            or member["path"] != [each] or member["property"] != "value"
            or any(f.get("copy_from") or f.get("uncertain") or f.get("needs") for f in op["fields"])):
        return
    dep, = count["depends"]
    index = dep["input_index"]
    refs = [d for d in member["depends"] if d["input_index"] == index]
    if dep["property"] != "cardinality" or dep["path"] or not refs or any(d["path"][:1] != [each] for d in refs):
        return
    span = source_span(ir)
    matches = [c for c in calls_at(span, files) if c["source"] == span and c["direct"] and c.get("array_method")]
    if len(matches) != 1 or matches[0]["callee"] != "map" or not re.fullmatch(_ID, matches[0]["receiver"]):
        return
    collection = op["inputs"][index]
    output = op["output"]
    op["inputs"][index] = {"kind": "local", "name": output + "_item"}
    for d in refs:
        d["path"] = d["path"][1:]
    member["path"] = []
    op["fields"] = [member]
    op["output"] = output + "_mapped"
    row["segments"] = [{"kind": "for_each", "collection": collection, "item": output + "_item", "body": steps,
                        "yield": {"kind": "local", "name": op["output"]}, "output": output}]


def refine_member_sources(ir, record, files):
    """Track unchanged member values separately from positions and membership tests."""
    from skillflow.common.source.typescript import calls_at

    if len(ir.get("outputs", [])) != 1:
        return
    unit = record["segments"][-1] if record.get("segments") else record
    relations = unit.get("relations", [])
    if len(relations) != 1:
        return
    field = relations[0]
    source = field.get("copy_from")
    each = {"kind": "each"}
    if not source or field.get("path", []) not in ([], [each]) or unit.get("outputs") != [field["output"]]:
        return
    span = source_span(ir)
    calls = [c for c in calls_at(span, files) if c["source"] == span and c["direct"] and c.get("array_method")]
    if len(calls) != 1 or calls[0]["callee"] not in {"filter", "sort", "toSorted", "reverse", "toReversed"}:
        return

    method = calls[0]["callee"]
    path = source.get("path", [])
    if field.get("path") == [each]:
        if path[-1:] != [each]:
            return
        path = path[:-1]
    if each in path:
        return
    # Keep the original selection inputs (including a locally calculated mask).
    # Only filtering changes the count. A sort key cannot change the count.
    count = {**source, "property": "cardinality", "path": path}
    controls = field.get("depends", [])
    if not controls and not field.get("uncertain") and method in {"filter", "sort", "toSorted"}:
        # With no narrower criterion, comparing elements can use their values.
        controls = [{**source, "property": "value", "path": path}]
    field.update(path=[each], copy_from={**source, "path": [*path, each]}, depends=controls)
    structure = dict(output=field["output"], depends=[count])
    if method == "filter":
        structure["depends"] += controls
        structure["uncertain"] = field.get("uncertain", [])
    relations.extend([{**structure, "property": "cardinality"},
                      {**structure, "property": "presence", "path": [each]}])


def _format_fields(expr, field, ports):
    """A template derives a string even when it reads just one field."""
    if (field["path"] or "copy_from" in field or not field["depends"]
            or any(d["path"] or d["property"] != "value" or d.get("if_present") for d in field["depends"])):
        return
    member = re.fullmatch(rf"\{{\s*({_ID})\s*:\s*(`[^`]*`)\s*,?\s*\}}", expr, re.S)
    text = member[2] if member else expr
    if not re.fullmatch(r"`[^`\\]*`", text):
        return
    paths = re.findall(rf"\$\{{\s*({_ID}(?:\.{_ID})*)\s*\}}", text)
    if len(paths) != text.count("${"):
        return  # Calls, conditionals and computed keys need their own authored relations.
    names = [(p.get("semantic_name") or "").split(".")[-1] for p in ports]
    depends = []
    for path in dict.fromkeys(paths):
        root, *keys = path.split(".")
        if names.count(root) != 1:
            return
        depends.append(dict(input_index=names.index(root), path=keys, property="value"))
    # Literal fragments can occupy real CFG argument slots alongside interpolations.
    depends.extend(d for d in field["depends"] if d["input_index"] < len(ports)
                   and ports[d["input_index"]]["type"] == "literal")
    if {d["input_index"] for d in depends} == {d["input_index"] for d in field["depends"]}:
        field.update(path=[member[1]] if member else [], depends=depends)


def _call_fields(args, field, ports):
    """Narrow a whole argument only when the port names the root, not an earlier projection."""
    if len(args) != len(ports):
        return
    for dep in field["depends"]:
        i = dep["input_index"]
        if i >= len(args) or dep["path"] or dep["property"] != "value":
            continue
        if re.fullmatch(rf"{_ID}(?:\.{_ID})+", args[i]):
            name, *keys = args[i].split(".")
            if (ports[i].get("semantic_name") or "").split(".")[-1] == name:
                dep["path"] = keys


def _array_fields(expr, fields, ports):
    """Match a literal column to a uniform array of one-member objects in the source."""
    from skillflow.cfg.instantiation.activations import _data
    items = _arguments(expr[1:-1]) or ()
    for field in fields:
        copy = field.get("copy_from")
        if not copy or copy["path"] or len(field["path"]) != 1 or copy["input_index"] >= len(ports):
            continue
        values = ports[copy["input_index"]].get("literal_value")
        if not isinstance(values, list) or not values:
            continue
        matches = [item.partition(":")[2] for item in items if item.partition(":")[0].strip() == field["path"][0]]
        if len(matches) != 1:
            continue
        try:
            rows = _data(matches[0])
        except (ValueError, SyntaxError):
            continue
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict) or len(rows[0]) != 1:
            continue
        key, = rows[0]
        if json.dumps(rows) == json.dumps([{key: value} for value in values]):
            field["path"].extend([{"kind": "each"}, key])
            copy["path"] = [{"kind": "each"}]


def refine_fields(ir, unit, inputs):
    """Refine only the whole-output unit, never a partial result or an effect."""
    span = source_span(ir) or {}
    fields = unit["relations"]
    if (ir.get("opcode") != "value" or not span.get("file", "").endswith(_EXTENSIONS)
            or len(unit["outputs"]) != 1 or unit["effects"] or not fields
            or any(f["output"] != unit["outputs"][0] or f["uncertain"] or f.get("needs") or f["property"] != "value" for f in fields)
            or any(p["kind"] != "input" for p in inputs)):
        return
    text = ir["metadata"].get("script_content", "").strip()
    match = re.fullmatch(rf"(?:return\s+|(?:const|let|var)\s+{_ID}\s*=\s*)(.+?)\s*;?", text, re.S)
    call = _parse_call(span, text)
    ports = [ir["inputs"][p["index"]] for p in inputs]
    if call and len(fields) == 1 and not fields[0]["path"]:
        _call_fields(call.args, fields[0], ports)
    if call and len(call.args) == 1 and call.args[0].startswith("{"):
        expr = call.args[0]
    elif match:
        expr = match[1]
    else:
        return
    if len(fields) == 1 and "`" in expr:
        _format_fields(expr, fields[0], ports)
    if expr.startswith("{") and expr.endswith("}") and "[" in expr:
        _array_fields(expr, fields, ports)

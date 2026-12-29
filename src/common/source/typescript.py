"""Translate a frozen TS package to source coordinates shared by the CFG and rules.

The compiler runs once for the complete bundle, never per invocation. No TS symbols
or compiler-internal ids escape this adapter. Node is optional for legacy readers.
"""
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import shutil
import subprocess


TS_FILES = (".ts", ".tsx", ".mts", ".cts")


def source_facts(files):
    """Read-only index for callers using the current source bundle."""
    return _index(files)[0]


def scalar_members(instructions, files):
    """Direct scalar member accesses, keyed by instruction rather than field name."""
    from skillflow.common.source.javascript import direct_member_path

    def key(span, path):
        return span["file"], span["start_line"], span["end_line"], tuple(path)

    members = {}
    for member in source_facts(files)["members"]:
        k = key(member["source"], member["path"])
        members[k] = k not in members and member.get("scalar", False)
    if not members:
        return {}
    result = {}
    for ir, row in instructions.items():
        meta = row.get("metadata", {})
        span = meta.get("source_span")
        if span and len(row["outputs"]) == 1:
            path = direct_member_path(meta.get("script_content", "").strip())
            if path and members.get(key(span, path)):
                result[ir] = path
    return result


def import_binding_span(span, files):
    """A complete group of binding declarations, with no executable neighbours."""
    if not span["file"].endswith(TS_FILES):
        return False
    lo, hi = span["start_line"], span["end_line"]
    statements = _index(files)[1].get(span["file"], ())
    covered = [s for s in statements if s[0] <= hi and s[1] >= lo]
    return bool(covered) and all(lo <= first and last <= hi and bound for first, last, bound in covered)


def _index(files):
    sources = tuple(sorted((f, t) for f, t in files.items() if f.endswith(TS_FILES)
                           or f.rsplit("/", 1)[-1] in {"package.json", "tsconfig.json"}))
    return _extract(sources)


@lru_cache(maxsize=16)
def _extract(sources):
    empty = dict(functions=[], calls=[], conditions=[], members=[]), {}
    if not any(f.endswith(TS_FILES) for f, _ in sources):
        return empty
    node = shutil.which("node")
    if not node:
        return empty
    result = subprocess.run(
        [node, str(Path(__file__).with_name("typescript.cjs"))],
        input=json.dumps(dict(sources)), text=True, capture_output=True, encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode == 2:  # TypeScript isn't installed for this Python installation.
        return empty
    result.check_returncode()
    facts = json.loads(result.stdout)
    statements = facts.pop("module_statements", {})
    return facts, statements


def calls_at(span, files):
    """Calls inside a physical span, in evaluation order (arguments before callee body)."""
    if not span or not span["file"].endswith(TS_FILES):
        return []
    return [c for c in source_facts(files)["calls"]
            if c["source"]["file"] == span["file"]
            and span["start_line"] <= c["source"]["start_line"]
            and c["source"]["end_line"] <= span["end_line"]]


def bind_literal_arguments(record, instruction, files):
    """A literal passed directly at a call is not a storage read.

    Keep operation coordinates so that existing purpose bindings remain valid.
    """
    segments = record.get("segments", ())
    if len(segments) != 1 or segments[0].get("mode") != "local":
        return
    ops = segments[0].get("ops", ())
    if not ops or ops[-1]["op"] not in {"deliver", "call"}:
        return
    reads = {op["output"]: op for op in ops[:-1] if op["op"] == "read"}
    if not reads:
        return
    span = instruction.get("metadata", {}).get("source_span")
    calls = calls_at(span, files)
    args = ops[-1]["inputs"]
    if len(calls) != 1 or calls[0]["source"] != span or len(calls[0]["args"]) != len(args):
        return
    def uses(value, name):
        if isinstance(value, list):
            return sum(uses(x, name) for x in value)
        if not isinstance(value, dict) or value.get("kind") == "literal":
            return 0
        if value.get("kind") == "local":
            return int(value.get("name") == name)
        return sum(uses(x, name) for x in value.values())

    for index, text in calls[0]["strings"]:
        ref = args[index]
        if ref["kind"] == "local" and ref["name"] in reads and uses(record, ref["name"]) == 1:
            op = reads[ref["name"]]
            if set(op) <= {"op", "output", "location", "evidences"}:
                op.pop("location")
                op.update(op="compute", inputs=[], dependencies=[],
                          expression={"expression": {"op": "literal", "value": text}})


def value_at(ir, files):
    """A complete assignment, return, or separately bound inline argument."""
    meta = ir.get("metadata", {})
    span = meta.get("source_span") or ir.get("source")
    if not span or not span["file"].endswith(TS_FILES):
        return
    start = meta.get("value_start")
    if start is None and calls_at(span, files):
        return  # Never turn a same-line invocation into its neighbouring initializer.
    matches = [row for row in source_facts(files).get("values", ())
               if row["source"] == span and (row["start"] == start if start is not None else not row["argument"])]
    if len(matches) == 1:
        return matches[0]["value"]


def bind_value(ir, files):
    """Bind source names to actual ports. Reject a partial object, including unused members."""
    value = value_at(ir, files)
    if not value:
        return
    names = [((p.get("semantic_name") or p.get("identifier") or "").split(".")[-1]
              if p.get("type") == "result" else "") for p in ir["inputs"]]

    def bind(item):
        if "operand" in item:
            name = item["operand"]
            if names.count(name) != 1:
                raise ValueError(name)
            ref = dict(input_index=names.index(name), path=item["path"])
            if item.get("opaque"):
                ref["opaque"] = True
            return ref
        if "parts" in item:
            return dict(parts=[bind(p) for p in item["parts"]])
        if "fields" in item:
            return dict(base=bind(item["base"]) if item.get("base") else None,
                        fields=[(f["key"], bind(f["value"])) for f in item["fields"]])
        if "index" in item:
            return dict(collection=bind(item["collection"]), index=bind(item["index"]))
        return item
    try:
        return bind(value)
    except ValueError:
        return None


def text_sources(ir, files):
    """Ordered literal fragments and real field reads, including repeated interpolation."""
    def walk(value, path):
        if "parts" in value:
            yield dict(path=path, parts=[p for p in value["parts"] if p.get("literal") != ""])
        for key, child in value.get("fields", ()):
            yield from walk(child, [*path, key])
    return list(walk(bind_value(ir, files) or {}, []))


def function_at(span, files):
    if not span or not span["file"].endswith(TS_FILES):
        return None
    matches = [f for f in source_facts(files)["functions"]
               if f["source"]["file"] == span["file"] and f["source"]["start_line"] == span["start_line"]]
    return matches[0] if len(matches) == 1 else None


def signature_requirements(files, source):
    """Return fresh editable rows in the existing FormalRequirement format."""
    declaration = function_at(source, files)
    return deepcopy(declaration["requirements"]) if declaration else None


def signature(fn):
    """Project onto the existing language-neutral declaration used for call binding."""
    from skillflow.common.source.signatures import Signature

    s = fn["source"]
    return Signature(s["file"], s["start_line"], s["end_line"], fn["name"],
                     tuple((p["name"], p["optional"]) for p in fn["params"]),
                     fn["variadic"], fn["body_end"], tuple(p["type"] for p in fn["params"]))

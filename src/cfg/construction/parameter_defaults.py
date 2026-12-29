"""Apply constant JavaScript parameter defaults at their actual binding site."""
import re
from collections import defaultdict

from skillflow.cfg.construction.calls import _runtime_declarations, _signatures, _text
from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.signatures import _EXTENSIONS, _JS_DECLARATION, _JS_NONCODE, _masked_js


def _dedicated(op, values):
    """A single signature value can bind several defaults, with or without literal operands."""
    if (op["opcode"] != "value" or op.get("role") not in (None, "value")
            or op.get("source_actions")):
        return []
    supplied = [(i, v["result"]) for i, v in enumerate(op["inputs"]) if "result" in v]
    literals = [i for i, v in enumerate(op["inputs"]) if "literal" in v]
    if not supplied or len(supplied) != len(op["outputs"]) or len(supplied) + len(literals) != len(op["inputs"]):
        return []
    if any(name not in values for _, name in supplied) or (literals and len(literals) != len(supplied)):
        return []
    rows = []
    for index, (slot, name) in enumerate(supplied):
        row = dict(index=index, input_index=slot, value=values[name])
        if literals:
            if canonical_sha256(op["inputs"][literals[index]]["literal"]) != canonical_sha256(values[name]):
                return []
            row["literal_index"] = literals[index]
        rows.append(row)
    return rows


def prepare_defaults(blocks, owners, bindings, files):
    """Find declaration-local operations and explicit control paths already doing the selection."""
    declarations = defaultdict(list)
    for ref, block in blocks.items():
        root = owners.get(ref)
        if root and bindings[root]["defaults"]:
            declarations[root].append(block)
    pending = {}
    for root, body in declarations.items():
        binding = bindings[root]
        span = binding["source"]
        file = span["file"]
        if not file.endswith(_EXTENSIONS):
            continue
        ordered = any(op["metadata"].get("origin_ref") for op in blocks[root]["operations"])
        site = next(s for s in _signatures(file, files[file], files if ordered else None) if s.first == span["start_line"])
        values = {binding["formals"][d["index"]]: d["value"] for d in binding["defaults"]}
        # A single source line can also contain a body operation (e.g. return !x).
        raw = _JS_NONCODE.sub(_masked_js, _runtime_declarations(file, _text(site.source, files)))
        signature = _JS_DECLARATION.match(raw)
        only_signature = signature and re.fullmatch(r"\s*(?::\s*[\w$., |&\[\]<>]+\s*)?\{?\s*", raw[signature.end():])

        def declaration(item):
            s = item.get("source")
            return (s and s["file"] == file and site.first <= s["start_line"] <= s["end_line"] <= site.last
                    and (s["end_line"] < site.last or only_signature))

        tested, merged, handled = set(), set(), set()
        for b in body:
            end = b["exit"]
            if end["kind"] == "branch" and declaration(end):
                tested.update(v["result"] for v in end["conditions"] if "result" in v)
            for op in b["operations"]:
                if not declaration(op):
                    continue
                if op["metadata"].get("transfer_predecessors"):
                    merged.update(v["result"] for v in op["inputs"] if "result" in v)
                elif rows := _dedicated(op, values):
                    op["metadata"]["parameter_defaults"] = rows
                    handled.update(op["inputs"][row["input_index"]]["result"] for row in rows)
        handled.update(tested & merged)
        if handled:
            binding["defaults_in_body"] = [i for i, name in enumerate(binding["formals"]) if name in handled]
        remaining = [d for d in binding["defaults"] if binding["formals"][d["index"]] not in handled]
        if remaining:
            pending[root] = (site.source, remaining)
    return pending


def bind_public_defaults(blocks, pending, roots):
    """Preserve entry snapshots. Add a pure transfer only on the independent public entry."""
    names = {name for b in blocks.values() for op in b["operations"] for name in op["outputs"]}
    for key, (source, defaults) in pending.items():
        if key not in roots:
            continue
        operations = blocks[key]["operations"]
        receive = operations[0]
        inputs, outputs, rows = [], [], []
        for d in defaults:
            index = d["index"]
            formal = receive["outputs"][index]
            supplied = "supplied." + formal
            while supplied in names:
                supplied = "supplied." + supplied
            names.add(supplied)
            receive["outputs"][index] = supplied
            inputs.append({"result": supplied})
            rows.append(dict(index=len(outputs), value=d["value"]))
            outputs.append(formal)
        ref = "defaults"
        while any(op["ref"] == ref for op in operations):
            ref += "_"
        operations.insert(1, dict(ref=ref, opcode="value", inputs=inputs, outputs=outputs, source=source,
                                  metadata={"parameter_defaults": rows}))

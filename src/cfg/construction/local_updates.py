"""Recognise updates of local values from source declarations and CFG operands."""
from collections import defaultdict

from skillflow.cfg.construction.calls import source_span
from skillflow.common.source.typescript import source_facts


def _site(span):
    return (span["file"], span["start_line"], span["end_line"]) if span else None


def infer_updates(blocks, files):
    """Identify the original local. The reaching version is bound separately."""
    facts = source_facts(files)
    sources = defaultdict(list)
    for row in facts.get("local_updates", ()):
        sources[_site(row["source"])].append(row)
    # A map expanded as a loop has an implicit fresh output array. Its
    # initializer and the member collector share the source opening line.
    heads = {_site(source_span(b["exit"])) for b in blocks if b["exit"]["kind"] == "branch"}
    for call in facts["calls"]:
        if call.get("array_method") and call["callee"] == "map" and call["direct"]:
            span = call["source"]
            start = dict(span, end_line=span["start_line"])
            if _site(start) in heads:
                sources[_site(span)].append(dict(declaration=start, op="append", mapped=True))

    ops = [op for b in blocks for op in b["operations"]]
    producers = {v: op for op in ops for v in op["outputs"]}
    # Keep source-authored version chains and their explicit merges intact.
    users = defaultdict(set)
    for b in blocks:
        for op in [*b["operations"], b["exit"]]:
            if op.get("metadata", {}).get("transfer_predecessors"):
                continue
            for v in op.get("inputs", op.get("conditions", op.get("values", ()))):
                if "result" in v:
                    users[v["result"]].add(id(op))

    found = {}
    for op in ops:
        args = op["inputs"]
        if len(args) not in (2, 3) or op.get("local_entry") or op["opcode"] not in ("value", "other"):
            continue
        seed = args[0].get("result")
        init = producers.get(seed)
        if not init or "external_resource" in args[-1]:
            continue
        matches = [r for r in sources[_site(source_span(op))] if r["declaration"] == source_span(init)]
        if len(matches) != 1:
            continue
        row, = matches
        if row.get("mapped") and init["inputs"] != [{"literal": []}]:
            continue
        if len(args) == 3 and ("field" not in row or args[1] != {"literal": row["field"]}):
            continue
        meta = op.setdefault("metadata", {})
        normal = [v for v in op["outputs"] if v != meta.get("throw_output")]
        if len(normal) > 1 or normal and not users[seed] - {id(op)}:
            continue
        meta["local_update"] = {k: row[k] for k in ("op", "field") if k in row}
        found[id(op)] = seed

    # A source expression may be split into computing an argument and
    # applying it to the very same object. Only the latter commits a version.
    for op in ops:
        seed = found.get(id(op))
        if not seed:
            continue
        rhs = producers.get(op["inputs"][-1].get("result"))
        if found.get(id(rhs)) != seed or source_span(rhs) != source_span(op):
            continue
        del found[id(rhs)]
        transfer = rhs["metadata"].pop("local_update")
        if transfer["op"] == "relate":
            rhs["metadata"]["local_transfer"] = transfer
    return found

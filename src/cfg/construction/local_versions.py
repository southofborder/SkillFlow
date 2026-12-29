"""Resolve a local update like any other result, before copying the function."""
from collections import defaultdict

from skillflow.cfg.construction.exceptions import _name
from skillflow.cfg.construction.calls import _edges


def bind_versions(blocks, updates):
    """Each update maps to its original local result. Split only the value,
    not the control flow. A merge is needed only if different versions reach a use.
    """
    if not updates:
        return
    seeds = set(updates.values())
    graph = {b["ref"]: b for b in blocks}
    occupied = {n for b in blocks for op in b["operations"] for n in [op["ref"], *op["outputs"]]}
    incoming = defaultdict(list)
    for ref, b in graph.items():
        for nxt in _edges(b):
            incoming[nxt].append(ref)

    def fresh(base):
        name = _name(occupied, base)
        occupied.add(name)
        return name

    # Record uses before changing ports. A throwing update does not commit
    # its normal result, but earlier updates on the same path still stand.
    last, failed, uses = {}, {}, []
    for ref, b in graph.items():
        end = b["exit"]
        for op in [*b["operations"], end]:
            preds = op.get("metadata", {}).get("transfer_predecessors")
            inputs = op.get("inputs", op.get("conditions", op.get("values", ())))
            for i, arg in enumerate(inputs):
                seed = arg.get("result")
                if seed in seeds:
                    if preds and i < len(preds):
                        uses.append((arg, ref, seed, preds[i]))
                    elif (ref, seed) in last:
                        arg["result"] = last[ref, seed]
                    else:
                        uses.append((arg, ref, seed, None))
            for name in op.get("outputs", ()):
                if name in seeds:
                    last[ref, name] = name
            if id(op) not in updates:
                continue
            seed = updates[id(op)]
            error = op["metadata"].get("throw_output")
            result = next((v for v in op["outputs"] if v != error), None)
            if result is None:
                result = fresh(seed + ".updated")
                op["outputs"].insert(0, result)
            op["opcode"] = "value"
            if end.get("producer") == op["ref"] and "on_throw" in end:
                failed[ref, seed] = last.get((ref, seed))
            last[ref, seed] = result
    # Work back from actual uses. A provisional entry breaks cycles even
    # when the first consumer is inside the loop, before its header in the file.
    pending, entries, joins, aliases = [], {}, {}, {}

    def entry(ref, seed):
        key = ref, seed
        if not incoming[ref]:
            return seed
        if key not in entries:
            entries[key] = fresh(seed + (".joined" if len(incoming[ref]) > 1 else ".incoming"))
            pending.append(key)
        return entries[key]

    def edge(prev, ref, seed):
        key = prev, seed
        table = failed if key in failed and graph[prev]["exit"]["on_throw"] == ref else last
        return table.get(key) or entry(prev, seed)

    def resolve(value):
        while value in aliases:
            value = aliases[value]
        return value

    for arg, ref, seed, prev in uses:
        arg["result"] = entry(ref, seed) if prev is None else edge(prev, ref, seed)
    while pending:
        ref, seed = pending.pop()
        name = entries[ref, seed]
        values = [edge(p, ref, seed) for p in incoming[ref]]
        joins[name] = ref, seed, values

    # Dropping one trivial join can make an enclosing loop invariant.
    while True:
        count = len(joins)
        for name, (_, seed, values) in list(joins.items()):
            choices = {resolve(v) for v in values} - {name}
            if len(choices) <= 1:
                aliases[name] = next(iter(choices), seed)
                del joins[name]
        if len(joins) == count:
            break

    for arg, *_ in uses:
        arg["result"] = resolve(arg["result"])
    for name, (ref, _, values) in joins.items():
        b = graph[ref]
        first = b["operations"][0] if b["operations"] else b["exit"]
        b["operations"].insert(0, dict(ref=name, opcode="value", source=first["source"],
            inputs=[{"result": resolve(v)} for v in values], outputs=[name],
            metadata={"transfer_predecessors": list(incoming[ref])}))

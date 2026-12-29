"""Compress repeated call coordinates without merging executions."""
from copy import deepcopy

from skillflow.common.llm.prompt_format import compact_json


def _short(name, prefix):
    suffix = name.removeprefix(prefix)
    if suffix.isdecimal() and name == f"{prefix}{int(suffix):03d}":
        return int(suffix)
    return name


def _ports(operands):
    """Abbreviate only canonical program-generated results. Keep literal and resource types."""
    values = []
    for port in operands:
        if port["type"] == "result":
            short = _short(port["identifier"], "result_")
            if isinstance(short, int):
                port = short
        values.append(port)
    return values


def pack_invocations(payload):
    """Factor out repeated source ports, call sites and the terminator's own edges."""
    graph = payload.get("cfg", {})
    if not isinstance(graph, dict) or graph.get("block_prefix") != "block_" or "calls" not in graph:
        return payload
    sites, ports, constants, blocks = {}, [], {}, {}

    def refs(values):
        row = []
        for value in values:
            if isinstance(value, dict):
                key = compact_json(value)
                if key not in constants:
                    ports.append(value)
                    constants[key] = -len(ports)
                value = constants[key]
            row.append(value)
        return row[0] if len(row) == 1 else row

    for name, block in graph["blocks"].items():
        if len(block) != 2:
            return payload
        rows, edges = block
        links = edges
        if len(edges) == 1 and isinstance(edges[0], str):
            links = _short(edges[0], "")
        elif len(edges) == 2 and all(isinstance(e, list) for e in edges):
            targets = [_short(e[0], "") for e in edges]
            labels = [e[1] for e in edges]
            if labels == ["true", "false"]:
                links = targets
            elif labels == ["return", "throw"] and len(rows[-1]) == 6:
                dispatch = rows[-1][-1]
                links = [_short(dispatch["producer"], "ir_"), *targets]
                if dispatch != dict(producer=dispatch["producer"], on_return="block_"+edges[0][0],
                                    on_throw="block_"+edges[1][0]):
                    return payload
                rows = [*rows[:-1], rows[-1][:-1]]
        if not (type(links) is int or isinstance(links, list) and all(type(x) is int for x in links)):
            return payload
        encoded = [links]
        for r in rows:
            if len(r) == 2:
                encoded.append(r)
                continue
            if len(r) != 5:
                return payload
            ir, source, inputs, outputs, context = r
            row = [ir, source, context]
            if inputs or outputs:
                row.append(refs(inputs))
            if outputs:
                row.append(refs(outputs))
            encoded.append(row)
        blocks[name] = encoded
    calls = [[parent, sites.setdefault(site, len(sites)+1)] for parent, site in graph["calls"]]
    return {**payload, "cfg": {**graph, "port_table": ports, "call_sites": list(sites),
                                "blocks": blocks, "calls": calls}}


def expand_invocations(payload):
    graph = payload.get("cfg", {})
    if not isinstance(graph, dict) or "port_table" not in graph:
        return payload
    graph = dict(graph)
    ports, sites = graph.pop("port_table"), graph.pop("call_sites")

    def refs(values):
        return [deepcopy(ports[-n-1]) if n < 0 else n for n in (values if isinstance(values, list) else [values])]

    blocks = {}
    for name, (links, *items) in graph["blocks"].items():
        rows = []
        for r in items:
            if len(r) == 2:
                rows.append(r)
                continue
            ir, source, context, *io = r
            inputs, outputs = (io + [[], []])[:2]
            rows.append([ir, source, refs(inputs), refs(outputs), context])
        if type(links) is int:
            edges = [f"{links:03d}"]
        else:
            labels = ("true", "false")
            if len(links) == 3:
                producer, *links = links
                labels = ("return", "throw")
                rows[-1].append(dict(producer=f"ir_{producer:03d}", on_return=f"block_{links[0]:03d}",
                                     on_throw=f"block_{links[1]:03d}"))
            edges = [[f"{n:03d}", label] for n, label in zip(links, labels)]
        blocks[name] = [rows, edges]
    graph["blocks"] = blocks
    graph["calls"] = [[parent, sites[index-1]] for parent, index in graph["calls"]]
    return {**payload, "cfg": graph}

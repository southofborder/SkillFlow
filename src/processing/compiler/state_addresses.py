"""Address identity within one resource and one observable property."""

from skillflow.cfg.ir.references import cfg_instructions

from skillflow.processing.compiler.calls import _constant_transfer, argument_bindings
from skillflow.cfg.construction.calls import source_span
from skillflow.common.source.typescript import source_facts


def address_keys(cfg, ports, files=None):
    """Group only identical operands and proven value transfers in this CFG."""
    rows = cfg_instructions(cfg)
    producers = {out["identifier"]: (ir, i) for ir in rows.values()
                 for i, out in enumerate(ir["outputs"]) if out["type"] == "result"}
    calls = source_facts(files or {})["calls"]
    joins = [c for c in calls if c.get("path_join")]
    stable_cwd = not any((c["receiver"] == "process" or c["module"] in ("process", "node:process"))
                         and (c.get("imported_name") or c["callee"]) == "chdir" for c in calls)

    def key(value, site, seen=(), path=()):
        kind = value["type"]
        if kind == "literal":
            text = value["literal_value"]
            return ("literal", text) if isinstance(text, str) and not path else ("port", site)
        name = value["identifier"]
        own = (kind, name, *path)
        if kind != "result" or name not in producers or name in seen:
            return own
        ir, slot = producers[name]
        meta, inputs = ir.get("metadata", {}), ir["inputs"]
        call = meta.get("local_call")
        if ir["opcode"] == "local_arguments" and call:
            ref = argument_bindings(ir)[1][slot]
            if ref["kind"] == "literal" and isinstance(ref["value"], str) and not path:
                return ("literal", ref["value"])
            if ref["kind"] == "input":
                root = key(inputs[ref["index"]], name, (*seen, name), path)
                if (root[0] == "literal" or slot in call.get("defaults_in_body", ())
                        or all(d["index"] != slot for d in call["defaults"])):
                    return root
        elif len(inputs) == len(ir["outputs"]) == 1:
            if (ir["opcode"] in {"copy", "local_return"} or meta.get("transfer_predecessors")
                    or ir["opcode"] == "value" and source_span(ir) and _constant_transfer(ir)):
                return key(inputs[0], name, (*seen, name), path)
        span = source_span(ir)
        if span and slot == 0 and ir["opcode"] == "value":
            matches = [c["path_join"]["parts"] for c in joins
                       if c["source"]["file"] == span["file"] and span["start_line"] <= c["source"]["start_line"]
                       and c["source"]["end_line"] <= span["end_line"]
                       and (c["path_join"].get("field"),) == (path or (None,))]
            if len(matches) == 1:
                parts, = matches
                if any(p.get("cwd") for p in parts) and not stable_cwd:
                    return own
                if any("operand" in p for p in parts) and len(parts) != len(inputs):
                    return own
                return ("join", tuple(("cwd",) if p.get("cwd") else ("literal", p["literal"]) if "literal" in p
                                     else key(inputs[i], (name, i), (*seen, name), tuple(p["path"]))
                                     for i, p in enumerate(parts)))
        return own

    return {ir: key(rows[ir]["inputs"][index], (ir, index)) for ir, index in ports.items()}

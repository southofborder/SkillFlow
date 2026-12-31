"""Downstream source rules and instance bindings. All reply coordinates stay executable."""
from collections import defaultdict
from copy import deepcopy

from skillflow.common.llm.instances import _ports, _short
from skillflow.common.llm.prompt_format import compact_json
from skillflow.processing.binding import _layout, remap_control


GUIDE = """When cfg.port_table is present each block is [successors, instruction, ...] in execution order.
Successors: integer = jump, [yes,no] = true/false, [producer IR,normal,exception] = return/throw dispatch,
[] = none shown. Integers naming blocks use block_NNN. Each instruction is [actual IR, definition IR,
call context, inputs?, outputs?]. Omitted ports are empty; one port may be unwrapped. A negative port
-n denotes cfg.port_table[n-1]. A call's second item n denotes
cfg.call_sites[n-1]. Generated jumps remain [IR, context].
Otherwise read cfg.blocks entries as [ordered instructions, successors, optional block constraints].
A successor is a block key or [block key, condition]. Block keys omit the common cfg.block_prefix.
Each instruction is [actual IR ID, definition IR ID (null for itself), inputs, outputs, call context,
optional outcome_dispatch]. Integer ports denote result_NNN, integer instruction and definition IDs denote
ir_NNN (decimal with at least three digits, e.g. 12 is ir_012). Always reply with the full ID.
A 2-item row [IR ID, context] is a generated jump. Definition 'local_return' passes its input to
its output unless ir_semantics specifies a merge. cfg.definitions gives [opcode, source span, details].
Context 0 is the root. cfg.calls[n-1] gives [parent context, source call] of context n.
Use documents.processing.ir_semantics at the actual ID when present, otherwise its definition's rule.
A pair of maps instead of a rule remaps the definition's [merge predecessors, branch targets] between
block keys without cfg.block_prefix. No rule on either ID means no computing operation.
Use the actual instruction_id and exact operation_path in replies. Reuse no runtime values across calls.
"""


def _rule(rule, template, incoming, outgoing, prefix):
    """Only share a changed rule if rebinding its control targets reproduces it exactly."""
    if template is None:
        return rule
    if compact_json(template) == compact_json(rule):
        return None
    bound = deepcopy(template)
    remap_control(bound, incoming, outgoing)
    if compact_json(bound) == compact_json(rule):
        return [{a.removeprefix(prefix): b.removeprefix(prefix) for a, b in group.items()}
                for group in (incoming, outgoing)]
    return rule


def invocation_material(cfg, facts, copies, *, entries=None):
    """Keep the execution graph for Task. Ingress labels only need accesses and their callers."""
    owners, rules = {}, {}
    contexts, calls = {(): 0}, []

    def context(path):
        if path not in contexts:
            calls.append([context(path[:-1]), path[-1]])
            contexts[path] = len(calls)
        return contexts[path]

    at, incoming, outgoing = _layout(cfg)
    prefix = "block_" if all(k.startswith("block_") for k in cfg["blocks"]) else ""
    links = defaultdict(list)
    for edge in cfg["edges"]:
        dst = edge["target_block_id"].removeprefix(prefix)
        test = edge.get("condition_text")
        links[edge["source_block_id"]].append(dst if test is None else [dst, test])

    keep = None
    if entries is not None:
        keep = {v["instruction_id"] for entry in entries.values() for v in entry["accesses"]}
        for b in cfg["blocks"].values():
            for ir in b["instructions"]:
                if ir["opcode"] in {"read", "receive", "call", "local_arguments"}:
                    keep.add(ir["id"])
        keep.update(copies[k] for k in list(keep) if k in copies)

    blocks = {}
    specs = facts["ir_semantics"]
    for block, b in cfg["blocks"].items():
        rows = []
        for ir in b["instructions"]:
            key, meta = ir["id"], ir["metadata"]
            if keep is not None and key not in keep:
                continue
            source = copies.get(key)
            caller = context(tuple(meta.get("call_path", ())))
            op = ir["opcode"]
            if meta.get("local_bridge") and not ir["inputs"] and not ir["outputs"]:
                rows.append([_short(key, "ir_"), caller])
            else:
                if op == "local_return":
                    source = op
                elif not source:
                    details = {k: meta[k] for k in (
                        "formal_requirements", "local_call", "initial_state_from",
                        "optional_context_inputs", "completion", "parameter_defaults", "script_content",
                        "local_summary_gap") if k in meta}
                    if "local_call" in meta and "source_instruction" in meta:
                        details["source_instruction"] = meta["source_instruction"]
                    if len(meta.get("source_actions", ())) > 1:
                        details["source_actions"] = meta["source_actions"]
                    if ir.get("constraints"):
                        details["constraints"] = ir["constraints"]
                    owners[key] = [op, meta.get("source_span"), details]
                # Keep every actual operation target directly copyable in a reply.
                target = key if specs.get(key, {}).get("segments") else _short(key, "ir_")
                row = [target, _short(source, "ir_") if source else None,
                       _ports(ir["inputs"]), _ports(ir["outputs"]), caller]
                if "outcome_dispatch" in meta:
                    row.append(meta["outcome_dispatch"])
                rows.append(row)

            if key not in specs:
                continue
            rule = specs[key]
            if source in specs:
                definition = at[source]
                rule = _rule(rule, specs[source], dict(zip(incoming[definition], incoming[block])),
                             dict(zip(outgoing[definition], outgoing[block])), prefix)
            elif op == "local_return" and len(ir["inputs"]) == 1 and (
                {k: v for k, v in rule.items() if k != "evidences"} ==
                {"output_bindings": [{"output_index": 0, "value": {"kind": "input", "index": 0}}]}):
                continue
            if rule and (source in specs or set(rule) != {"evidences"}):
                rules[key] = rule
        if rows or keep is None:
            record = [rows, links[block] if keep is None else []]
            if b.get("constraints"):
                record.append(b["constraints"])
            blocks[block.removeprefix(prefix)] = record
    graph = {k: v for k, v in cfg.items() if k not in {"blocks", "edges"}}
    graph.update(block_prefix=prefix, definitions=owners, calls=calls, blocks=blocks)
    return graph, {**facts, "ir_semantics": rules}


def correction_view(payload, records, diagnostics=()):
    """Show selected accesses or operations with their producers and consumers."""
    cfg = payload.get("cfg", {})
    if not records or "block_prefix" not in cfg:
        return payload
    targets = set()
    entries = payload.get("entry_catalogue", {})
    for record in records.values():
        if not isinstance(record, dict):
            return payload
        if isinstance(record.get("entry_id"), str) and record["entry_id"] in entries:
            targets.update(a["instruction_id"] for a in entries[record["entry_id"]]["accesses"])
        elif isinstance(record.get("instruction_id"), str):
            targets.add(record["instruction_id"])
        elif isinstance(record.get("target"), dict) and isinstance(record["target"].get("instruction_id"), str):
            targets.add(record["target"]["instruction_id"])
        elif "requirement_id" in record:
            local = {r["target"]["instruction_id"] for d in diagnostics if d["code"] == "observation_gap"
                     and d["context"]["requirement_id"] == record["requirement_id"]
                     for group in ("components", "missing_facts") for r in d["context"][group]
                     if "instruction_id" in r["target"]}
            for name in ("bindings", "reviewed"):
                if isinstance(items := record.get(name), list):
                    for item in items:
                        match item:
                            case {"target": {"instruction_id": str(instruction)}}:
                                local.add(instruction)
            if not local:
                return payload
            targets.update(local)
        else:
            return payload

    for site in payload.get("output_sites", ()):
        if site.get("instruction_id") in targets:
            targets.update(source for _, source, _ in site.get("components", ()))

    def key(value):
        return f"ir_{value:03d}" if type(value) is int else value

    rows = {key(r[0]): (b, r) for b, (instructions, *_) in cfg["blocks"].items() for r in instructions}
    if not targets <= rows.keys():
        return payload
    selected = {rows[t][0] for t in targets}

    def results(row):
        return {p if isinstance(p, int) else p["identifier"] for side in row[2:4] for p in side
                if isinstance(p, int) or p.get("type") == "result"}

    used = set().union(*(results(rows[t][1]) for t in targets))
    selected.update(b for b, row in rows.values() if used.intersection(results(row)))
    blocks = {k: b for k, b in cfg["blocks"].items() if k in selected}
    keep = {key(v) for b in blocks.values() for r in b[0] for v in r[:2]}
    facts = payload["documents"]["processing"]
    rules = {k: v for k, v in facts["ir_semantics"].items() if k in keep}
    definitions = {k: v for k, v in cfg["definitions"].items() if k in keep}
    return {**payload, "cfg": {**cfg, "blocks": blocks, "definitions": definitions},
            "documents": {"processing": {**facts, "ir_semantics": rules}}}

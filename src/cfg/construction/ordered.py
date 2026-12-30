"""Compile the same ordered source instructions for prose, scripts and mixed calls.

Labels address control targets, not physical blocks. Data references keep their
identity when a source region is cut at a handler, an acquisition or a call.
"""
from copy import deepcopy

from skillflow.cfg.construction.facts import instruction_ref
from skillflow.cfg.construction.calls import local_target


def _span(value):
    if isinstance(value, list) and len(value) in (2, 3):
        return dict(file=value[0], start_line=value[1], end_line=value[-1])
    return value


def _locate_transfers(blocks, unlocated):
    """An empty arm inherits its control source. A pure join cites the
    incoming transfers, never an unrelated expression that follows it.
    """
    from skillflow.common.validation import StructuralValidationError

    ends = {b["ref"]: b["exit"] for b in blocks}
    incoming = {}
    for ref, end in ends.items():
        for arm in end.get("arms", []):
            incoming.setdefault(arm["target"], []).append(ref)
        if end["kind"] == "jump":
            incoming.setdefault(end["target"], []).append(ref)

    def origin(refs):
        # A single bypass block can be the false arm of several tests.
        # Follow only source-free transfers and keep all controlling sites.
        todo, seen, spans = list(refs), set(), []
        while todo:
            ref = todo.pop()
            if ref in seen:
                continue
            seen.add(ref)
            end = ends.get(ref)
            if not end:
                return
            span = end["source"]
            if not span and end["kind"] == "jump" and ref in incoming:
                todo.extend(incoming[ref])
            elif isinstance(span, dict) and {"file", "start_line", "end_line"} <= span.keys():
                spans.append(span)
            else:
                return
        if spans and all(s["file"] == spans[0]["file"] for s in spans):
            return dict(file=spans[0]["file"], start_line=min(s["start_line"] for s in spans),
                        end_line=max(s["end_line"] for s in spans))

    missing = []
    for index, op in unlocated:
        if len(op["outputs"]) == 1 and op["opcode"] == "value" and "on_throw" not in op["metadata"]:
            op["source"] = origin(op["metadata"].get("transfer_predecessors", ()))
        if not op["source"]:
            missing.append(dict(code="source_required", path=f"/instructions/{index}/source",
                                message="Give the physical source [file, first line, optional last line] for this action."))
    if missing:
        raise StructuralValidationError(missing)
    for ref, end in ends.items():
        if not end["source"] and end["kind"] == "jump":
            end["source"] = origin([ref])


def edit_rows(value, patch):
    from skillflow.common.validation import structural_error
    rows = value["instructions"]
    edits = {}
    for i, edit in enumerate(patch.get("edits", ())):
        index = edit.get("index")
        if (type(index) is not int or not 0 <= index < len(rows) or index in edits
                or not isinstance(edit.get("rows"), list)):
            raise structural_error("ordered_edit", f"/edits/{i}", "Use each original index once with replacement rows.")
        edits[index] = edit["rows"]
    result = [row for i, old in enumerate(rows) for row in edits.get(i, [old])]
    return dict(entry=patch.get("entry", value.get("entry")), instructions=result + patch.get("append", []))


def source_errors(value, assembly):
    """Translate compiler diagnostics on generated regions back to source actions."""
    positions = {}
    for i, row in enumerate(value["instructions"]):
        if "label" in row:
            label = row["label"]
            positions[label] = i
        elif "ref" in row:
            positions[instruction_ref(label, row["ref"])] = i
        else:
            positions[instruction_ref(label)] = i
    errors = []
    blocks = assembly.facts["blocks"]
    for gap in assembly.gaps:
        parts = gap["path"].strip("/").split("/")
        key = None
        if parts[0] == "blocks" and len(parts) >= 2 and parts[1].isdigit() and int(parts[1]) < len(blocks):
            b = blocks[int(parts[1])]
            key = b.get("ref")
            if parts[2:3] == ["exit"]:
                key = b["exit"].get("metadata", {}).get("origin_ref", instruction_ref(key))
            elif len(parts) >= 4 and parts[2] == "operations" and parts[3].isdigit() and int(parts[3]) < len(b["operations"]):
                op = b["operations"][int(parts[3])]
                key = op.get("metadata", {}).get("origin_ref", key)
        if key in positions:
            gap = dict(gap, path=f"/instructions/{positions[key]}")
        errors.append(gap)
    return errors


def _operand(value):
    return {"result": value} if isinstance(value, str) else value


def _finish(row, source):
    if "jump" in row:
        return dict(kind="jump", target=row["jump"], source=source)
    if "branch" in row:
        return {"kind": "branch", "source": source,
                "conditions": [_operand(row["branch"])],
                "if": {"input_index": 0, "test": "truthy"},
                "arms": [{"target": row[key], "condition": label}
                         for key, label in (("then", "true"), ("else", "false"))]}
    if "return" in row or "throw" in row:
        throwing = "throw" in row
        values = row["throw" if throwing else "return"]
        return dict(kind="return", source=source, values=[_operand(x) for x in values],
                    metadata={"completion": "throw"} if throwing else {})


def _header(block, header, source, files):
    from skillflow.common.source.typescript import function_at
    from skillflow.cfg.construction.signature_bindings import bind_requirements
    from skillflow.common.source.signatures import _EXTENSIONS
    site = function_at(source, files) if source["file"].endswith(_EXTENSIONS) else None
    params = header.get("params")
    if params is None:
        params = [f"{block['ref']}.{p['name']}" for p in site["params"]] if site else []
    public = site["public"] if site else header.get("public", False)
    block["function"] = dict(source=source, public=public, requirements=bind_requirements(files, source, []))
    if not params:
        return
    ref = block["ref"]
    # The structure owns ordered ports. Positional obligations come from the
    # declaration. A named prose port alone never proves required presence.
    optional = {i for i, p in enumerate(site["params"]) if p["optional"]} if site else set()
    inputs = []
    for i, name in enumerate(params):
        key = name.removesuffix("?")
        if i in optional or name.endswith("?") or (not site and not source["file"].endswith((*_EXTENSIONS, ".py"))):
            key += "?"
        inputs.append({"context_key": key if key.startswith(ref + ".") else f"{ref}.{key}"})
    block["operations"].append(dict(ref="params", opcode="receive", inputs=inputs, outputs=params, source=source,
        metadata={"origin_ref": instruction_ref(ref, "params")}))


def _action(row, source, label):
    ref = row["ref"]
    inputs = [_operand(x) for x in row.get("inputs", [])]
    outputs = list(row.get("outputs", []))
    meta = {"origin_ref": instruction_ref(label, ref)}
    if any("from" in x for x in inputs):
        meta["transfer_predecessors"] = [x.pop("from") for x in inputs]
    target = row.get("local_entry")
    context = bool(inputs) and all("context_key" in x for x in inputs)
    opcode = "call" if target else "receive" if context else "value" if outputs else "other"
    if "call_index" in row:
        meta["call_index"] = row["call_index"]
    if row.get("on_throw"):
        meta["on_throw"] = row["on_throw"]
    if row.get("error"):
        meta["throw_output"] = row["error"]
        if row["error"] not in outputs:
            outputs.append(row["error"])
    op = dict(ref=ref, inputs=inputs, outputs=outputs, source=source, opcode=opcode, metadata=meta)
    if target:
        op["local_entry"] = target
    return op


def ordered_facts(value, files):
    """Translate label/operation/terminator rows into the established CFG protocol."""
    from skillflow.cfg.construction.exceptions import complete_failure_routes
    from skillflow.cfg.construction.python_handlers import complete_python_routes
    from skillflow.cfg.construction.local_updates import infer_updates
    from skillflow.cfg.construction.local_versions import bind_versions
    from skillflow.cfg.instantiation.collections import carry_loop_values
    from skillflow.cfg.construction.arguments import bind_source_arguments
    rows = deepcopy(value["instructions"])
    unlocated = []
    catalogue = entry_catalogue(files)
    blocks = []
    current = None
    last = None
    for index, row in enumerate(rows):
        try:
            source = _span(row.get("source"))
            if "label" in row:
                if current is not None and "exit" not in current:
                    if "function" in row or row["label"] in catalogue:
                        raise ValueError("Terminate the preceding function explicitly before this entry")
                    current["exit"] = dict(kind="jump", target=row["label"], source=last)
                current = dict(ref=row["label"], source_kind="normal", operations=[])
                blocks.append(current)
                if row["label"] in catalogue:
                    source = catalogue[row["label"]]["source"]
                    _header(current, row.get("function", {}), source, files)
                elif "function" in row:
                    _header(current, row["function"], source, files)
                last = source
                continue
            if current is None or "exit" in current:
                raise ValueError("Start this region with a label")
            last = source or last
            exit_row = _finish(row, last)
            if exit_row:
                current["exit"] = exit_row
            else:
                op = _action(row, source, current["ref"])
                current["operations"].append(op)
                if not source:
                    unlocated.append((index, op))
        except (KeyError, IndexError, AttributeError, TypeError, ValueError) as error:
            raise ValueError(f"instructions/{index}: {error}") from error
    if not blocks or "exit" not in blocks[-1]:
        raise ValueError("The last region needs a return, throw, jump or branch")
    _locate_transfers(blocks, unlocated)
    facts = dict(entry=value.get("entry", blocks[0]["ref"]), blocks=blocks)
    bind_source_arguments(blocks, files)
    bind_local_targets(facts, files)
    split_context_entries(facts)
    complete_failure_routes(facts, files)
    complete_python_routes(facts, files)
    bind_versions(facts["blocks"], infer_updates(facts["blocks"], files))
    carry_loop_values(facts)
    return facts


def bind_local_targets(facts, files):
    """Use a uniquely resolved package declaration, never a text/name coincidence."""
    from skillflow.common.source.typescript import calls_at, function_at
    definitions, typed = {}, {}
    for b in facts["blocks"]:
        if h := b.get("function"):
            span = h["source"]
            definitions[span["file"], span["start_line"]] = b["ref"]
            if site := function_at(span, files):
                typed[site["id"]] = b["ref"]
    candidates = {}
    constants = {op["outputs"][0]: op for b in facts["blocks"] for op in b["operations"]
                 if op["opcode"] == "value" and not op["inputs"] and len(op["outputs"]) == 1}
    for b in facts["blocks"]:
        for op in b["operations"]:
            if op["opcode"] == "receive" or "value_start" in op["metadata"] or op["metadata"].get("transfer_predecessors"):
                continue
            span = op["source"]
            if not isinstance(span, dict):
                continue
            calls = calls_at(span, files)
            selected = op["metadata"].get("call_index")
            if selected is not None and calls:
                if type(selected) is not int or not 0 <= selected < len(calls):
                    raise ValueError(f"{op['ref']} has no invocation at call_index {selected}")
                calls = [calls[selected]]
            if calls:
                if len(calls) == 1 and calls[0]["direct"] and calls[0]["source"] == span:
                    call = calls[0]
                    ports = op["inputs"]
                    if call["receiver"] and ports and ports[0].get("external_resource") == call["receiver"]:
                        ports = ports[1:]
                    if len(ports) == len(call["args"]):
                        for index, text in call["strings"]:
                            if isinstance(ports[index].get("literal"), str):
                                ports[index]["literal"] = text
                matched = [c for c in calls if c["target"] in typed
                           and (c["direct"] or selected is not None or op.get("local_entry"))
                           and len(c["args"]) == len(op["inputs"])]
                if len(matched) != 1:
                    continue
                call, = matched
                for i in call["undefined_args"]:
                    # An explicit undefined still occupies an argument slot. Only
                    # bind its own scalar producer, never a variable used by it.
                    producer = constants.get(op["inputs"][i].get("result"))
                    if producer and producer["source"] in (span, call["arg_sources"][i]["source"]):
                        producer["metadata"]["value_kind"] = "undefined"
                target = typed[call["target"]]
                key = (span["file"], call["start"])
            elif site := local_target(span, files):
                target = definitions.get((site.file, site.first))
                key = (span["file"], span["start_line"], target)
            else:
                continue
            if target:
                candidates.setdefault(key, []).append((op, target))
    for rows in candidates.values():
        if any(op.get("local_entry") for op, _ in rows):
            continue
        identified = [(op, target) for op, target in rows if "call_index" in op["metadata"]] or rows
        if len(identified) == 1:
            (op, target), = identified
            op.update(local_entry=target, opcode="call")


def split_context_entries(facts):
    """Keep raw context ports at dedicated entry sites required by the IR.

    Reads and responses are recorded by the operation that obtains them.
    They do not interrupt a straight line. The tail owns the original exit.
    """
    tails, blocks = {}, []
    occupied = {b["ref"] for b in facts["blocks"]}
    for b in facts["blocks"]:
        ref = b["ref"]
        if b["source_kind"] != "normal":
            blocks.append(b)
            continue
        groups = []
        for op in b["operations"]:
            kind = ("context" if op["opcode"] == "receive" and op["inputs"] and
                    all("context_key" in x for x in op["inputs"]) else "normal")
            if not groups or groups[-1][0] != "normal" or kind != "normal":
                groups.append((kind, []))
            groups[-1][1].append(op)
        if len(groups) < 2:
            if groups:
                b["source_kind"] = groups[0][0]
            blocks.append(b)
            continue
        end = b["exit"]
        end.setdefault("metadata", {}).setdefault("origin_ref", instruction_ref(ref))
        for i, (kind, ops) in enumerate(groups):
            if i:
                name = f"{ref}.part{i}"
                while name in occupied:
                    name += "_"
                occupied.add(name)
                blocks[-1]["exit"] = dict(kind="jump", target=name, source=blocks[-1]["operations"][-1]["source"],
                                          metadata={"origin_ref": "/synthetic/" + name})
                b = dict(ref=name, exit=end)
            b.update(operations=ops, source_kind=kind)
            blocks.append(b)
        tails[ref] = blocks[-1]["ref"]
    for block in blocks:
        for op in block["operations"]:
            meta = op.get("metadata", {})
            if preds := meta.get("transfer_predecessors"):
                meta["transfer_predecessors"] = [tails.get(p, p) for p in preds]
    facts["blocks"] = blocks

def entry_catalogue(files):
    from skillflow.common.source.typescript import source_facts
    from skillflow.cfg.construction.declarations import declarations
    facts = source_facts(files)
    by_line = {(s["source"]["file"], s["source"]["start_line"], s["name"]): s for s in facts["functions"]}
    result = {}
    for site, public in sorted(declarations(files), key=lambda p: (p[0].file, p[0].first, p[0].name)):
        match = by_line.get((site.file, site.first, site.name))
        if match:
            result[f"f{len(result) + 1}"] = match
    return result



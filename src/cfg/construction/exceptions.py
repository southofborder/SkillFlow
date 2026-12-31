"""Compile each potential interruption to the existing control and case semantics.

The ordered front end calls complete_failure_routes before function expansion.
A successful field rule can then serve all outcomes of a single protected action."""
from __future__ import annotations

from collections import defaultdict

from skillflow.cfg.construction.facts import instruction_ref
from skillflow.cfg.instantiation.activations import _reachable, throws
from skillflow.cfg.instantiation.collections import move_loop_predecessor
from skillflow.common.source.typescript import calls_at, source_facts


def _operation(call, op, addressed):
    """One real invocation can share a line with argument construction and projection."""
    if op.get("local_entry"):
        return "call" if call.get("target") else None
    if call.get("target"):
        return None
    if call.get("fallible_value") and op["opcode"] == "value":
        return "value"
    method = call["callee"] if call.get("receiver") else call.get("imported_name") or call["callee"]
    # These language/runtime contracts need no third-party signature.
    if call.get("module") in ("fs", "node:fs", "fs/promises", "node:fs/promises"):
        if method.startswith(("read", "stat", "lstat", "access", "exists", "realpath")):
            return "read"
        if method.startswith(("write", "append", "mkdir", "rename", "unlink", "rm", "copy")):
            return "write"
    if call.get("receiver") == "JSON" and method in ("parse", "stringify"):
        return "value"
    if call.get("construct") and call.get("direct"):
        return "call" if op["opcode"] == "call" or call.get("module") else "value"
    # A direct imported invocation can block initialization or construction
    # synchronously. Its address distinguishes it from building arguments.
    if call.get("awaited") or (call.get("module") and call.get("direct")
                              and (not call.get("owner") or addressed)):
        return "call"
    if op["opcode"] in ("call", "read", "write"):
        return op["opcode"]


def _source_sites(blocks, files):
    """Match syntax to the action that consumes arguments, never to a same-line copy."""
    from skillflow.common.source.javascript import direct_member_path
    from skillflow.cfg.construction.calls import _text, projection_inputs, source_call
    from skillflow.common.source.typescript import import_binding_span
    # An imported address may be supplied directly or by its own binding read.
    imports = {out for b in blocks.values() for op in b["operations"]
               if op["outputs"] and op.get("source") and import_binding_span(op["source"], files)
               for out in op["outputs"]}
    # A binding read may be anchored at the invocation rather than the
    # declaration. Count its result as an address only in the receiver slot.
    handles = {(op["source"]["file"], op["source"]["start_line"], op["outputs"][0])
               for b in blocks.values() for op in b["operations"] if op.get("source")
               and len(op["outputs"]) == len(op["inputs"]) == 1 and "external_resource" in op["inputs"][0]}
    candidates = defaultdict(list)
    members = defaultdict(dict)
    for member in source_facts(files)["members"]:
        if "catch" in member:
            s = member["source"]
            members[s["file"], s["start_line"], s["end_line"]][tuple(member["path"])] = member
    for b in blocks.values():
        for op in b["operations"]:
            if op["opcode"] == "receive" or "value_start" in op.get("metadata", {}) or op.get("metadata", {}).get("transfer_predecessors"):
                continue
            span = op["source"]
            calls = calls_at(span, files)
            meta = op.get("metadata", {})
            selected = meta.get("call_index")
            if not calls and op["opcode"] == "value" and len(op["outputs"]) == 1 and span:
                source = members.get((span["file"], span["start_line"], span["end_line"]))
                if source:
                    path = direct_member_path(_text(span, files))
                    item = source.get(tuple(path))
                    if item and projection_inputs(op["inputs"], path):
                        candidates[span["file"], item["start"]].append(((), b, op, "value", item))
            for i, call in enumerate(calls):
                if selected is not None and i != selected:
                    continue
                inputs = op["inputs"]
                first = inputs[0].get("result") if inputs else None
                handle = (span["file"], span["start_line"], first) in handles
                via_import = bool(call.get("module") and (first in imports or
                                  handle and len(inputs) == len(call["args"]) + 1))
                values = sum("external_resource" not in v for v in inputs) - int(via_import)
                addressed = values < len(inputs)
                role = _operation(call, op, addressed)
                if not role:
                    continue
                source = call["source"]
                name = meta.get("method", "").split(".")[-1]
                if name and name != call["callee"]:
                    continue
                # A construction nested in an aggregate computation does not
                # make the returned aggregate the constructed object.
                if call["construct"] and source != span and selected is None and op["opcode"] != "call":
                    continue
                dynamic = role == "call" and not call["construct"] and call["receiver"] and not call.get("module")
                protected = bool(meta.get("on_throw") or b["exit"].get("producer") == op["ref"])
                expects_address = (role in ("read", "write") or call["construct"]
                                   or role == "call" and bool(call.get("module")))
                flags = (selected is not None, bool(name), op.get("local_entry") is not None,
                         op["opcode"] == role and role != "value", source == span,
                         addressed == expects_address,
                         bool(op["outputs"]) == (role != "write"),
                         values == len(call["args"]) + int(bool(dynamic)), protected)
                candidates[source["file"], call["start"]].append((flags, b, op, role, call))
    result = {}
    for rows in candidates.values():
        if len(rows) > 1:
            # Destructuring can have the same arity as the invocation. A
            # selection from its raw result belongs only to the normal path.
            parsed = source_call(rows[0][4]["source"], files)
            if parsed and parsed.path:
                results = {out for _, _, op, _, _ in rows for out in op["outputs"]}
                rows = [r for r in rows if not (projection_inputs(r[2]["inputs"], parsed.path)
                        and r[2]["inputs"][0].get("result") in results)]
                if not rows:
                    continue
        best = max(row[0] for row in rows)
        selected = [r for r in rows if r[0] == best]
        if len(selected) > 1:
            # A nested call of plain variables can precede a same-line
            # test of its result. Computed arguments instead precede their call.
            call = selected[0][4]
            nested = not call.get("direct", True) and all(a.isidentifier() for a in call["args"])
            results = {out for _, _, op, _, _ in selected for out in op["outputs"]}
            if nested:
                used = {v.get("result") for r in selected for v in r[2]["inputs"]}
                selected = [r for r in selected if used.intersection(r[2]["outputs"])]
            else:
                selected = [r for r in selected if any(v.get("result") in results for v in r[2]["inputs"])]
        if len(selected) != 1:
            continue
        _, b, op, role, call = selected[0]
        result.setdefault(id(op), []).append((role, call))
    # Several pure conversions may contribute to one returned value. When
    # unwinding is identical they have the same observable failure boundary.
    def shared_boundary(matches):
        first = matches[0][1]
        return all(role == "value" and call.get("fallible_value") and
                   all(call.get(k) == first.get(k) for k in ("catch", "finally"))
                   for role, call in matches)
    return {k: matches[0] for k, matches in result.items() if len(matches) == 1 or shared_boundary(matches)}


def _catch_target(blocks, source, op):
    choices = []
    for b in blocks.values():
        first = (b["operations"] or [b["exit"]])[0]["source"]
        if (first["file"] == source["file"] and source["start_line"] <= first["start_line"]
                and first["end_line"] <= source["end_line"] and op not in b["operations"]):
            choices.append((first["start_line"], b["ref"]))
    choices.sort()
    if not choices or (len(choices) > 1 and choices[0][0] == choices[1][0]):
        raise ValueError(f"Set on_throw on {op['ref']} to the handler beginning at {source}.")
    return choices[0][1]


def _name(occupied, base):
    name = base
    while name in occupied:
        name += "_"
    return name


def _exception_inputs(blocks, catches):
    """Bind a referenced catch variable to the actual incoming raised values."""
    outputs = {name for b in blocks.values() for op in b["operations"] for name in op["outputs"]}
    for (target, name), producers in catches.items():
        if not name or name in outputs or target not in blocks:
            continue
        uses = (p for b in _reachable(target, blocks) for item in [*b["operations"], b["exit"]]
                for k in ("inputs", "conditions", "values") for p in item.get(k, []))
        if not any(p.get("result") == name for p in uses):
            continue
        if len(producers) == 1:
            producers[0]["metadata"]["throw_output"] = name
            producers[0]["outputs"].append(name)
            outputs.add(name)
            continue
        predecessors = {id(b["operations"][-1]): b["ref"] for b in blocks.values() if b["operations"]}
        ports, refs = [], []
        for op in producers:
            ref = predecessors[id(op)]
            port = _name(outputs, ref + ".raised")
            outputs.add(port)
            op["outputs"].append(port)
            op["metadata"]["throw_output"] = port
            refs.append(ref)
            ports.append({"result": port})
        handler = blocks[target]
        span = (handler["operations"] or [handler["exit"]])[0]["source"]
        handler["operations"].insert(0, dict(ref=_name({a["ref"] for a in handler["operations"]}, "caught"),
            opcode="value", source=span, inputs=ports, outputs=[name], metadata={"transfer_predecessors": refs}))
        outputs.add(name)


def _resume_throws(blocks):
    """A cleanup can raise a new value or resume the original exception.

    Route the latter only when the same handler explicitly binds that
    value to this predecessor. Bare and escaping throws remain exits.
    """
    handlers = defaultdict(set)
    for block in blocks.values():
        end = block["exit"]
        if end["kind"] == "outcome_dispatch":
            handlers[end["on_return"]].add(end["on_throw"])
    for ref, targets in handlers.items():
        if len(targets) != 1 or ref not in blocks:
            continue
        target, = targets
        end = blocks[ref]["exit"]
        if (end["kind"] != "return" or end.get("metadata", {}).get("completion") != "throw"
                or len(end["values"]) != 1 or "result" not in end["values"][0]):
            continue
        for op in blocks.get(target, {}).get("operations", ()):
            preds = op.get("metadata", {}).get("transfer_predecessors", ())
            if len(preds) == len(op["inputs"]) and preds.count(ref) == 1 and (
                    op["inputs"][preds.index(ref)] == end["values"][0]):
                blocks[ref]["exit"] = dict(kind="jump", source=end["source"], target=target)
                break


def complete_failure_routes(facts, files):
    """Lower optional on_throw and inferred failure sites in one ordered graph.

    The existing inliner already forwards unhandled *local* exceptions directly
    to the caller. Insert a dispatch at local calls only when there is a handler.
    """
    blocks = {b["ref"]: b for b in facts["blocks"]}
    if len(blocks) != len(facts["blocks"]):
        raise ValueError("Each control label must identify one region.")
    owners = {b["ref"]: root for root, bb in blocks.items() if bb.get("function")
              for b in _reachable(root, blocks)}
    sites = _source_sites(blocks, files)
    exits, planned, moved = {}, {}, {}
    local_handlers, catches, callers = [], defaultdict(list), defaultdict(set)
    escaping = set()
    for b in blocks.values():
        end = b["exit"]
        root = owners.get(b["ref"], facts["entry"])
        if end["kind"] == "return" and throws(end, files):
            escaping.add(root)
        for op in b["operations"]:
            meta = op.setdefault("metadata", {})
            target = meta.pop("on_throw", None)
            routed = end["kind"] == "outcome_dispatch" and end["producer"] == op["ref"]
            if id(op) in sites:
                role, call = sites[id(op)]
                if "role" not in op and op["opcode"] in ("value", "other"):
                    op["opcode"] = role
                constructor = call.get("construct") and call.get("direct")
                if constructor:
                    meta["constructed_object"] = True
                caught = call.get("catch")
                resource = role in ("read", "write") and (call.get("imported_name") or call["callee"]) != "existsSync"
                must_route = (call.get("awaited") or constructor or resource or role == "value"
                              or role == "call" and call.get("direct") and call.get("module"))
                if (op.get("local_entry") and caught and not (routed or target)
                        and (call["awaited"] or not call.get("async"))):
                    local_handlers.append((b, op, call))
                    continue
                if not op.get("local_entry") and must_route and not (target or routed):
                    if call.get("finally") and not caught:
                        raise ValueError(f"Set on_throw on {op['ref']} to the exceptional cleanup path.")
                    target = _catch_target(blocks, caught, op) if caught else "propagate"
                if caught and target and target != "propagate" and not meta.get("throw_output"):
                    catches[target, call.get("error")].append(op)
            if op.get("local_entry") and not routed and target in (None, "propagate"):
                callers[op["local_entry"]].add(root)
                continue
            if not target and not routed:
                continue
            if not op.get("local_entry"):
                meta["protected_action"] = True
            if not routed:
                planned[id(op)] = target
                if target == "propagate":
                    escaping.add(root)
    # Implicit unwinding already joins a nested call's exceptions to its caller.
    # Only split a caught local call when the definition can actually escape.
    todo = list(escaping)
    while todo:
        for parent in callers[todo.pop()] - escaping:
            escaping.add(parent)
            todo.append(parent)
    for b, op, call in local_handlers:
        if op["local_entry"] in escaping:
            target = planned[id(op)] = _catch_target(blocks, call["catch"], op)
            if not op["metadata"].get("throw_output"):
                catches[target, call.get("error")].append(op)
    selected = [(b, op, planned[id(op)]) for b in blocks.values() for op in b["operations"] if id(op) in planned]
    for b, op, target in reversed(selected):
        if target == "propagate":
            if op.get("local_entry"):
                continue
            root = owners.get(b["ref"], facts["entry"])
            if root not in exits:
                key = exits[root] = _name(blocks, root + ".throw")
                blocks[key] = {"ref": key, "source_kind": "normal", "operations": [],
                               "exit": {"kind": "return", "metadata": {"completion": "throw"},
                                        "source": op["source"], "values": []}}
            target = exits[root]
        tail = b["exit"]
        index = b["operations"].index(op) + 1
        remaining = b["operations"][index:]
        if not remaining and tail["kind"] == "jump" and tail["target"] != target:
            resume = tail["target"]
        else:
            resume = _name(blocks, b["ref"] + ".after." + op["ref"])
            blocks[resume] = {"ref": resume, "source_kind": "normal", "operations": remaining, "exit": tail}
            for row in [*remaining, tail]:
                original = instruction_ref(b["ref"], row.get("ref"))
                row.setdefault("metadata", {}).setdefault("origin_ref", original)
                moved[instruction_ref(resume, row.get("ref"))] = row["metadata"]["origin_ref"]
            move_loop_predecessor(blocks, b["ref"], resume)
            b["operations"] = b["operations"][:index]
        b["exit"] = {"kind": "outcome_dispatch", "producer": op["ref"], "source": op["source"],
                     "on_return": resume, "on_throw": target}
    _exception_inputs(blocks, catches)
    _resume_throws(blocks)
    facts["blocks"] = list(blocks.values())
    return moved

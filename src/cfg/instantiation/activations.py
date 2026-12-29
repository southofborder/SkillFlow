"""Connect source-backed direct calls to one authored CFG body per declaration."""
from __future__ import annotations

import ast
from collections import defaultdict
from copy import deepcopy
import re

from skillflow.common.llm.recording import canonical_sha256

from skillflow.cfg.instantiation.continuations import _rename_block
from skillflow.common.source.signatures import _JS_DECLARATION, _JS_NONCODE, _masked_js, _parameter_parts
from skillflow.cfg.construction.facts import instruction_ref
from skillflow.cfg.construction.calls import (
    ARGUMENTS, _arguments, _body_owner, _edges, _role_for_op, _runtime_declarations, _text,
    local_target, source_call, source_span,
)
from skillflow.common.source.javascript import _ID


def _data(text):
    """Read a static JSON-like argument or default. Never evaluate a source expression."""
    text = text.strip()
    if text.startswith("{") and text.endswith("}"):
        fields = _arguments(text[1:-1])
        if fields is None:
            raise ValueError
        result = {}
        for value in fields:
            key, _, item = value.partition(":")
            if not re.fullmatch(_ID, key.strip()):
                raise ValueError
            result[key.strip()] = _data(item)
        return result
    if text.startswith("[") and text.endswith("]"):
        items = _arguments(text[1:-1])
        if items is None:
            raise ValueError
        return [_data(item) for item in items]
    if text in {"true", "false", "null"}:
        return {"true": True, "false": False, "null": None}[text]
    if not re.fullmatch(r'''-?\d+(?:\.\d+)?|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"''', text):
        raise ValueError
    return ast.literal_eval(text)


def _defaults(site, files):
    raw = _text(site.source, files)
    masked = _JS_NONCODE.sub(_masked_js, _runtime_declarations(site.file, raw))
    m = _JS_DECLARATION.match(masked)
    if not m:
        return {}
    parts = _parameter_parts(m["params"])
    if not parts or len(parts) != len(site.parameters):
        return {}
    values = {}
    start = m.start("params")
    for (name, _), item in zip(site.parameters, parts, strict=True):
        start = masked.index(item, start)
        if "=" in item:
            try:
                values[name] = _data(raw[start + item.index("=") + 1:start + len(item)])
            except (ValueError, SyntaxError):
                continue  # Nonliteral defaults run on their own missing-argument path.
        start += len(item)
    return values


def argument_plan(inputs, call, site, files):
    """Return explicit argument expressions, or defer an unsupported expression to its own IR."""
    if len(call.args) > len(site.parameters) or site.variadic:
        return None
    first = int(bool(inputs and inputs[0] == {"literal": call.callee} and len(inputs) > len(call.args)))
    index = first
    ops, refs = [], []

    def supplied(text):
        nonlocal index
        if index >= len(inputs):
            raise ValueError
        port = inputs[index]
        if "literal" in port:
            # Python equality treats true and 1 as equal even inside objects.
            if canonical_sha256(_data(text)) != canonical_sha256(port["literal"]):
                raise ValueError
        elif "result" not in port or not re.fullmatch(_ID, text):
            raise ValueError
        elif (tail := re.split(r"[.:/]", port["result"])[-1]) in call.args and tail != text:
            raise ValueError
        index += 1
        return {"kind": "input", "index": index - 1}

    try:
        for i, arg in enumerate(call.args):
            if arg.startswith("{") and arg.endswith("}") and not (
                    index < len(inputs) and isinstance(inputs[index].get("literal"), dict)):
                fields = _arguments(arg[1:-1])
                if not fields:
                    return None
                parts = []
                for field in fields:
                    key, _, value = field.partition(":")
                    key = key.strip()
                    if not re.fullmatch(_ID, key) or any(row["path"] == [key] for row in parts):
                        return None
                    parts.append({"path": [key], "value": supplied(value.strip() or key)})
                name = f"argument_{i}"
                ops.append({"op": "build", "container": "object", "parts": parts, "output": name})
                refs.append({"kind": "local", "name": name})
            else:
                refs.append(supplied(arg))
        if index != len(inputs):
            return None
        if len(call.args) < len(site.parameters):
            defaults = _defaults(site, files)
            for key, _ in site.parameters[len(call.args):]:
                if key not in defaults:
                    return None  # Omission and null have different JS semantics.
                refs.append({"kind": "literal", "value": defaults[key]})
    except (ValueError, SyntaxError):
        return None
    return ops, refs


def _reachable(root, blocks, *, stop=None):
    seen, pending = set(), [root]
    while pending:
        ref = pending.pop()
        if ref == stop or ref in seen or ref not in blocks:
            continue
        seen.add(ref)
        pending.extend(_edges(blocks[ref]))
    return [b for b in blocks.values() if b["ref"] in seen]


def _formals(body, site):
    if not site.parameters:
        return []
    entry = body[0]
    if entry["source_kind"] != "context" or not entry["operations"]:
        return None
    op = entry["operations"][0]
    params = [name for name, _ in site.parameters]
    if (_role_for_op(op) != "receive" or len(op["outputs"]) != len(params)
            or [re.split(r"[.:/]", v.get("context_key", ""))[-1].rstrip("?") for v in op["inputs"]] != params):
        return None
    return op["outputs"]


def _roots(blocks, files):
    incoming = {dest for b in blocks.values() for dest in _edges(b)}
    found = defaultdict(list)
    for ref, b in blocks.items():
        if ref in incoming:
            continue
        first = b["operations"][0] if b["operations"] else b["exit"]
        site = _body_owner(source_span(first), files)
        if not site or site.file.endswith(".py"):
            continue
        body = _reachable(ref, blocks)
        if any(_body_owner(source_span(item), files) != site for block in body
               for item in [*block["operations"], block["exit"]]):
            continue
        if _formals([b], site) is not None:
            found[site].append(ref)
    return {site: refs[0] for site, refs in found.items() if len(refs) == 1}


def _handoff(source, name, outputs, returns, exits, *, thrown=False):
    # The caller's transfer and the callee's exit have different signatures.
    # Keep their correspondence in the same slot order as the incoming values.
    metadata = {"transfer_predecessors": [ref for ref, _ in returns]}
    origins = [exits[ref]["metadata"].get("source_instruction") for ref, _ in returns]
    if all(origins):
        metadata["return_sources"] = origins
    if thrown:
        metadata["completion"] = "throw"
    return {"ref": name, "opcode": "local_return", "role": "value", "source": source,
            "inputs": [value for _, value in returns], "outputs": outputs,
            "metadata": metadata}


def _jump(source, target):
    return {"kind": "jump", "source": source, "target": target}


def _exception_uses(blocks, owner):
    """Only uses exclusive to this invocation's exceptional continuation identify its error port."""
    def used(key):
        start = owner["exit"][key]
        route = _reachable(start, blocks, stop=owner["ref"])
        reached = {b["ref"] for b in route}
        results = set()
        for b in route:
            for op in b["operations"]:
                values = op["inputs"]
                preds = op.get("metadata", {}).get("transfer_predecessors")
                # A later call may enter the same handler through a different edge.
                if isinstance(preds, list) and len(preds) == len(values):
                    values = [v for pred, v in zip(preds, values)
                              if pred in reached or (pred == owner["ref"] and b["ref"] == start)]
                results.update(v["result"] for v in values if "result" in v)
            for field in ("inputs", "conditions", "values"):
                results.update(v["result"] for v in b["exit"].get(field, []) if "result" in v)
        return results

    return used("on_throw") - used("on_return")


def throws(end, files):
    return (end.get("metadata", {}).get("completion") == "throw"
            or bool(re.match(r"throw\b", _text(end["source"], files))))


def call_ports(blocks, owner, index):
    """Use the same return and exception binding before and after instantiation."""
    op, tail = owner["operations"][index], owner["exit"]
    protected = tail["kind"] == "outcome_dispatch" and tail["producer"] == op["ref"]
    if not protected:
        if len(op["outputs"]) > 1:
            raise ValueError("Use one result here. Project members separately or route an error with outcome_dispatch.")
        return op["outputs"], None
    if len(op["outputs"]) > 2 or index + 1 != len(owner["operations"]):
        raise ValueError("End this block at the protected call with at most one result and one error port.")
    failed = _exception_uses(blocks, owner)
    exception = [name for name in op["outputs"] if name in failed]
    ok = [name for name in op["outputs"] if name not in failed]
    if len(ok) > 1 or len(exception) > 1:
        raise ValueError("Use separate result and error ports on their corresponding outcome paths.")
    return ok, exception


def _connect(blocks, owner, index, site, root, files, sequence, *, binding=None, report=None):
    op = owner["operations"][index]
    here = source_span(op)

    def reject(reason, item=op):
        if report:
            report(item.get("metadata", {}).get("source_instruction") or op["metadata"]["source_instruction"],
                   reason)
        return False

    if binding is None:
        call = source_call(here, files)
        if (call.path or len(op.get("source_actions", [])) > 1 or owner["source_kind"] == "context"
                or argument_plan(op["inputs"], call, site, files) is None):
            return False
        formal = _formals([blocks[root]], site)
    else:
        formal = binding["formals"]
    body = _reachable(root, blocks)
    if formal is None or owner in body:
        return reject("Keep the caller outside the definition. Connect it using local_entry.")
    tail = owner["exit"]
    try:
        ok, exception = call_ports(blocks, owner, index)
    except ValueError as error:
        return reject(str(error))
    protected = exception is not None
    definitions = {name for b in body for row in b["operations"] for name in row["outputs"]}
    refs = {b["ref"] for b in body}
    prefix = f"activation{sequence}."
    names = {name: prefix + name for name in definitions}
    labels = {ref: prefix + ref for ref in refs}
    if set(labels.values()).intersection(blocks):
        return reject("This activation collides with an existing block identifier.")
    # A function can itself contain a block named resume or exception.
    while prefix + "resume" in labels.values() or prefix + "exception" in labels.values():
        prefix += "bridge."
    continuation = prefix + "resume"
    thrown = prefix + "exception"
    returns, raises, copies, exits = [], [], [], {}
    for prior in body:
        b = deepcopy(prior)
        _rename_block(b, names, labels=labels)
        if binding is not None:
            b.pop("function", None)
        if prior["ref"] == root and formal:
            b["operations"].pop(0)
            b["source_kind"] = "normal"
        for item in [*b["operations"], b["exit"]]:
            meta = item.setdefault("metadata", {})
            if binding is None:
                meta.setdefault("activation_source", instruction_ref(prior["ref"], item.get("ref")))
            else:
                meta["call_path"] = [op["metadata"]["source_instruction"], *meta.get("call_path", [])]
        end = b["exit"]
        if end["kind"] == "return":
            is_throw = throws(end, files)
            if not is_throw or protected:
                if len(end["values"]) > 1:
                    return reject("Return one value on this exit. Merge alternate versions by predecessor "
                                  "or build a single aggregate before returning.", end)
                values = end["values"]
                exits[b["ref"]] = end
                (raises if is_throw else returns).append((b["ref"], values[0] if values else None))
                b["exit"] = _jump(end["source"], thrown if is_throw else continuation)
        copies.append(b)
    if not returns:
        return reject("Supply the normal return reachable from this definition.", blocks[root]["exit"])
    if protected and not raises:
        return reject("This protected call has no matching exceptional exit. Identify the throwing path "
                      "in the definition or remove an unsupported outcome split.", blocks[root]["exit"])
    if continuation in blocks or thrown in blocks:
        return reject("The continuation collides with an existing block identifier.")
    if protected:
        copies.append({"ref": thrown, "source_kind": "normal",
                       "operations": [_handoff(here, op["ref"], exception, raises, exits, thrown=True)] if exception else [],
                       "exit": _jump(here, tail["on_throw"])})
        if exception:
            for ref, value in raises:
                if value is None:
                    return reject("The caller reads the error. Return its actual thrown value on this exit.", exits[ref])
    if ok:
        for ref, value in returns:
            if value is None:
                return reject("The caller uses the result. Supply its reaching value on this return.", exits[ref])
    after = owner["operations"][index + 1:]
    if ok:
        after = [_handoff(here, op["ref"], ok, returns, exits), *after]
    if binding is not None:
        path = [op["metadata"]["source_instruction"]]
        if ok:
            after[0]["metadata"]["call_path"] = path
        if protected and exception:
            copies[-1]["operations"][0]["metadata"]["call_path"] = path
    copies.append({"ref": continuation, "source_kind": "normal", "operations": after,
                   "exit": _jump(here, tail["on_return"]) if protected else tail})
    owner["operations"] = owner["operations"][:index]
    if formal:
        owner["operations"].append({
            "ref": op["ref"], "opcode": "local_arguments", "role": "value", "source": here,
            "inputs": op["inputs"], "outputs": [names[name] for name in formal],
            "source_actions": [{"ref": op["ref"], "kind": ARGUMENTS, "role": "value", "source": here}],
        })
        if binding is not None:
            owner["operations"][-1]["metadata"] = {
                "source_instruction": op["metadata"]["source_instruction"], "local_call": binding}
    owner.update(exit=_jump(here, labels[root]))
    if binding is None:
        owner["source_kind"] = "normal"
    blocks.update((b["ref"], b) for b in copies)
    from skillflow.cfg.instantiation.collections import move_loop_predecessor
    move_loop_predecessor(blocks, owner["ref"], continuation)
    if protected:
        move_loop_predecessor(blocks, owner["ref"], thrown)
    return True


def _direct(op, files):
    if (_role_for_op(op) not in {"call", "value"} or op["opcode"] in {"local_return", "local_arguments"}
            or len(op.get("source_actions", [])) > 1
            or any(a["kind"] == ARGUMENTS for a in op.get("source_actions", []))):
        return None
    span = source_span(op)
    call = source_call(span, files)
    if not call or call.path or call.receiver:
        return None
    site = local_target(span, files)
    if site and _role_for_op(op) == "value" and argument_plan(op["inputs"], call, site, files) is None:
        return None
    return site


def _shape(value):
    if isinstance(value, dict):
        return tuple((key, _shape(item)) for key, item in sorted(value.items()))
    # A Boolean option can control a save or a retry. A list is a single
    # argument whose members come from the current invocation's input.
    return (type(value).__name__, value if isinstance(value, bool) else None)


def connect_local_calls(facts, files):
    """Specialize acyclic local calls bottom-up, never sharing an independent entry's values."""
    blocks = {b["ref"]: b for b in facts["blocks"]}
    if len(blocks) != len(facts["blocks"]):
        return
    roots = _roots(blocks, files)
    pending, calls = defaultdict(list), defaultdict(list)
    for b in list(blocks.values()):
        for index, op in enumerate(b["operations"]):
            site = _direct(op, files)
            if not site:
                continue
            calls[site].append((b, op))
            if site in roots:
                pending[_body_owner(source_span(op), files)].append((b, index, site))
    active, visited = set(), set()
    sequence = 0

    def specialize(owner):
        nonlocal sequence
        if owner in visited or owner in active:
            return
        active.add(owner)
        for block, index, site in reversed(pending.get(owner, [])):
            if site in active or len(calls[site]) > 1:
                continue
            specialize(site)
            sequence += 1
            _connect(blocks, block, index, site, roots[site], files, sequence)
        active.remove(owner)
        visited.add(owner)

    for owner in pending:
        specialize(owner)
    # Share only the operation plan. Each instance still reads its actual ports
    # and incoming state. A different omitted option, control or exception
    # layout requires a separate template.
    templates = {}
    for b in blocks.values():
        for op in b["operations"]:
            site = _direct(op, files)
            if not site or len(calls[site]) < 2:
                continue
            call = source_call(source_span(op), files)
            plan = argument_plan(op["inputs"], call, site, files)
            if plan is None:
                continue
            protected = b["exit"].get("producer") == op["ref"]
            shape = tuple(_shape(v["literal"]) if "literal" in v else ("result",) for v in op["inputs"])
            key = site, op["opcode"], shape, canonical_sha256(list(plan)), len(op["outputs"]), protected
            if key not in templates:
                templates[key] = instruction_ref(b["ref"], op["ref"])
            else:
                op.setdefault("metadata", {})["activation_source"] = templates[key]
    facts["blocks"] = list(blocks.values())

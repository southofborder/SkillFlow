"""Compile named local calls to ordinary CFG transfers. Only the definitions are authored."""
from __future__ import annotations

import ast
from collections import defaultdict
from copy import deepcopy
import json
import re

from skillflow.common.source.evidence import validate_source_ref
from skillflow.cfg.construction.facts import _add_gap, instruction_ref
from skillflow.cfg.instantiation.collections import connect_loop_versions
from skillflow.cfg.instantiation.exception_transfers import connect_exception_values
from skillflow.cfg.instantiation.activations import _connect, _data, _defaults, _reachable
from skillflow.common.source.signatures import _EXTENSIONS, _JS_NONCODE, _masked_js
from skillflow.cfg.construction.calls import (
    _TS_TYPE_ARGS, _edges, _role_for_op, _signatures, _text, local_target, source_call,
    undefined_constant,
)


def _direct_construction(item, files):
    """Only a direct new expression certifies an object. Factory results need their own evidence."""
    span = item.get("source")
    if (not item.get("outputs") or item.get("local_entry") or not span
            or not span["file"].endswith(_EXTENSIONS)):
        return False
    text = _TS_TYPE_ARGS.sub("", _JS_NONCODE.sub(_masked_js, _text(span, files)))
    return bool(re.fullmatch(r"(?:[^();=]*=\s*|return\s+)?new\s+[\w$.]+\s*\((?:[^()]|\([^()]*\))*\)\s*;?\s*", text))


def declares_functions(facts):
    return any(isinstance(b, dict) and (b.get("function") or any(
        isinstance(o, dict) and o.get("local_entry") for o in b.get("operations") or []
    )) for b in facts["blocks"] if isinstance(b, dict) and isinstance(b.get("operations"), list))


def _parameter_defaults(site, files):
    if not site:
        return {}
    try:
        if site.file.endswith(".py"):
            node = next(n for n in ast.walk(ast.parse(files[site.file]))
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno == site.first)
            params = node.args.posonlyargs + node.args.args
            values = {}
            for p, v in zip(params[-len(node.args.defaults):], node.args.defaults):
                try:
                    value = ast.literal_eval(v)
                    if json.loads(json.dumps(value, allow_nan=False)) == value:
                        values[p.arg] = value
                except (ValueError, TypeError):
                    continue
            return values
        return _defaults(site, files)
    except (ValueError, SyntaxError, StopIteration):
        # Expressions with effects belong to the definition's missing-argument path.
        return {}


def _signature_requirements(site, rows):
    """A TS argument slot may be mandatory even when its value can be undefined."""
    if not site or not site.parameter_types:
        return rows
    # The declaration determines positional presence. Member and shape facts are
    # independent constraints on the supplied object.
    required = {i for i, (_, optional) in enumerate(site.parameters) if not optional}
    result = []
    for row in rows:
        i = row["index"]
        if not row.get("path"):
            if i not in required and row["property"] == "presence":
                continue
            if not row.get("type") and site.parameter_types[i]:
                row = dict(row, type=site.parameter_types[i])
        result.append(row)
    covered = {row["index"] for row in result if not row.get("path")}
    for i in sorted(required - covered):
        row = dict(index=i, path=[], property="presence", source=site.source)
        if site.parameter_types[i]:
            row["type"] = site.parameter_types[i]
        result.append(row)
    return result


def _call_binding(binding, op, files, undefined):
    """Keep an explicit JS/TS undefined in its original slot, distinct from null or omission."""
    span = op["source"]
    if span["file"].endswith(_EXTENSIONS):
        call = source_call(span, files)
        args = call.args if call and len(call.args) == len(op["inputs"]) else ()
        if op.get("metadata", {}).get("origin_ref"):
            from skillflow.common.source.typescript import calls_at
            if calls_at(span, files):
                # The ordered producer is defined by the bound symbol.
                args = ()
        supplied = [i for i, ref in enumerate(op["inputs"])
                    if ref.get("result") in undefined or (args and args[i] == "undefined")]
        if supplied:
            return dict(binding, undefined=supplied)
    return binding


def _binding(block, files):
    header = block["function"]
    span = validate_source_ref(header["source"], files).model_dump()
    ordered = any(o.get("metadata", {}).get("origin_ref") for o in block["operations"])
    if ordered:
        from skillflow.common.source.typescript import function_at
        declaration = function_at(span, files)
    else:
        declaration = None
    signatures = (_signatures(span["file"], files[span["file"]], files) if declaration
                  else _signatures(span["file"], files[span["file"]]))
    candidates = [s for s in signatures if s.first == span["start_line"]]
    site = candidates[0] if len(candidates) == 1 else None
    receive = block["operations"][0] if block["source_kind"] == "context" and block["operations"] else {}
    formals = receive.get("outputs", [])
    if receive and (len(receive["inputs"]) != len(formals) or _role_for_op(receive) != "receive"):
        raise ValueError("Start this definition with one receive output per formal, in declaration order.")
    if site and not site.variadic and len(site.parameters) != len(formals):
        raise ValueError(f"Give {site.name} its {len(site.parameters)} ordered formal ports at the entry.")
    optional = {i for i, v in enumerate(receive.get("inputs", [])) if v.get("context_key", "").endswith("?")}
    defaults = _parameter_defaults(site, files)
    values = []
    if site:
        optional = {i for i, (_, flag) in enumerate(site.parameters) if flag}
        values = [dict(index=i, value=defaults[name]) for i, (name, _) in enumerate(site.parameters) if name in defaults]
    if declaration:
        values = [dict(index=i, value=p["default"]) for i, p in enumerate(declaration["params"]) if "default" in p]
    requirements = header.get("requirements", [])
    for row in requirements:
        validate_source_ref(row["source"], files)
        if not 0 <= row["index"] < len(formals):
            raise ValueError("Signature constraint names a nonexistent formal.")
    return dict(entry=block["ref"], source=span, formals=formals, defaults=values, optional=sorted(optional),
                requirements=requirements if declaration else _signature_requirements(site, requirements)), site


def _locate(raw, files, slots, gaps, *, inventory=False, modules=()):
    """Resolve a missing link only for a uniquely identified physical declaration."""
    definitions, sites = {}, {}
    for i, b in enumerate(raw["blocks"]):
        if not b.get("function"):
            continue
        try:
            info, site = _binding(b, files)
        except ValueError as exc:
            path = ("blocks", i, "operations", 0) if b["operations"] else ("blocks", i, "function")
            _add_gap(raw, slots, gaps, "local_call_binding", path, str(exc))
            continue
        definitions[b["ref"]] = info
        if site:
            if site in sites:
                _add_gap(raw, slots, gaps, "local_call_binding", ("blocks", i, "function"),
                         f"Use the existing definition at {sites[site]} for {site.name}.")
            sites[site] = b["ref"]
    declared = {b["ref"] for b in raw["blocks"] if b.get("function")}
    indices = {b["ref"]: i for i, b in enumerate(raw["blocks"])}
    for bi, b in enumerate(raw["blocks"]):
        for oi, op in enumerate(b["operations"]):
            if not op.get("source") or op.get("metadata", {}).get("local_summary_gap"):
                continue
            target = op.get("local_entry")
            if b["ref"] == raw["entry"] and target in modules:
                continue
            if not target and _role_for_op(op) != "call":
                continue
            site = local_target(op["source"], files)
            if not target:
                if not site:
                    continue
                target = op["local_entry"] = sites.get(site, "function." + site.owner)
            path = ("blocks", bi, "operations", oi)
            if site in sites and sites[site] != target:
                _add_gap(raw, slots, gaps, "local_call_binding", (*path, "local_entry"),
                         f"This call resolves to {sites[site]}.")
                continue
            if target not in definitions:
                if target in declared:
                    continue
                if target in indices:
                    _add_gap(raw, slots, gaps, "local_call_binding", ("blocks", indices[target], "function"),
                             f"Mark the existing definition at {target} with its declaration and public status.")
                    continue
                _add_gap(raw, slots, gaps, "missing_function_body", (*path, "local_entry"),
                         f"Supply the referenced function entry {target} and its body.", editable=False)
                gaps[-1].update(local_entry=target, source=site.source if site else op["source"])
                continue
            binding = definitions[target]
            given, count = len(op["inputs"]), len(binding["formals"])
            if given > count or any(i not in binding["optional"] for i in range(given, count)):
                _add_gap(raw, slots, gaps, "local_call_binding", path,
                         f"Bind the {count} ordered formals of {target} to actual arguments only. "
                         "Construct each object before this call and omit the callee name.")
    if inventory:
        from skillflow.cfg.construction.declarations import check_definitions
        check_definitions(raw, files, definitions, sites, slots, gaps)
    return definitions


def _module_literals(blocks, owners, files):
    """Bind static module literals in independent entries without inventing a control edge."""
    constants = {}
    for key, block in blocks.items():
        if key in owners:
            continue
        for op in block["operations"]:
            if (op["opcode"] != "value" or len(op["outputs"]) != 1 or len(op["inputs"]) != 1
                    or "literal" not in op["inputs"][0]):
                continue
            declaration = _text(op.get("source"), files)
            match = re.fullmatch(r"(?:export\s+)?const\s+[\w$]+(?:\s*:[^=]+)?\s*=\s*(.+)", declaration, re.S)
            if not match:
                continue
            try:
                literal = _data(match[1].rstrip(";").strip())
            except (ValueError, SyntaxError):
                continue
            if json.dumps(literal, sort_keys=True) == json.dumps(op["inputs"][0]["literal"], sort_keys=True):
                constants[op["outputs"][0]] = op["inputs"][0]
    if constants:
        for key in owners:
            block = blocks[key]
            for row in [*block["operations"], block["exit"]]:
                for field in ("inputs", "conditions", "values"):
                    for i, operand in enumerate(row.get(field, [])):
                        if operand.get("result") in constants:
                            row[field][i] = deepcopy(constants[operand["result"]])


def expand_definitions(raw, files, slots, gaps, *, compact=True, defer_calls=False):
    from skillflow.cfg.instantiation.compact_calls import collapse_bridges, join_argument_branches
    from skillflow.cfg.instantiation.initialization import (
        bind_module_entries, connect_modules, module_sequence,
    )
    from skillflow.cfg.construction.parameter_defaults import bind_public_defaults, prepare_defaults

    modules = module_sequence(raw, files)
    bindings = _locate(raw, files, slots, gaps, inventory=defer_calls, modules=modules.values())
    if gaps:
        return None, {}
    execution = deepcopy(raw)
    blocks = {b["ref"]: b for b in execution["blocks"]}
    ordered = any(o.get("metadata", {}).get("origin_ref") for b in blocks.values() for o in b["operations"])
    if not (bindings or modules or ordered) or len(blocks) != len(execution["blocks"]):
        return execution, {}
    owners = {b["ref"]: root for root in bindings for b in _reachable(root, blocks)}
    _module_literals(blocks, owners, files)
    roots = [key for key in blocks if key == raw["entry"] or key not in owners
             or key in bindings and blocks[key]["function"]["public"]]
    calls, sources = defaultdict(list), {}
    undefined = {op["outputs"][0] for b in blocks.values() for op in b["operations"] if undefined_constant(op)}
    for bi, b in enumerate(blocks.values()):
        for oi, item in enumerate([*b["operations"], b["exit"]]):
            key = instruction_ref(b["ref"], item.get("ref"))
            meta = item.setdefault("metadata", {})
            meta.pop("initial_state_from", None)
            meta["source_instruction"] = key
            sources[key] = ("blocks", bi, "operations", oi) if "ref" in item else ("blocks", bi, "exit")
            if _direct_construction(item, files):
                meta["constructed_object"] = True
        if b["ref"] in bindings and bindings[b["ref"]]["requirements"]:
            b["operations"][0]["metadata"]["formal_requirements"] = bindings[b["ref"]]["requirements"]
        if (defer_calls and b["ref"] in bindings and b["ref"] not in roots
                and bindings[b["ref"]]["formals"]):
            b["operations"][0]["metadata"]["definition_formals"] = True

    if modules:
        connect_modules(blocks, raw["entry"], modules)
    defaults = prepare_defaults(blocks, owners, bindings, files)
    if compact:
        join_argument_branches(blocks, files, owners)
        execution["blocks"] = list(blocks.values())
    for b in blocks.values():
        for item in b["operations"]:
            if item.get("local_entry"):
                calls[owners.get(b["ref"])].append((b, item))
    connect_loop_versions(execution, files)
    connect_exception_values(blocks)
    active, done = set(), set()
    serial = 0

    def report(key, message):
        _add_gap(raw, slots, gaps, "local_call_binding", sources[key], message)

    def specialize(root):
        nonlocal serial
        if root in done:
            return
        active.add(root)
        # Work backwards so splitting the caller preserves earlier call coordinates.
        for b, op in reversed(calls[root]):
            target = op["local_entry"]
            if target in active:
                op.pop("local_entry")
                op["metadata"]["local_summary_gap"] = dict(code="recursive_call", local_entry=target,
                    source=op["source"], reason="Summarize this recursive re-entry locally.")
                continue
            specialize(target)
            if defer_calls:
                op["metadata"]["definition_call"] = target
                continue
            serial += 1
            _connect(blocks, b, b["operations"].index(op), None, target, files, serial,
                     binding=_call_binding(bindings[target], op, files, undefined), report=report)
        active.remove(root)
        done.add(root)

    for root in [None, *bindings]:
        specialize(root)
    if gaps:
        return None, {}
    bind_public_defaults(blocks, defaults, roots)
    if compact and not defer_calls and not ordered:
        collapse_bridges(blocks, roots)
    if not defer_calls:
        bind_module_entries(blocks, raw["entry"], bindings, files)
    if compact and not defer_calls and ordered:
        # A published initial state identifies a physical exit. Neither that exit
        # nor a direct entry can be moved to another block by straight-line folding.
        providers = {row.get("metadata", {}).get("initial_state_from")
                     for b in blocks.values() for row in [*b["operations"], b["exit"]]}
        fixed = {k for k, b in blocks.items() if b.get("function")}
        fixed.add(raw["entry"])
        collapse_bridges(blocks, fixed, ordered=True, published={k for k in blocks if instruction_ref(k) in providers})
    # Only instances reachable from real entry points execute. A private definition
    # left as a predecessor-free component would create a second, fictitious input.
    live = set()
    pending = list(blocks if defer_calls else roots)
    while pending:
        key = pending.pop()
        if key in live or key not in blocks:
            continue
        live.add(key)
        pending.extend(_edges(blocks[key]))
    execution["blocks"] = [b for k, b in blocks.items() if k in live]
    origins, templates = {}, {}
    for bi, b in enumerate(execution["blocks"]):
        for oi, item in enumerate([*b["operations"], b["exit"]]):
            meta = item.setdefault("metadata", {})
            key = meta.get("source_instruction")
            if key:
                pos = ("blocks", bi, "operations", oi) if "ref" in item else ("blocks", bi, "exit")
                origins[pos] = sources[key]
                ref = instruction_ref(b["ref"], item.get("ref"))
                original = templates.setdefault(key, ref)
                if original != ref:
                    meta["activation_source"] = original
            elif item.get("kind") == "jump":
                meta["local_bridge"] = True
    return execution, origins


def source_diagnostics(compiled, raw, origins, slots, gaps):
    """Collapse diagnostics of copied actions onto the one editable definition."""
    for gap in compiled.gaps:
        path = tuple(int(x) if x.isdigit() else x for x in gap["path"].split("/")[1:])
        prefix = path[:4] if path[2:3] == ("operations",) else path[:3]
        owner = origins.get(prefix, prefix) + path[len(prefix):]
        _add_gap(raw, slots, gaps, gap["code"], owner, gap["message"])
        gaps[-1].update({k: v for k, v in gap.items() if k not in ("path", "slot_id")})

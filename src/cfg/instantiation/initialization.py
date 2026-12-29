"""Bind entry seeds to a successful, unconditional package initialization prefix."""
from __future__ import annotations

import re

from skillflow.common.source.signatures import _EXTENSIONS, _JS_NONCODE, _masked_js
from skillflow.cfg.construction.facts import instruction_ref
from skillflow.cfg.construction.calls import _edges, _module_path, _text
from skillflow.common.source.typescript import import_binding_span


_IMPORT = re.compile(
    r"""(?m)^[ \t]*(?:import|export)\s*(?!type\b)(?:(?P<binding>(?:[\w$]+\s*,\s*)?"""
    r"""(?:[\w$]+|\*(?:\s+as\s+[\w$]+)?|\{[^}]*\}))\s*from\s*)?['"](?P<path>\.[^'"]+)['"]"""
)


def _imported_file(match, file, files):
    binding = match["binding"] or ""
    if binding.startswith("{") and all(not item.strip() or item.strip().startswith("type ")
                                       for item in binding[1:-1].split(",")):
        return None
    return _module_path(file, match["path"], files)


def module_sequence(raw, files):
    """Recognize import declarations represented as a suffix of zero-port calls."""
    blocks = {b["ref"]: b for b in raw["blocks"]}
    entry = blocks.get(raw["entry"])
    if (not entry or entry.get("function") or entry["exit"]["kind"] not in {"jump", "return"}
            or entry["exit"].get("values") or entry["exit"].get("metadata", {}).get("completion") == "throw"):
        return {}
    incoming = {ref for block in blocks.values() for ref in _edges(block)}
    ordered = {}
    for op in entry["operations"]:
        target = blocks.get(op.get("local_entry"))
        if not target or target.get("function"):
            if ordered:
                return {}
            continue
        end, span = target["exit"], op.get("source") or {}
        if (op["opcode"] != "call" or op["inputs"] or op["outputs"] or target["ref"] in incoming
                or end["kind"] != "return" or end["values"] or end.get("metadata", {}).get("completion") == "throw"
                or target["source_kind"] == "context" or target is entry
                or span.get("file") not in files or not span["file"].endswith(_EXTENSIONS)):
            return {}
        match = _IMPORT.fullmatch(_text(span, files).rstrip(";"))
        imported = match and _imported_file(match, span["file"], files)
        if (not imported or any((row.get("source") or {}).get("file") != imported
                                for row in [*target["operations"], end])):
            return {}
        if ordered.setdefault(imported, target["ref"]) != target["ref"]:
            return {}
    return ordered


def connect_modules(blocks, entry, ordered):
    """Keep each authored module body once and leave its original coordinates intact."""
    start = blocks[entry]
    start["operations"] = [op for op in start["operations"] if op.get("local_entry") not in ordered.values()]
    route = [entry, *ordered.values(), start["exit"].get("target")]
    for key, target in zip(route, route[1:]):
        if target is None:
            break
        end = blocks[key]["exit"]
        end.pop("values", None)
        end.update(kind="jump", target=target)


def _dependencies(files, masked, file):
    seen, todo = set(), [file]
    while todo:
        current = todo.pop()
        if current in seen or current not in masked:
            continue
        seen.add(current)
        for match in _IMPORT.finditer(files[current]):
            if not masked[current][match.start():match.end()].lstrip().startswith(("import", "export")):
                continue
            target = _imported_file(match, current, files)
            if target:
                todo.append(target)
    return seen


def bind_module_entries(blocks, entry, bindings, files):
    """Only module-level statements before any branch can initialize another root.

    The authored dispatch remains intact. Its normal outcome can publish shared
    state to a separate invocation, never a return value or a control edge.
    """
    if entry in bindings or entry not in blocks:
        return
    masked = {name: _JS_NONCODE.sub(_masked_js, text) for name, text in files.items()
              if name.endswith(_EXTENSIONS)}
    prefix, seen, sources = [], set(), set()
    current = entry
    while current in blocks and current not in bindings and current not in seen:
        seen.add(current)
        block = blocks[current]
        end = block["exit"]
        if block["source_kind"] == "context" or end.get("metadata", {}).get("completion") == "throw":
            break
        for index, action in enumerate(block["operations"], 1):
            span = action.get("source") or {}
            file = span.get("file")
            if file not in masked:
                break
            # A handle acquired by static import does not make the importing
            # file an initializer of the module whose state is changed next.
            if action["opcode"] in ("value", "other") and import_binding_span(span, files):
                continue
            lines = masked[file].splitlines()
            before = "\n".join(lines[:span["start_line"] - 1])
            statement = "\n".join(lines[span["start_line"] - 1:span["end_line"]])
            if (action["opcode"] == "other" and re.match(r"\s*(?:import|export)\b", statement)
                    and not _JS_NONCODE.sub(_masked_js, _IMPORT.sub("", _text(span, files))).strip(";\r\n\t ")):
                # Resolving imports in a barrel does not make the barrel
                # itself a prerequisite of each imported module.
                continue
            if (before.count("{") != before.count("}") or
                    re.search(r"(?m)^\s*(?:if|for|while|switch|try|throw|return)\b", statement)):
                break
            sources.add(file)
            prefix.append(((current, index), sources.copy()))
        else:
            current = end.get("on_return") or end.get("target")
            continue
        break

    imports, selected = {}, {}
    for name, binding in bindings.items():
        if not prefix or not blocks[name]["function"]["public"]:
            continue
        file = binding["source"]["file"]
        if file not in imports:
            imports[file] = _dependencies(files, masked, file)
        source = next((ref for ref, used in reversed(prefix) if used <= imports[file]), None)
        if source:
            root = blocks[name]
            first = root["operations"][0] if root["operations"] else root["exit"]
            selected.setdefault(source, []).append(first)

    # Publish only the prefixes actually used by an independent entry. A later
    # module or the direct-execution test can share the same authored block.
    from skillflow.cfg.instantiation.collections import move_loop_predecessor
    from skillflow.cfg.construction.exceptions import _name

    tails = {}
    for (ref, stop), consumers in sorted(selected.items()):
        current, offset = tails.get(ref, (ref, 0))
        block = blocks[current]
        ops, cut = block["operations"], stop - offset
        if cut < len(ops):
            tail = _name(blocks, ref + ".after." + ops[cut - 1]["ref"])
            blocks[tail] = dict(ref=tail, source_kind="normal", operations=ops[cut:], exit=block["exit"])
            block["operations"] = ops[:cut]
            block["exit"] = dict(kind="jump", source=ops[cut - 1]["source"], target=tail)
            move_loop_predecessor(blocks, current, tail)
            tails[ref] = tail, stop
        for first in consumers:
            first.setdefault("metadata", {})["initial_state_from"] = instruction_ref(current)

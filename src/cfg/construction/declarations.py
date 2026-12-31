"""Source declarations and call boundaries that can be checked before cloning a body."""
from collections import defaultdict
import ast
import json
import re

from skillflow.common.source.signatures import _EXTENSIONS, _JS_NONCODE, _masked_js, _TS_EXTENSIONS
from skillflow.cfg.construction.facts import _add_gap
from skillflow.cfg.instantiation.activations import _reachable, call_ports, throws
from skillflow.cfg.construction.calls import _body_owner, _resolved_lexically, _signatures


def _exports(file, text, sites):
    if file.endswith(_EXTENSIONS):
        lines = text.splitlines()
        return {s for s in sites if lines[s.first - 1].lstrip().startswith("export ")}
    # Only an explicit Python export list establishes independent package entries.
    for node in ast.parse(text).body:
        if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__"
                                                 for t in node.targets)
                and isinstance(node.value, (ast.List, ast.Tuple))):
            names = {n.value for n in node.value.elts if isinstance(n, ast.Constant)}
            return {s for s in sites if s.name in names}
    return set()


def declarations(files):
    """Explicit exports and the unambiguous private callees reachable from them."""
    from skillflow.common.source.typescript import source_facts, signature
    typed = source_facts(files)
    if typed["functions"]:
        children = defaultdict(set)
        for call in typed["calls"]:
            if call["target"]:
                children[call["owner"]].add(call["target"])
        pending = [None, *(f["id"] for f in typed["functions"] if f["public"])]
        reachable = set(pending)
        while pending:
            new = children[pending.pop()] - reachable
            pending.extend(new)
            reachable.update(new)
        for fn in typed["functions"]:
            if fn["id"] in reachable:
                yield signature(fn), fn["public"]
    for file, text in sorted(files.items()):
        if typed["functions"] and file.endswith(_TS_EXTENSIONS):
            continue
        sites = _signatures(file, text)
        if not sites or file.endswith((".d.ts", ".d.cts", ".d.mts")):
            continue
        public = _exports(file, text, sites)
        if not public:
            continue
        reachable = set(public)
        for owner in sorted(public, key=lambda s: s.first):
            yield owner, True
        private = {s.name: s for s in sites if s not in public}
        if not private:
            continue
        if file.endswith(".py"):
            calls = [(n.lineno, n.func.id) for n in ast.walk(ast.parse(text))
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
        else:
            lines = _JS_NONCODE.sub(_masked_js, text).splitlines()
            calls = [(i, name) for i, line in enumerate(lines, 1)
                     for name in re.findall(r"(?<![.\w$])([\w$]+)\s*\(", line)]
        children = defaultdict(set)
        for line, name in calls:
            target = private.get(name)
            if not target or line == target.first:
                continue
            span = dict(file=file, start_line=line, end_line=line)
            parent = _body_owner(span, files)
            if parent and _resolved_lexically(span, target, files):
                children[parent].add(target)
        pending = list(public)
        while pending:
            new = children[pending.pop()] - reachable
            pending.extend(new)
            reachable.update(new)
        for site in sites:
            if site in reachable and site not in public:
                yield site, False


def inventory_prompt(files):
    rows = defaultdict(list)
    for site, public in declarations(files):
        rows[site.file].append([site.first, site.name, public])
    if not rows:
        return ""
    return ("Define every listed entry once, including independent exports without callers. "
            "Each row is [declaration line, name, public]. Also define other resolved local callees.\n"
            + json.dumps(rows, ensure_ascii=False, separators=(",", ":")) + "\n")


def check_definitions(raw, files, definitions, sites, slots, gaps):
    blocks = {b["ref"]: b for b in raw["blocks"]}
    indices = {b["ref"]: i for i, b in enumerate(raw["blocks"])}
    represented = {(b["function"]["source"]["file"], b["function"]["source"]["start_line"])
                   for b in blocks.values() if b.get("function")}
    pending = {(g["source"]["file"], g["source"]["start_line"]): g
               for g in gaps if g["code"] == "missing_function_body"}
    # Bounded graph fallback retains individual unresolved declarations and call sites.
    summaries = [o["metadata"]["local_summary_gap"] for b in blocks.values() for o in b["operations"]
                 if o.get("metadata", {}).get("local_summary_gap")]
    summaries.extend(blocks.get(raw["entry"], {}).get("exit", {}).get("metadata", {}).get("local_definition_gaps", []))
    for g in summaries:
        if isinstance(g, dict) and isinstance(g.get("source"), dict):
            represented.add((g["source"].get("file"), g["source"].get("start_line")))
    for site, public in declarations(files):
        key = site.file, site.first
        if public and site in sites and not blocks[sites[site]]["function"]["public"]:
            _add_gap(raw, slots, gaps, "local_call_binding", ("blocks", indices[sites[site]], "function", "public"),
                     f"Mark independently exported {site.name} public.")
        if key in represented:
            continue
        if key in pending:
            pending[key].update(name=site.name, public=public)
            continue
        target = "function." + site.owner
        _add_gap(raw, slots, gaps, "missing_declaration", ("functions", target),
                 f"Supply the missing definition of {site.name} at its declaration.", editable=False)
        gaps[-1].update(source=site.source, local_entry=target, name=site.name, public=public)

    bodies = {ref: _reachable(ref, blocks) for ref in definitions}
    normal, exceptional, forwarded = defaultdict(set), defaultdict(set), defaultdict(set)
    for ref, body in bodies.items():
        for b in body:
            end = b["exit"]
            if end["kind"] == "return":
                (exceptional if throws(end, files) else normal)[ref].add(b["ref"])
            for op in b["operations"]:
                if op.get("local_entry") and end.get("producer") != op["ref"]:
                    forwarded[op["local_entry"]].add(ref)
    # An unhandled exception from a nested call can reach an outer caller's handler.
    pending = list(exceptional)
    while pending:
        child = pending.pop()
        for parent in forwarded[child]:
            if exceptional[child] - exceptional[parent]:
                exceptional[parent].update(exceptional[child])
                pending.append(parent)

    for i, b in enumerate(raw["blocks"]):
        for j, op in enumerate(b["operations"]):
            target = op.get("local_entry")
            if target not in bodies:
                continue
            try:
                ok, error = call_ports(blocks, b, j)
            except ValueError as exc:
                _add_gap(raw, slots, gaps, "local_call_binding", ("blocks", i, "operations", j), str(exc))
                continue
            for exits, used, kind in ((normal[target], ok, "return"), (exceptional[target], error, "throw")):
                if used is None:
                    continue
                if not exits:
                    if not any(g.get("local_entry") == target and g["code"] == "missing_function_exit" for g in gaps):
                        _add_gap(raw, slots, gaps, "missing_function_exit", ("blocks", indices[target], "function"),
                                 f"Add a reachable {kind} exit in {target} at the action producing that outcome.",
                                 editable=False)
                        gaps[-1].update(local_entry=target, source=definitions[target]["source"],
                                        block_indices=[indices[row["ref"]] for row in bodies[target]])
                    continue
                for ref in sorted(exits):
                    values = blocks[ref]["exit"]["values"]
                    # A bare propagation exit gets its actual raised value from
                    # the protected producer in connect_exception_values().
                    if len(values) > 1 or (kind == "return" and used and not values):
                        message = (f"Return only the single {kind} value actually consumed by the caller."
                                   if values else
                                   f"The caller uses a result of {target} missing on this path. Check whether "
                                   "this path reaches that use. Preserve the actual result or guard the continuation. "
                                   "Do not invent a substitute result or an exception.")
                        _add_gap(raw, slots, gaps, "local_call_binding", ("blocks", indices[ref], "exit", "values"),
                                 message)

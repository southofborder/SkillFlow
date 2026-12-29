"""Check receiver-local promises before collapsing identical observations."""

from collections import defaultdict

from skillflow.common.validation import structural_error
from skillflow.processing.contracts.ranges import covers
from skillflow.task.correspondence.columns import positional_tables, unpaired
from skillflow.task.bindings import receiver_gaps
from skillflow.cfg.ir.references import cfg_instructions, target_key
from skillflow.task.correspondence.observations import adopted_field, already_bound
from skillflow.task.correspondence.return_sources import ReturnSources, return_templates
from skillflow.processing.sensitivity.entries import _operations


def _by_port(goals):
    fields = defaultdict(list)
    for g in goals:
        if g["preserve"] != "action":
            fields[g["requirement_id"], target_key(g["target"])].append(g)
    return fields


def bind_components(wire, cfg, universal, origins, requirements, selections):
    """Adopt only an explicitly named promise on an unchanged component."""
    from skillflow.common.source.evidence import json_pointer

    pending = defaultdict(list)
    for r, row in enumerate(wire["realizations"]):
        for i, review in enumerate(row.get("reviewed") or ()):
            if review.get("inherit") and not review.get("content"):
                pending[review["target"]["instruction_id"], row["requirement_id"]].append(
                    (review, json_pointer("realizations", r, "reviewed", i)))
    if not pending:
        return
    sources = ReturnSources(cfg, wire)
    templates = return_templates(dict(g, scope="definition") for t, g, _ in universal if t.get("side"))
    existing = _by_port(wire["demands"])

    def resolve(ir, req):
        # Finish each actual exit once, even when the enclosing review came first.
        for review, pointer in pending.pop((ir, req), ()):
            port, prefix, adopted = review["target"], review.get("path", []), review["inherit"]

            def dependency(at, source):
                if at == prefix:
                    resolve(source, adopted)

            matches = [(source, g) for at, source, g in sources.projections(port, templates, resolve=dependency)
                       if at == prefix and g["requirement_id"] == adopted]
            if len({source for source, _ in matches}) != 1:
                review["remainder"] = "unresolved"
                continue
            source = matches[0][0]
            if len(matches) < sum(g["requirement_id"] == adopted for g in templates[source]):
                review["remainder"] = "unresolved"
            key = target_key(port)
            port_goals = existing[req, key]
            columns = selections.get((req, key, target_key(prefix)), ())
            shared = [p for p in columns if any(g["preserve"] == "value" and g["path"] == p for _, g in matches)]
            for _, goal in matches:
                copy = adopted_field(goal, req, port,
                    f"Same promised information as {source}.input[0] under {adopted}. " + review["reason"])
                if shared and _auxiliary_identity(copy, prefix, shared, requirements):
                    copy["upper_bound"] = True
                if not already_bound(port_goals, copy):
                    origins[json_pointer("demands", len(wire["demands"]))] = origins.get(
                        pointer, {"fragment": "task-correspondence", "path": pointer})
                    wire["demands"].append(copy)
                    port_goals.append(copy)
                if (review.get("scope") == "definition" and port["index"] == 0
                        and not already_bound(templates[ir], copy)):
                    templates[ir].append(copy)

    for ir, req in list(pending):
        resolve(ir, req)


def _auxiliary_identity(goal, prefix, columns, requirements):
    """An identity list for an unaligned selection has no separate local use."""
    name = goal.get("fact")
    source = requirements.get(goal.get("fact_source"), {})
    recipient = requirements.get(goal["requirement_id"], {})
    if (goal["preserve"] != "value" or source.get("complete_basis")
            or (source.get("facts") or {}).get(name) != "identity"
            or (recipient.get("facts") or {}).get(name) in {"value", "identity"}):
        return False
    path = goal["path"]
    slots = [i for i in range(len(prefix), len(path)) if not isinstance(path[i], str)]
    return (len(slots) == 1 and path[slots[0]] == {"kind": "each"}
            and not any(covers(path[:slots[0]+1], p) for p in columns))


def _operation_goals(wire):
    for ir, spec in wire.get("ir_semantics", {}).items():
        for path, _, _, op in _operations(spec.get("segments", ()), ("segments",)):
            for goal in op.get("demands", ()):
                if goal["preserve"] != "action":
                    yield dict(instruction_id=ir, operation_path=list(path), slot=goal["target"]), goal


def _observations(wire):
    groups = _by_port(wire["demands"])
    for target, goal in _operation_goals(wire):
        groups[goal["requirement_id"], target_key(target)].append(goal)
    return groups


def retain_identifiers(wire, requirements):
    """At the original use, distinguish an independent list from a lookup."""
    groups = _observations(wire)
    selections = {}
    for row in wire["realizations"]:
        req = row["requirement_id"]
        claim = requirements.get(req, {})
        facts = claim.get("facts")
        if not facts:
            continue
        choices = [r for r in row.get("reviewed") or () if r.get("selection")]
        for review in choices:
            selection = review["selection"]
            at = review.get("path", [])
            nested = [r["path"] for r in choices if r["target"] == review["target"]
                      and len(r.get("path", [])) > len(at)]
            values = [g for g in groups.get((req, target_key(review["target"])), ())
                      if g["preserve"] == "value" and g.get("expected") is None
                      and covers(at, g.get("path", [])) and not any(covers(p, g.get("path", [])) for p in nested)]
            if selection.get("aligned") is True:
                for g in values:
                    if g.get("identifies") in facts and not g.get("fact") and not g.get("upper_bound"):
                        _identify(g, values, at, selection)
            elif selection.get("aligned") is False:
                # Keep the stated uncertainty even when a single vector would
                # cease to look tabular at the destination without this review.
                paths = (g.get("path", []) for g in values)
                columns = [p for t, p in positional_tables(paths, declared={target_key(at)}) if t == at]
                for g in values:
                    if g.get("path") in columns and not any(type(k) is int for k in g["path"][len(at):]):
                        g["upper_bound"] = True
                named = [g["path"] for g in values if facts.get(g.get("fact")) in {"identity", "value"}
                         and g.get("path") in columns]
                if not claim.get("complete_basis") and named:
                    selections[req, target_key(review["target"]), target_key(at)] = named
                    for g in values:
                        # No separate witness for the repeated projection.
                        # This establishes no correspondence between arrays.
                        if not g.get("fact") and {"kind": "each"} in g.get("path", [])[len(at):]:
                            g["upper_bound"] = True
    return selections


def _identify(goal, fields, at, selection):
    """Only an explicit same-coordinate link can narrow an identifier."""
    path = goal.get("path", [])[len(at):]
    slots = [i for i, key in enumerate(path) if not isinstance(key, str)]
    values = [g for g in fields if g.get("fact") == goal["identifies"]]
    if not values or any(g.get("upper_bound") for g in values):
        return
    paths = [g.get("path", [])[len(at):] for g in values]
    if slots:
        indexes = [next((key for key in reversed(p) if not isinstance(key, str)), None) for p in paths]
        index = indexes[0]
        if type(index) is not int or any(i != index for i in indexes) or path[slots[-1]] not in ({"kind": "each"}, index):
            return
        path[slots[-1]] = index
        goal["path"] = at + path
    # A component may be re-wrapped or selectively overwritten. Keep just
    # the relative pair until all projections have reached their actual uses.
    goal["_pair"] = (path, paths, selection)


def _reuse_pairs(goals, reviews, local):
    """Only an intact pair carries its own alignment to another recipient."""
    paired = set()
    proofs = {}
    for g in goals:
        name = g.pop("identifies", None)
        proof = g.pop("_pair", None)
        if not name or g.get("fact") or g.get("expected") is not None or g["preserve"] != "value":
            continue
        if proof:
            helper, paths, selection = proof
            path = g.get("path", [])
            at = path[:len(path) - len(helper)]
            owners = [r for r in local if covers(r.get("path", []), at)]
            required = {target_key(at + p) for p in paths}
            values = [v for v in goals if v.get("fact") == name and not v.get("upper_bound")
                      and v["preserve"] == "value" and v.get("expected") is None
                      and target_key(v.get("path", [])) in required]
            if owners and path == at + helper and required == {target_key(v.get("path", [])) for v in values}:
                owner = max(owners, key=lambda r: len(r.get("path", [])))
                if owner.get("path", []) != at or not owner.get("selection"):
                    paired.update(map(id, [g, *values]))
                    proofs[target_key(at)] = at, owner, selection
                    continue
                if owner["selection"].get("aligned") is True:
                    continue
        g["upper_bound"] = True
    for key, (at, owner, selection) in proofs.items():
        # A table-level certificate must not authorize an adjacent column.
        paths = (g.get("path", []) for g in goals if id(g) not in paired and g["preserve"] == "value"
                 and g.get("expected") is None)
        if any(t == at for t, _ in positional_tables(paths, declared={key})):
            continue
        if at == owner.get("path", []):
            owner["selection"] = selection
        else:
            evidence = dict(target=owner["target"], path=at, remainder=owner["remainder"],
                            reason=owner["reason"], selection=selection)
            local.append(evidence)
            reviews.append(evidence)
    return paired


def column_bounds(wire, requirements):
    """Keep uncertain positions as retention bounds, not strict witnesses."""
    reviews = {r["requirement_id"]: r.get("reviewed") or () for r in wire["realizations"]}
    for (req, key), goals in _observations(wire).items():
        local = [r for r in reviews.get(req, ()) if target_key(r["target"]) == key]
        paired = _reuse_pairs(goals, reviews.get(req, ()), local)
        tables = {target_key(r.get("path", [])): r["selection"] for r in local if r.get("selection")}
        structured = requirements.get(req, {}).get("facts") or any(g.get("fact") for g in goals)
        uncertain = {target_key(path) for table, path in unpaired(goals, tables, structured=structured)
                     if structured or target_key(table) in tables}
        for g in goals:
            if (id(g) not in paired and g["preserve"] == "value" and g.get("expected") is None
                    and target_key(g.get("path", [])) in uncertain):
                g["upper_bound"] = True


def content_checks(task, cfg, processing, correspondence, wire):
    """One local correction opportunity. A gap is not an invalid executable goal."""
    declarations = {r["id"]: r.get("facts") or {} for r in task["requirements"]}
    rows = {r["requirement_id"]: (i, r) for i, r in enumerate(wire["realizations"])}
    fields = _by_port(wire["demands"])
    templates = return_templates(correspondence.get("demands", ()))
    sources = ReturnSources(cfg, processing) if templates else None
    candidates = {}
    issues = defaultdict(list)
    for g in correspondence.get("demands", ()):
        req, target, path = g["requirement_id"], g["target"], g.get("path", [])
        if req not in rows or req not in declarations or g["preserve"] not in ("presence", "shape", "cardinality"):
            continue
        key = target_key(target)
        if any(o["preserve"] in ("truth", "value") and covers(path, o.get("path", []))
               for o in fields[req, key]):
            continue
        if key not in candidates:
            candidates[key] = list(sources.projections(target, templates)) if sources else []
        ledgers = [(src, x["requirement_id"], x["preserve"], x["path"]) for at, src, x in candidates[key]
                   if at == path and x["preserve"] == "value"]
        reviews = [r for r in rows[req][1].get("reviewed") or () if target_key(r["target"]) == key]
        selected = any(r.get("selection") and covers(r.get("path", []), path) for r in reviews)
        if not ledgers and not selected:
            continue
        if declarations[req].get(g.get("fact")) in {"presence", "cardinality", "shape"}:
            continue
        issues[req].append({"target": target, "path": path, "only": g["preserve"], "available": ledgers})

    exits = {key for key, ir in cfg_instructions(cfg).items() if ir.get("opcode") == "return"
             and ir.get("metadata", {}).get("completion") != "throw"}
    by_req = defaultdict(list)
    for g in wire["demands"]:
        by_req[g["requirement_id"]].append(g)
    for target, g in _operation_goals(wire):
        by_req[g["requirement_id"]].append(dict(g, target=target))
    for req, facts in declarations.items():
        if req not in rows:
            continue
        i, row = rows[req]
        goals = by_req[req]
        missing = []
        for target, name, kind, support in receiver_gaps(facts, goals, row, exits, declarations=declarations):
            bounded = [g.get("path", []) for g in support if g.get("upper_bound")]
            if bounded and any(r["target"] == target and (
                    r.get("remainder") == "unresolved" or (r.get("selection") or {}).get("aligned") is False)
                    and all(covers(r.get("path", []), p) for p in bounded) for r in row.get("reviewed") or ()):
                continue
            missing.append(dict(target=target, name=name, property=kind,
                                **({"bound_only": bounded} if bounded else {})))
        if not missing and not issues.get(req):
            continue
        yield from structural_error("observation_gap", f"/realizations/{i}",
            "The selected properties leave the listed content or identity indistinguishable with the same "
            "keys and count. Bind the supported facts here, cite this receiver's existing knowledge, "
            "or preserve only the affected uncertainty. A candidate does not establish a duty.",
            requirement_id=req, missing_facts=missing, components=issues[req],
            observations=[{k: g[k] for k in ("target", "path", "preserve", "fact", "upper_bound") if k in g}
                          for g in goals if g["preserve"] != "action"]
        ).diagnostics

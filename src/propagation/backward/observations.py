"""Information carried by a set of projections at one actual use."""
from collections import defaultdict

from skillflow.cfg.ir.references import target_key
from skillflow.processing.contracts.ranges import covers, overlaps
from skillflow.propagation.data.summary import _select, object_keys
from skillflow.task.correspondence.columns import unpaired


def selection_gaps(fields, selections, structured):
    """An index or a blanket complement does not establish column identity."""
    for key, goals in fields.items():
        target = goals[0]["target"]
        for req in dict.fromkeys(g["requirement_id"] for g in goals):
            group = [g for g in goals if g["requirement_id"] == req]
            for table, column in unpaired(group, selections[req, key],
                    structured=req in structured or any(g.get("fact") for g in group)):
                yield req, target, table, column


def unmatched_calls(engine):
    """Show undeclared applications at the same registered endpoint.

    These are comparison candidates only. Distinct sites and call modes can
    lawfully have different obligations. Never infer a new seed from a peer.
    """
    endpoints, active = {}, defaultdict(set)
    for key, op in engine.ops.items():
        spec = op["spec"]
        if op["generated"] or spec["op"] != "deliver" or key in engine.request_sources:
            continue
        # Only actual requests with a receiver or an associated response.
        if not (spec.get("receiver") or spec.get("request_id")):
            continue
        endpoint = spec["target"]
        endpoints[key] = endpoint
        active[endpoint].add(key)
    covered = defaultdict(set)
    for row in engine.derivations.values():
        if row["conservative"] or "task_action" not in row["rules"]:
            continue
        node = row["node"]
        key = node["operation_id"]
        key = engine.request_sources.get(key, key)
        endpoint = endpoints.get(key)
        if endpoint:
            covered[row["requirement_id"], endpoint].add(key)

    def sites(keys):
        return sorted({engine.ops[k]["position"]["instruction_id"] for k in keys})

    for (req, endpoint), bound in covered.items():
        missing = active[endpoint] - bound
        if missing:
            yield req, endpoint, sites(bound), sites(missing)


def _fact_gaps(engine, fields, requirements):
    from skillflow.task.bindings import receiver_gaps

    exits = {i for i, op in engine.index.instructions.items()
             if op["opcode"] == "return" and op.get("metadata", {}).get("completion") != "throw"}
    goals = defaultdict(list)
    for group in fields.values():
        for goal in group:
            goals[goal["requirement_id"]].append(goal)
    for req, facts in requirements.items():
        row = engine.realizations[req]
        for target, name, kind, support in receiver_gaps(facts, goals[req], row, exits, declarations=requirements):
            if "operation_path" in target and not engine.raw_ops.get((
                    target["instruction_id"], tuple(target["operation_path"]))):
                continue
            # A structural witness locates the gap. No location means the
            # unreviewed part of this use, not every input to this promise.
            paths = [g["path"] for g in support]
            if not paths:
                paths = [r["path"] for r in row.get("reviewed") or () if r["target"] == target
                         and r.get("content") != "none"] or [[]]
                paths = [p for p in paths if not any(len(q) < len(p) and covers(q, p) for q in paths)]
            for path in paths:
                yield req, target, path, req, (name, kind)


def value_gaps(engine, fields, requirements):
    """Find named values narrowed to projections at the same receiving use.

    A mismatch can invalidate an independence claim. It cannot establish an
    intact-record duty. Keep the actual observations and open only the rest.
    """
    from skillflow.task.correspondence.observations import named_values, result_links

    names = {r.id: list(named_values(r.observation)) for r in requirements}
    facts = {r.id: r.facts for r in requirements if getattr(r, "facts", None)}
    if not facts and not any(names.values()):
        return
    missing = defaultdict(list)
    if facts:
        for gap in _fact_gaps(engine, fields, facts):
            req, target, path, _, fact = gap
            yield gap
            if target.get("side") == "input":
                missing[target["instruction_id"], target["index"]].append((path, req, fact))
    uses = defaultdict(set)
    for key, goals in fields.items():
        for goal in goals:
            uses[goal["requirement_id"]].add(key)
    for goals in fields.values():
        target = goals[0]["target"]
        for req in dict.fromkeys(g["requirement_id"] for g in goals):
            paths = [g["path"] for g in goals if g["requirement_id"] == req]
            for path, literal in names[req]:
                # A named path on a single receiver can be missing entirely.
                # A bare label or a multi-use promise needs a binding witness.
                if not (literal and len(uses[req]) == 1) and not any(covers(path, p) for p in paths):
                    continue
                if any(g["preserve"] == "value" and g.get("expected") is None and not g.get("upper_bound")
                       and covers(g["path"], path) for g in goals):
                    continue
                yield req, target, path, req, None
                if target.get("side") == "input":
                    missing[target["instruction_id"], target["index"]].append((path, req, None))

    if missing:
        # Only an explicit promise to archive this same result inherits
        # its uncertainty. A summary using the same Data ID stays separate.
        origins = engine.annotation["mapping"].get("fragment_paths", {})
        for req, review, sources, _ in result_links(engine.compiled, engine.index.cfg, origins):
            for path, owner, fact in (gap for source in sources for gap in missing.get(source, ())):
                if review.get("inherit") and review["inherit"] != owner:
                    continue
                if covers(review["path"], path):
                    yield req, review["target"], path, owner, fact
                elif covers(path, review["path"]):
                    yield req, review["target"], review["path"], owner, fact


def _witness(data, versions, goal, values):
    path = goal.get("path", [])
    if goal["preserve"] == "cardinality":
        # Task each is a positional projection, including a slot for missing
        # fields and duplicates. A fixed index or a filtered list cannot do this.
        prefix = path + [{"kind": "each"}]
        for ref, selected in values:
            if selected[:len(prefix)] == prefix:
                return [ref]
    if goal["preserve"] == "shape" and not path:
        keys = object_keys(data, versions)
        if keys:
            members = {}
            for ref, selected in values:
                if selected and isinstance(selected[0], str):
                    members.setdefault(selected[0], ref)
            if keys <= members.keys():
                return sorted(members[k] for k in keys)


def link_observations(data, goals, roots):
    """Keep the stated constraints and their provenance, but seed only the basis.

    Work on bound, active occurrences before the queue runs. A projection
    still has to preserve membership even when the count isn't a separate fact.
    """
    plain = {g["id"]: g for g in goals if g.get("expected") is None
             and g["preserve"] in {"value", "cardinality", "shape"}}
    groups, identical = defaultdict(dict), defaultdict(dict)
    for ref, row in roots.items():
        goal = plain.get(row["seed_goal_id"])
        node = row["node"]
        if not goal or row["conservative"] or row["parents"] or not node["data_ids"]:
            continue
        if not {"task_operand", "task_value", "task_output_binding"}.intersection(row["rules"]):
            continue
        use = (goal["requirement_id"], target_key(goal["target"]), node["kind"],
               node["operation_id"], node["slot"], tuple(node["data_ids"]))
        groups[use][ref] = goal
        if (goal["preserve"] == "value" and not row.get("excluded_paths")
                and not row.get("selector_ref") and not row.get("outcome_data_ids")):
            # A concrete invocation and occurrence encode the active case.
            # No scope or condition is transferred from one promise to another.
            identity = (*use[1:], node.get("instruction_id"), target_key(goal.get("path", [])))
            identical[identity][ref] = goal
    for group in groups.values():
        values = sorted((key, g.get("path", [])) for key, g in group.items() if g["preserve"] == "value")
        if not values:
            continue
        for key, goal in group.items():
            row = roots[key]
            parents = _witness(data, row["node"]["data_ids"], goal, values)
            if parents:
                row["parents"] = parents
                row["derived_goal_id"] = goal["id"]
                row["seed_goal_id"] = None

    # Keep one raw trace per obligation, but evaluate an identical active
    # value just once. Do not collapse distinct declarations within a duty.
    shared = set()
    for group in identical.values():
        if len({g["requirement_id"] for g in group.values()}) < 2:
            continue
        first = min(group, key=lambda k: (group[k]["requirement_id"], group[k]["id"]))
        for key, goal in group.items():
            if goal["requirement_id"] == group[first]["requirement_id"]:
                continue
            row = roots[key]
            row.update(parents=[first], derived_goal_id=goal["id"], seed_goal_id=None)
            row["rules"] = sorted([*row["rules"], "shared_observation"])
            shared.add(key)
    return shared


def origins(data, version, path, lookup, seen=frozenset()):
    """Resolve only copies, retaining a missing witness for any unproved alternative."""
    if version in seen:
        yield None
        return
    found = lookup(version, path)
    if found is not None:
        yield found
        return
    seen = seen | {version}
    value = data[version]
    content = value["content"]
    variants = content["variants"] if content["form"] == "loop_summary" else [value]
    for choice in variants:
        c = choice["content"]
        if c["form"] == "selection":
            yield from origins(data, c["base"], c["path"] + path, lookup, seen)
            continue
        parts = c.get("updates", c.get("parts", ()))
        part = next((p for p in parts if covers(p["path"], path)), None)
        if part:
            yield from origins(data, part["data"], path[len(part["path"]):], lookup, seen)
        elif c["form"] in {"field_updates", "whole_except"} and not any(
                overlaps(k, path) for k in c.get("excluded_parts", [p["path"] for p in parts])):
            yield from origins(data, c["base"], path, lookup, seen)
        elif value.get("origin", {}).get("part_of"):
            origin = value["origin"]
            yield from origins(data, origin["part_of"], origin["path"] + path, lookup, seen)
        else:
            yield None


class OutputProjections:
    """Interpret existing closed field relations on actual computed versions."""

    def __init__(self, engine):
        self.data = engine.index.data
        self.contracts = getattr(engine, "contracts", None)
        self.parts = {}
        self.frames = defaultdict(list)
        self.copies = {}
        if not hasattr(self.contracts, "entry"):
            return
        for key, op in engine.ops.items():
            if op["spec"]["op"] != "compute":
                continue
            entry = self.contracts.entry(key)
            parts = entry and entry["contract"].get("output_parts")
            if not parts:
                continue
            scope = self.contracts.reviewed(entry)
            if not scope["available"] or scope["output_parts"]["decision"]["status"] not in {"compiled", "accepted"}:
                continue
            self.parts[key] = parts
            record = op["record"]
            for frame in record.get("alternatives") or [record]:
                for outputs in frame["outputs"]:
                    for version in outputs:
                        self.frames[version].append((key, frame["inputs"]))

    def copied(self, version, path):
        """Return the exact source coordinates only for a recorded one-to-one copy."""
        sources = set()
        for key, inputs in self.frames.get(version, ()):
            at = key, tuple(path)
            if at not in self.copies:
                self.copies[at] = self.contracts.original_value(key, path)
            binding = self.copies[at]
            if not binding or not inputs[binding[0]]:
                return ()
            slot, suffix = binding
            sources.update((v, tuple(suffix)) for v in inputs[slot])
        return sorted(sources)

    def fields(self, version, path):
        """Closed concrete value parts under this prefix. Open siblings keep the remainder."""
        if version not in self.frames or any(c["form"] != "opaque"
                                              for c in _select(self.data, version, path, frozenset())):
            return ()
        pieces = set()
        for key in {op for op, _ in self.frames.get(version, ())}:
            parts = [p for p in self.parts[key] if overlaps(path, p["path"])]
            if not parts or any(p["property"] != "value" or not covers(path, p["path"])
                                or any(isinstance(k, dict) for k in p["path"]) for p in parts):
                return ()
            pieces.update(tuple(p["path"]) for p in parts)
        return sorted(pieces, key=str)

    def collection(self, version, path, goals, *, array=False, copies=()):
        """Prove the entire vector only if its length and EVERY value part are covered."""
        count = next((i for i, g in goals if g["property"] == "cardinality"
                      and g["path"] == path and not g["excluded_paths"]), None)
        if count is None:
            return
        each = {"kind": "each"}
        values = [(i, g["path"]) for i, g in goals if g["property"] == "value"
                  and not g["excluded_paths"] and g["path"][:len(path)+1] == path + [each]]
        if not values:
            return
        for i, selected in values:
            if selected == path + [each]:
                def is_array(v, p):
                    options = _select(self.data, v, list(p), frozenset())
                    return options and all(c["form"] in {"mapped_collection", "accumulated_collection"}
                            or c["form"] == "literal" and isinstance(c["value"], list)
                            or c["form"] == "opaque" and array and not c.get("known_object") for c in options)
                if all(is_array(v, p) for v, p in copies or [(version, path)]):
                    return sorted([i, count])

        def evidence(identity, prefix):
            if identity not in self.frames:
                return None
            refs = set()
            for key in {op for op, _ in self.frames[identity]}:
                parts = [p for p in self.parts[key] if overlaps(prefix, p["path"])]
                if {"property": "cardinality", "path": prefix} not in parts:
                    return False
                for part in parts:
                    if part["property"] == "cardinality" and part["path"] == prefix:
                        continue
                    if part["property"] != "value" or part["path"][:len(prefix)+1] != prefix + [each]:
                        return False
                    need = path + part["path"][len(prefix):]
                    match = next((i for i, selected in values if covers(selected, need)), None)
                    if match is None:
                        return False
                    refs.add(match)
            return refs

        choices = list(origins(self.data, version, path, evidence))
        if choices and all(choices):
            return sorted({count}.union(*choices))

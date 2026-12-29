"""Keep content carriage distinct from purely computational influence."""
from __future__ import annotations

from collections import defaultdict
from copy import copy

from skillflow.common.llm.recording import canonical_sha256
from skillflow.propagation.facts.ranges import covers, embed, prefix, select


def _expression_uses(expression, property="value", path=None):
    """Use the already validated expression vocabulary, not opcode names."""
    path = [] if path is None else path
    op = expression["op"]
    if op == "ref":
        return [(expression["value"], {"property": property, "path": path})]
    if op == "literal":
        return []
    if op == "field":
        return _expression_uses(expression["arg"], property, expression["path"] + path)
    if op in {"present", "count", "not"}:
        return _expression_uses(expression["arg"], {"present": "presence", "count": "cardinality", "not": "truth"}[op])
    if op in {"and", "or"}:
        return [use for argument in expression["args"] for use in _expression_uses(argument, "truth")]
    return [use for side in ("left", "right") for use in _expression_uses(expression[side])]


def _expression_influence(signal, uses):
    """Count/presence never manufacture a dependency on member field values."""
    for use in uses:
        path = use["path"]
        if any(covers(p, path) for p in signal["excluded_paths"]):
            continue
        if not (prefix(path, signal["path"]) or prefix(signal["path"], path)):
            continue
        if use["property"] in {"cardinality", "presence", "shape"}:
            if signal["property"] == use["property"] and signal["path"] == path:
                return True
            if signal["property"] == "value" and len(signal["path"]) > len(path):
                continue
            if use["property"] == "presence" and signal["property"] == "value" and signal["path"] == path:
                continue
        return True
    return False


def field_edges(engine, edges):
    """Refine opaque dependencies only for reviewed, exhaustive forward relations.

    Keep the actual input occurrence on each edge. The same Data may occupy
    two slots, or be paired with different outputs on distinct alternatives.
    """
    from skillflow.propagation.backward.contracts import _copy_source

    replaced, depth = set(), 0
    if not getattr(engine, "contracts", None):
        return replaced, depth
    for key, info in engine.ops.items():
        operation = info["spec"]["op"]
        if operation not in {"compute", "receive"}:
            continue
        entry = engine.contracts.entry(key)
        if not entry:
            continue
        if operation == "receive":
            # The paired receive records the actual request arguments in the
            # same order. Its receiver is never an argument. Older inverse-only
            # rows make no assertion about returned content.
            rules = [r for r in entry["contract"].get("result_needs", ()) if r.get("relation")]
        else:
            rules = entry["contract"]["rules"]
        if not rules or not rules[0].get("relation"):
            continue
        reviewed = engine.contracts.reviewed(entry)
        if (not reviewed["available"]
                or reviewed.get("output_parts") and reviewed["output_parts"]["decision"]["status"] not in {"accepted", "compiled"}):
            continue
        by_slot = defaultdict(list)
        for rule in rules:
            output = rule["output"]
            depth += len(output["path"])
            transfer = engine.contracts.transfer(key, output, forward_rule=rule)
            # Unverified selection or output scope cannot prove either a
            # plaintext copy or independence of this result from an input.
            unverified = any(g["input_index"] is None for g in transfer["gaps"])
            for row in rule["inputs"]:
                slot = row["input_index"]
                uses, copy = [], None
                for use in transfer["requirements"]:
                    if use["input_index"] != slot:
                        continue
                    if _copy_source(rule, slot, use):
                        copy = use["path"]
                    else:
                        uses.append(use)
                gaps = [g for g in transfer["gaps"] if g["input_index"] == slot]
                if unverified:
                    uses, copy, gaps = [], None, [{"property": "value", "path": []}]
                by_slot[slot].append((output, copy, uses, gaps))
        if operation == "receive":
            # Partial interface evidence closes only the named value fields.
            # Keep unknown siblings possible, without swallowing the known ones.
            covered = [rule["output"]["path"] for rule in rules if rule["output"]["property"] == "value"]
            if [] not in covered:
                remainder = {"property": "value", "path": [], "excluded_paths": covered}
                for fields in by_slot.values():
                    fields.append((remainder, None, [], [{"property": "value", "path": []}]))
        record = info["record"]
        pairs = {(source, target, slot) for alt in record.get("alternatives") or [record]
                 for slot, inputs in enumerate(alt["inputs"]) for source in inputs
                 for outputs in alt["outputs"] for target in outputs}
        for source, target, slot in sorted(pairs):
            replaced.add((source, target))
            edges[source].append((target, "field_relation", (key, slot, by_slot[slot])))
    return replaced, depth


def _field_use(signal, use):
    if any(covers(p, signal["path"]) for p in use.get("excluded_paths", ())):
        return False
    if use.get("information_bound") is False:
        # A rejected claim does not establish a narrow property bound.
        use = {**use, "property": "value"}
    if signal["property"] == "presence" and use.get("if_present"):
        use = {**use, "property": "presence"}
    if signal["property"] != "value" and use["property"] != "value" and signal["property"] != use["property"]:
        return False
    return _expression_influence(signal, [use])


def field_signals(signal, parameter, *, projection=select):
    """Map content and influence separately. A selection key is never copied."""
    _, _, rules = parameter
    for output, copy, uses, gaps in rules:
        if any(_field_use(signal, gap) for gap in gaps):
            yield {**signal, "excluded_paths": [], **output, "relation": "possible"}
            continue
        if copy is not None:
            # A particular member may or may not be the selected one. A
            # declaration valid for every candidate follows the original value.
            each = {"kind": "each"}
            uncertain = any(step == each and part != each for step, part in zip(copy, signal["path"]))
            relevant = [p for p in signal["excluded_paths"] if prefix(p, copy) or prefix(copy, p)]
            excluded = [p for p in relevant if covers(p[:len(copy)], copy)]
            uncertain |= len(excluded) != len(relevant)
            copied = projection({**signal, "excluded_paths": excluded}, copy)
            if copied is not None:
                if uncertain:
                    copied["relation"] = "possible"
                candidate = embed(copied, output["path"])
                # A separate presence/count/shape rule owns that property,
                # even when a surrounding value has a precise copy source.
                if candidate["property"] == "value" or not any(
                        part["property"] == candidate["property"] and len(part["path"]) == len(candidate["path"])
                        and covers(part["path"], candidate["path"]) for part, *_ in rules):
                    yield candidate
        if any(_field_use(signal, use) for use in uses):
            yield {**signal, **output, "excluded_paths": [],
                   "relation": "possible" if signal["relation"] == "possible" else "derived"}


def _opaque_updates(engine):
    """Identify a whole-state derivation that consumes the overwritten version."""
    before = defaultdict(set)
    for info in engine.ops.values():
        if info["spec"]["op"] == "write":
            for change in info["record"]["changes"]:
                for new in set(change["after"]).difference(change["before"]):
                    before[new].update(change["before"])
    updates = {}
    if not before:
        return updates
    for key, info in engine.ops.items():
        if info["spec"]["op"] != "compute":
            continue
        record = info["record"]
        for alt in record.get("alternatives") or [record]:
            for target in (x for values in alt["outputs"] for x in values if x in before):
                old = before[target].intersection(v for ids in alt["inputs"] for v in ids)
                entry = engine.contracts.entry(key)
                if not old or not entry:
                    continue
                rules = entry["contract"]["rules"]
                if (len(rules) == 1 and (rules[0].get("relation") or {}).get("kind") == "derived"
                        and rules[0]["output"] == {"property": "value", "path": []}
                        and all(row["required"] == [{"property": "value", "path": []}]
                                for row in rules[0]["inputs"])):
                    updates.setdefault((key, target), set()).update(old)
    return updates


def _known_paths(data, ids):
    paths = {}
    seen = set()
    def add(identity, base):
        if (identity, canonical_sha256(base)) in seen or len(base) > 32:
            return
        seen.add((identity, canonical_sha256(base)))
        content = data.get(identity, {}).get("content", {})
        if content.get("form") in {"known_parts", "constructed"}:
            for part in content.get("parts", []):
                path = base + part["path"]
                paths[canonical_sha256(path)] = path
                children = [part["data"]] if "data" in part else part.get("data_ids", [])
                for child in children:
                    add(child, path)
        for path in content.get("excluded_paths", []):
            full = base + path
            paths[canonical_sha256(full)] = full
    for identity in ids:
        add(identity, [])
    return list(paths.values())


def _literal_fields(value, path):
    if isinstance(value, dict):
        for name in sorted(value):
            yield [*path, name]
            yield from _literal_fields(value[name], [*path, name])
    elif isinstance(value, list):
        for index, member in enumerate(value):
            yield from _literal_fields(member, [*path, index])


def _field_paths(data, identity, seen=frozenset()):
    """Enumerate named members of recorded values, including overlays and literal objects."""
    if identity in seen:
        return
    parents = seen | {identity}
    bases = {}

    def paths(content):
        form = content["form"]
        if form == "literal":
            yield from _literal_fields(content["value"], [])
        elif form == "loop_summary":
            for variant in content["variants"]:
                yield from paths(variant["content"])
        elif form in {"whole_except", "field_updates", "selection"}:
            selector = content.get("path", [])
            for path in _field_paths(data, content["base"], parents):
                if covers(selector, path):
                    yield path[len(selector):]
        elif form == "accumulated_collection":
            from skillflow.propagation.backward.constraints.control import collection_size
            base = content["base"]
            if base not in bases:
                yield from _field_paths(data, base, parents)
                bases[base] = collection_size(data, base)
            size = bases[base]
            for path in _field_paths(data, content["added"], parents):
                if content["mode"] == "item":
                    yield [size if size is not None else {"kind": "each"}, *path]
                elif path:
                    index = size + path[0] if size is not None and type(path[0]) is int else {"kind": "each"}
                    yield [index, *path[1:]]
        elif form == "mapped_collection":
            from skillflow.propagation.backward.overlap import mapped_selector
            for member in content["members"]:
                selector = mapped_selector(data, content, member)
                for item in member["values"]:
                    for path in _field_paths(data, item, parents):
                        yield [selector, *path]
        for part in content.get("parts", content.get("updates", [])):
            yield part["path"]
            for path in _field_paths(data, part["data"], parents):
                yield part["path"] + path

    yield from paths(data[identity]["content"])


def _observed_fields(engine, node, path_cache):
    """A declaration, an exclusion or a demand alone does not prove a field is present."""
    from skillflow.propagation.facts.presence import range_presence
    candidates = {}
    for data_id in node["data_ids"]:
        if data_id not in path_cache:
            paths = {canonical_sha256(p): p for p in _field_paths(engine.index.data, data_id)
                     if p and type(p[-1]) is str}
            path_cache[data_id] = [p for p in paths.values()
                                   if range_presence(engine.index.data, data_id, p) == "present"]
        for path in path_cache[data_id]:
            candidates.setdefault(canonical_sha256(path), (path, set()))[1].add(data_id)
    # Literal CFG operands do not acquire a Data ID until a recorded use.
    if not node["data_ids"] and node["kind"] == "ir_input":
        operand = engine.index.instructions[node["instruction_id"]]["inputs"][node["slot"]]
        if operand["type"] == "literal":
            for path in _literal_fields(operand["literal_value"], []):
                candidates[canonical_sha256(path)] = (path, set())
    for key in sorted(candidates, key=lambda k: (len(candidates[k][0]), str(candidates[k][0]))):
        path, versions = candidates[key]
        yield path, sorted(versions)


def _literal_object_paths(engine, node):
    """Enumerate only explicit object keys at this exact CFG or operation input."""
    ir, slot = node["instruction_id"], node["slot"]
    if node["kind"] == "op_input":
        binding = engine.slots(node["operation_id"]).get(slot)
        if not binding or binding[0]["kind"] not in {"input", "literal"}:
            return
        ref = binding[0]
    elif node["kind"] == "ir_input":
        ref = {"kind": "input", "index": slot}
    else:
        return
    if ref["kind"] == "input":
        operand = engine.index.instructions[ir]["inputs"][ref["index"]]
        if operand["type"] != "literal":
            return
        value = operand["literal_value"]
    else:
        value = ref["value"]
    pending = [([], value)]
    while pending:
        base, obj = pending.pop()
        if isinstance(obj, dict):
            for key in sorted(obj):
                path = [*base, key]
                yield path
                pending.append((path, obj[key]))

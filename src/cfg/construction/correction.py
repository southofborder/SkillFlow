"""Plan and apply bounded graph fact updates without regenerating accepted material."""

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import replace
from typing import Any

from pydantic import ValidationError

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import Digest, StrictRecord, Text, validate_source_ref
from skillflow.common.validation import structural_error
from skillflow.cfg.construction.facts import assemble_graph_facts, instruction_ref, source_digest


IDENTITY = "skillflow-graph-slot-plan-v5"


class Update(StrictRecord):
    slot_id: Text
    value: Any


class Updates(StrictRecord):
    plan_sha256: Digest
    updates: list[Update]


GRAPH_UPDATES_SCHEMA = Updates.model_json_schema()


def _edges(block):
    exit = block["exit"]
    kind = exit["kind"]
    if kind == "jump":
        return [(block["ref"], exit["target"], None)]
    if kind == "branch":
        return [(block["ref"], arm["target"], arm["condition"]) for arm in exit["arms"]]
    if kind == "outcome_dispatch":
        return [(block["ref"], exit["on_" + role], role) for role in ("return", "throw")]
    return []


def _uses(block):
    exit = block["exit"]
    values = [value for op in block["operations"] for value in op["inputs"]]
    values.extend(exit.get("values", exit.get("conditions", exit.get("inputs", []))))
    return {value["result"] for value in values if "result" in value}


def _definitions(block):
    return {ref for op in block["operations"] for ref in op["outputs"]}


def _returns(blocks):
    return Counter(canonical_sha256(block["exit"]["values"]) for block in blocks
                   if block["exit"]["kind"] == "return")


def _acquisition_slot(facts, bi, sources):
    old = facts["blocks"][bi]
    ref = old["ref"]
    peers = [block for index, block in enumerate(facts["blocks"]) if index != bi]
    peer_edges = [edge for block in peers for edge in _edges(block)]
    outside_uses = set().union(*(_uses(block) for block in peers))
    boundary = {
        "inbound_control": [list(edge) for edge in peer_edges if edge[1] == ref],
        "outbound_control": [[target, guard] for _, target, guard in _edges(old) if target != ref],
        "inbound_results": sorted(_uses(old) - _definitions(old)),
        "outbound_results": sorted(_definitions(old) & outside_uses),
        "return_values": dict(_returns([old])),
    }
    return {"slot_id": "cfg_actions_" + canonical_sha256(ref)[:24], "kind": "action_region",
            "path": ["blocks", bi], "target": ref, "old_value": deepcopy(old), "boundary": boundary,
            "source_refs": deepcopy(sources), "new_block_prefix": ref + "."}


def _acquisition_slots(assembly, slots, gaps):
    """Offer one block edit for a rejected acquisition, including its operand errors."""
    regions = {}
    for gap in gaps:
        if gap["code"] != "acquisition_shape" or gap.get("slot_id") not in slots:
            continue
        bi = slots[gap["slot_id"]]["path"][1]
        block = assembly.facts["blocks"][bi]
        operations = block["operations"]
        sources = []
        for site in [*operations, block["exit"]]:
            if site.get("source") and site["source"] not in sources:
                sources.append(site["source"])
        region = _acquisition_slot(assembly.facts, bi, sources)
        region["editable_action_refs"] = [op["ref"] for i, op in enumerate(operations)
            if i == 0 or any("context_key" in value for value in op["inputs"])]
        regions[bi] = region
    for bi, region in regions.items():
        covered = {key for key, slot in slots.items() if slot["path"][:2] == ["blocks", bi]}
        for gap in gaps:
            if gap.get("slot_id") in covered:
                gap["slot_id"] = region["slot_id"]
        for key in covered:
            path = slots[key]["path"]
            if len(path) >= 5 and path[2] == "operations":
                ref = region["old_value"]["operations"][path[3]]["ref"]
                if ref not in region["editable_action_refs"]:
                    region["editable_action_refs"].append(ref)
            del slots[key]
        slots[region["slot_id"]] = region
    return regions


def structural_slots(assembly):
    slots, gaps = deepcopy(assembly.slots), deepcopy(assembly.gaps)
    # One missing source definition can have many callers. A repair supplies
    # the body once, without rewriting any of those calls or their arguments.
    for gap in gaps:
        if gap["code"] not in {"missing_function_body", "missing_declaration", "missing_function_exit"}:
            continue
        entry = gap["local_entry"]
        key = "cfg_function_" + canonical_sha256(entry)[:24]
        gap["slot_id"] = key
        slot = slots.setdefault(key, {"slot_id": key, "kind": "function_body", "target": entry,
                                      "path": ["functions", entry], "source": gap["source"]})
        if "name" in gap:
            slot.update(name=gap["name"], public=gap["public"])
        if gap["code"] == "missing_function_exit":
            indices = gap["block_indices"]
            slot.update(block_indices=indices, old_value=[assembly.facts["blocks"][i] for i in indices])
    regions = _acquisition_slots(assembly, slots, gaps)
    from skillflow.cfg.construction.occurrence_region import occurrence_slots
    occurrence_slots(assembly, slots, gaps, regions)
    return slots, gaps, regions


def _context(assembly, slots):
    """Display known producer identities even when the only base is an incomplete draft."""
    rows = assembly.facts.get("blocks")
    if not slots or not isinstance(rows, list):
        return []
    affected = {bi for slot in slots.values() if slot["path"][0] == "blocks"
                for bi in slot.get("block_indices", [slot["path"][1]])}
    declarations = {slot["target"] for slot in slots.values() if slot["kind"] == "function_body"}
    if declarations:
        affected.update(i for i, block in enumerate(rows)
                        if any(op.get("local_entry") in declarations for op in block["operations"]))
    known = {bi: block for bi, block in enumerate(rows) if isinstance(block, dict)
             and isinstance(block.get("ref"), str) and block["ref"]}
    roots = {block["ref"] for bi, block in known.items() if bi in affected}
    predecessors = defaultdict(set)
    block_edges = {}
    for block in known.values():
        ref, exit = block["ref"], block.get("exit")
        if not isinstance(exit, dict):
            continue
        if exit.get("kind") == "jump":
            raw = [(ref, exit.get("target"), None)]
        elif exit.get("kind") == "branch" and isinstance(exit.get("arms"), list):
            raw = [(ref, arm.get("target"), arm.get("condition")) for arm in exit["arms"] if isinstance(arm, dict)]
        elif exit.get("kind") == "outcome_dispatch":
            raw = [(ref, exit.get("on_" + role), role) for role in ("return", "throw")]
        else:
            raw = []
        block_edges[ref] = [edge for edge in raw if isinstance(edge[1], str)]
        for source, target, _ in block_edges[ref]:
            predecessors[target].add(source)
    upstream, pending = set(), list(roots)
    while pending:
        ref = pending.pop()
        if ref not in upstream:
            upstream.add(ref)
            pending.extend(predecessors[ref] - upstream)
    connected = {target for ref in roots for _, target, _ in block_edges.get(ref, [])}
    result = []
    for block in known.values():
        ref = block["ref"]
        if roots and ref not in upstream | connected:
            continue
        operations = block.get("operations")
        compact = []
        for row in operations if isinstance(operations, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("ref"), str):
                continue
            names = assembly.id_map.get("instructions", {})
            compact.append({key: row[key] for key in ("ref", "opcode", "outputs", "source")
                            if key in row and row[key] is not None})
            if declarations and row.get("local_entry") in declarations:
                compact[-1].update(local_entry=row["local_entry"], inputs=row["inputs"])
            compiled = names.get(instruction_ref(ref, row["ref"]))
            if compiled is not None:
                compact[-1]["canonical_instruction"] = compiled
        result.append({"block_ref": ref, "operations": compact,
            "control_edges": [list(edge) for edge in block_edges.get(ref, [])
                              if edge[0] in roots or edge[1] in roots]})
    return result


def plan_graph_repair(assembly, *, files):
    """Only compilation gaps determine the editable part of a graph."""
    if assembly.source_sha256 != source_digest(files):
        raise ValueError("Graph repair source differs from the assembled facts")
    if assembly.cfg is not None and assembly.gaps:
        raise ValueError("An accepted graph cannot carry assembly failures")
    slots, gaps, regions = structural_slots(assembly)
    from skillflow.cfg.construction.call_region import register_slots
    register_slots(assembly, slots, gaps, regions, files)
    body = {"identity": IDENTITY, "base": {key: value for key, value in assembly.to_receipt().items()
            if key not in {"facts", "slots", "gaps", "id_map"}},
        "mode": "slots" if slots else "unaddressable" if assembly.gaps else "no_patch",
        "slots": slots, "gaps": gaps, "context": _context(assembly, slots)}
    if assembly.defer_calls and any(slot["kind"] == "function_body" for slot in slots.values()):
        body["existing_entries"] = {b["ref"]: b["function"]["source"]
                                    for b in assembly.facts["blocks"] if b.get("function")}
    return {**body, "plan_sha256": canonical_sha256(body)}


def _replace(facts, path, value):
    parent = facts
    for step in path[:-1]:
        parent = parent[step]
    parent[path[-1]] = deepcopy(value)


def _constraint_views(old, blocks, files):
    """Verify each old block restriction across a split or at its cited source action."""
    original = {op["ref"]: op for op in old["operations"]}
    constraints = old.get("constraints", [])
    views = deepcopy(blocks)
    relocated = Counter()
    for block in views:
        if any(item not in constraints for item in block.get("constraints", [])):
            raise ValueError("An acquisition split cannot introduce a block restriction")
        for op in block["operations"]:
            prior = original.get(op["ref"], {})
            current = op.get("constraints", [])
            retained = prior.get("constraints", [])
            if current == retained:
                continue
            if current[:len(retained)] != retained or op.get("source") != prior.get("source") or not op.get("source"):
                raise ValueError("A relocated block restriction needs the original action and its cited source")
            validate_source_ref(op["source"], files)
            added = current[len(retained):]
            if any(item not in constraints for item in added):
                raise ValueError("An acquisition split must preserve existing action restrictions")
            relocated.update(added)
            if "constraints" in prior:
                op["constraints"] = retained
            else:
                op.pop("constraints", None)
    for constraint, count in Counter(constraints).items():
        per_block = [b.get("constraints", []).count(constraint) for b in views]
        if not (all(n == count for n in per_block) and relocated[constraint] == 0
                or not any(per_block) and relocated[constraint] == count):
            raise ValueError("Keep each restriction across the split or attach it to its cited source action")
    return views


def _same_outside(before, after, writable):
    if not writable or before == after:
        return before == after
    if () in writable:
        return True
    if isinstance(before, dict) and isinstance(after, dict):
        missing = object()
        entries = [(k, before.get(k, missing), after.get(k, missing)) for k in before.keys() | after.keys()]
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        entries = [(i, a, b) for i, (a, b) in enumerate(zip(before, after))]
    else:
        return False
    return all(_same_outside(a, b, {p[1:] for p in writable if p[0] == k}) for k, a, b in entries)


def _check_acquisition(old, blocks, slot, files, allowed):
    """An acquisition split is a straight line with the original exit and observable order."""
    editable = set(slot["editable_action_refs"])
    protected = {op["ref"]: op for op in old["operations"] if op["ref"] not in editable}
    original = {op["ref"]: op for op in old["operations"]}
    def covered(span, refs):
        return span and any(span["file"] == r["file"] and r["start_line"] <= span["start_line"]
                            and span["end_line"] <= r["end_line"] for r in refs)

    def roles(op):
        parts = op.get("source_actions") or [{"role": op.get("role"), "kind": op["opcode"]}]
        return [action.get("role") or action["kind"] for action in parts]

    blocks = _constraint_views(old, blocks, files)
    for i, block in enumerate(blocks):
        end = block["exit"]
        if i == len(blocks) - 1:
            sequential = end == old["exit"]
        else:
            sequential = (end["kind"] == "jump" and end["target"] == blocks[i + 1]["ref"]
                          and not end.get("constraints"))
        if not sequential:
            raise ValueError("An acquisition split uses sequential jumps and keeps the original exit on its last block")
    receives = {ref for ref in editable if roles(original[ref]) == ["receive"]
                and any("context_key" in v for v in original[ref]["inputs"])}
    retained = set(original) - receives

    def check_anchor(span):
        if not covered(span, slot["source_refs"]):
            raise ValueError("A changed action or control site must cite the source of the acquisition block")

    encountered = set()
    for block in blocks:
        for op in block["operations"]:
            ref = op["ref"]
            if ref in encountered:
                raise ValueError("Action references must be unique across the local replacement region")
            encountered.add(ref)
            if ref in protected and op != protected[ref]:
                raise ValueError("An unaffected action changed in the action region")
            if ref in retained and ref in editable:
                writable = set(allowed[ref])
                for i, (prior, current) in enumerate(zip(original[ref]["inputs"], op["inputs"])):
                    if "context_key" in prior and "result" in current:
                        writable.add(("inputs", i))
                if not _same_outside(original[ref], op, writable):
                    raise ValueError("Keep the existing action and change only its authorized fields or raw input binding")
            if ref not in retained and any(role not in {"receive", "value"} for role in roles(op)):
                raise ValueError("An acquisition repair may introduce only source acquisitions and local value bindings")
            if op != original.get(ref):
                check_anchor(op.get("source"))
                for part in op.get("source_actions", []):
                    check_anchor(part.get("source"))
            if ref in editable and original[ref].get("constraints", []) != op.get("constraints", []):
                raise ValueError("Preserve the action constraints")
        if block["exit"] != old["exit"]:
            check_anchor(block["exit"].get("source"))
    if not retained <= encountered:
        raise ValueError("The action region removed an unaffected action")
    if any(op.get("constraints") and ref not in encountered for ref, op in original.items()):
        raise ValueError("Cannot retire an action with a surviving declared restriction")
    def sequence(ops):
        events = []
        for op in ops:
            ref = op["ref"]
            events.extend(("key", v["context_key"], op["source"]) for v in op["inputs"] if "context_key" in v)
            if ref in retained:
                events.append(("action", ref))
        return events
    expected = sequence(old["operations"])
    actual = sequence(op for block in blocks for op in block["operations"])
    if len(actual) != len(expected) or any(a != b and not (
            a[:2] == b[:2] and a[0] == "key" and b[2] and covered(a[2], [b[2]]))
            for a, b in zip(actual, expected)):
        raise ValueError("An acquisition split must preserve the order of existing actions and context-key reads")


def _acquisition_changes(assembly, slot, rows, files):
    facts = assembly.facts
    # First validate the local wire types before reading the promised boundary.
    from skillflow.cfg.construction.facts import Block

    if not isinstance(rows, list) or not rows:
        raise ValueError("A region value is a nonempty array of blocks")
    normalized = [Block.model_validate(row).model_dump(mode="json", exclude_unset=True) for row in rows]
    root = slot["target"]
    names = [block["ref"] for block in normalized]
    if names[0] != root or len(set(names)) != len(names) or any(
            not name.startswith(slot["new_block_prefix"]) for name in names[1:]):
        raise ValueError("A region must retain its entry block and use local names for new blocks")
    old_index = slot["path"][1]
    outsiders = {block["ref"] for bi, block in enumerate(facts["blocks"]) if bi != old_index}
    if outsiders.intersection(names):
        raise ValueError("A local region cannot replace an outside block")
    for block in normalized:
        for action in [*block["operations"], block["exit"]]:
            span = action.get("source")
            if span is not None:
                validate_source_ref(span, files)
    old = facts["blocks"][old_index]
    allowed = defaultdict(set)
    for field in assembly.slots.values():
        path = field["path"]
        if path[:2] == slot["path"] and len(path) >= 5 and path[2] == "operations":
            allowed[old["operations"][path[3]]["ref"]].add(tuple(path[4:]))
    _check_acquisition(old, normalized, slot, files, allowed)
    boundary = slot["boundary"]
    if any(target in names[1:] for _, target, _ in _edges(old)):
        raise ValueError("A split cannot capture a prior outside target")
    defs = set().union(*(_definitions(block) for block in normalized))
    uses = set().union(*(_uses(block) for block in normalized))
    if uses - defs != set(boundary["inbound_results"]) or not set(boundary["outbound_results"]) <= defs:
        raise ValueError("A local region must preserve its incoming and outgoing result identities")
    return normalized


def _compile_edits(assembly, edits, files):
    if not edits:
        return assembly
    merged, regions = deepcopy(assembly.facts), []
    ids = deepcopy(assembly.id_map) or None
    for _, slot, value in edits:
        if slot["kind"] == "function_body":
            current = {merged["blocks"][i]["ref"]: i for i in slot.get("block_indices", [])}
            for block in value:
                if block["ref"] in current:
                    merged["blocks"][current[block["ref"]]] = block
                else:
                    merged["blocks"].append(block)
        elif slot["kind"] in {"occurrence_region", "call_region"}:
            original = {b["ref"]: i for i, b in zip(slot["block_indices"], slot["old_value"])}
            changed = {original[b["ref"]]: [b] for b in value if b["ref"] in original}
            changed[slot["block_indices"][-1]].extend(b for b in value if b["ref"] not in original)
            regions.extend(changed.items())
        elif slot["kind"] == "action_region":
            regions.append((slot["path"][1], value))
            if ids:
                old_refs = {op["ref"] for op in slot["old_value"]["operations"]}
                exit_index = len(value) - 1
                if exit_index:
                    origin = instruction_ref(slot["target"])
                    ids["instructions"][instruction_ref(value[exit_index]["ref"])] = ids["instructions"].pop(origin)
                for block in value[1:]:
                    for op in block["operations"]:
                        if op["ref"] in old_refs:
                            origin = instruction_ref(slot["target"], op["ref"])
                            moved = instruction_ref(block["ref"], op["ref"])
                            ids["instructions"][moved] = ids["instructions"].pop(origin)
        else:
            _replace(merged, slot["path"], value)
    for index, rows in sorted(regions, reverse=True):
        merged["blocks"][index:index + 1] = rows
    return assemble_graph_facts(merged, files=files, canonical_ids=ids,
                                require_local_definitions=assembly.require_local_definitions,
                                defer_calls=assembly.defer_calls)


def _edit_components(assembly, edits):
    """Group changes that create/consume the same result version or control target."""
    parents = list(range(len(edits)))
    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    producers, consumers = defaultdict(set), defaultdict(set)

    def values(node, key):
        items = node.get(key)
        return items if isinstance(items, list) else []

    def ports(blocks):
        defines, uses = set(), set()
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if isinstance(block.get("ref"), str):
                defines.add(("block", block["ref"]))
            for operation in values(block, "operations"):
                if not isinstance(operation, dict):
                    continue
                defines.update(("result", output) for output in values(operation, "outputs")
                               if isinstance(output, str))
                uses.update(("result", operand["result"]) for operand in values(operation, "inputs")
                            if isinstance(operand, dict) and isinstance(operand.get("result"), str))
            terminator = block.get("exit", {})
            if isinstance(terminator, dict):
                for edge in [terminator, *values(terminator, "arms")]:
                    if isinstance(edge, dict) and isinstance(edge.get("target"), str):
                        uses.add(("block", edge["target"]))
                if terminator.get("kind") == "outcome_dispatch":
                    for key in ("on_return", "on_throw"):
                        if isinstance(terminator.get(key), str):
                            uses.add(("block", terminator[key]))
                for operand in [*values(terminator, "values"), *values(terminator, "conditions"), *values(terminator, "inputs")]:
                    if isinstance(operand, dict) and isinstance(operand.get("result"), str):
                        uses.add(("result", operand["result"]))
        return defines, uses

    for i, (_, slot, value) in enumerate(edits):
        if slot["kind"] in {"occurrence_region", "call_region"}:
            before, after = slot["old_value"], value
        elif slot["kind"] == "action_region":
            before, after = [slot["old_value"]], value
        else:
            path = slot["path"]
            if len(path) < 3 or path[0] != "blocks":
                continue
            original = assembly.facts["blocks"][path[1]]
            updated = deepcopy(original)
            _replace(updated, path[2:], value)
            before, after = [original], [updated]
        left, uses_before = ports(before)
        right, uses_after = ports(after)
        for k in left ^ right:
            producers[k].add(i)
        for k in uses_before ^ uses_after:
            consumers[k].add(i)
    for key, definitions in producers.items():
        linked = sorted(definitions | consumers.get(key, set()))
        for i in linked[1:]:
            parents[root(i)] = root(linked[0])
    groups = defaultdict(list)
    for i, edit in enumerate(edits):
        groups[root(i)].append(edit)
    return list(groups.values())


def apply_graph_updates(assembly, plan, updates, *, files):
    """Merge only the program-issued slots, then compile the complete new candidate."""
    checked = plan_graph_repair(assembly, files=files)
    if checked != plan:
        raise ValueError("Graph repair plan differs from its bound facts, source or scope")
    if not isinstance(updates, dict) or set(updates) != {"plan_sha256", "updates"} or not isinstance(updates["updates"], list):
        raise structural_error("cfg_slot_response", "/updates", "Expected a bound array of typed slot updates.")
    if updates["plan_sha256"] != plan["plan_sha256"]:
        raise structural_error("cfg_slot_identity", "/plan_sha256", "The reply belongs to another graph repair plan.")
    modifications, diagnostics = [], []

    def reject(index, code, message, slot_id=None, causes=()):
        diagnostics.append({"code": code, "path": f"/updates/{index}", "message": message,
                            **({"slot_id": slot_id} if slot_id is not None else {}),
                            **({"causes": deepcopy(list(causes))} if causes else {})})

    for index, row in enumerate(updates["updates"]):
        try:
            entry = Update.model_validate(row)
            canonical_sha256(entry.value)
        except ValidationError:
            reject(index, "cfg_slot_record", "Expected this record to provide its slot ID and value.")
            continue
        except (ValueError, TypeError):
            reject(index, "cfg_slot_record", "The slot value must be finite JSON.")
            continue
        slot = plan["slots"].get(entry.slot_id)
        if slot is None:
            reject(index, "cfg_slot_scope", "This slot is not writable in the bound repair plan.", entry.slot_id)
            continue
        modifications.append((index, slot, entry.value))
    edits = []
    for index, slot, value in modifications:
        path = tuple(slot["path"])
        footprint = [("blocks", b) for b in slot.get("block_indices", [])] or [path]
        if any(current[:len(other)] == other or other[:len(current)] == current
               for other_index, other_slot, _ in modifications if other_index != index
               for current in footprint
               for other in ([("blocks", b) for b in other_slot.get("block_indices", [])]
                             or [tuple(other_slot["path"])])):
            reject(index, "cfg_slot_conflict", "Two updates address overlapping facts.", slot["slot_id"])
            continue
        if slot["kind"] == "function_body":
            from skillflow.cfg.construction.facts import Block
            from skillflow.cfg.instantiation.activations import _reachable
            try:
                changed = {Block.model_validate(b).ref: b for b in value} if isinstance(value, list) else {}
            except ValidationError:
                changed = {}
            old = {b["ref"]: b for b in slot.get("old_value", [])}
            body = {**old, **changed}
            target = slot["target"]
            if (not changed or len(changed) != len(value) or not body.get(target, {}).get("function")
                    or len(_reachable(target, body)) != len(body)
                    or any(b["ref"] in changed and b["ref"] not in old for b in assembly.facts["blocks"])):
                reject(index, "missing_function_body", "Supply changed or new Block[] reachable from the requested function entry.", slot["slot_id"])
                continue
        elif slot["kind"] == "outcome_targets":
            if (not isinstance(value, dict) or set(value) != {"on_return", "on_throw"}
                    or not all(isinstance(item, str) for item in value.values())
                    or set(value.values()) != set(slot["targets"])):
                reject(index, "outcome_targets", "Assign each existing target to exactly one disposition.", slot["slot_id"])
                continue
            old = slot["old_value"]
            value = {**{key: item for key, item in old.items() if key not in {"kind", "arms", "conditions"}},
                     "kind": "outcome_dispatch", "producer": slot["producer"], "inputs": old["conditions"], **value}
        elif slot["kind"] == "call_region":
            from skillflow.cfg.construction.call_region import validate_call_region
            try:
                value = validate_call_region(assembly.facts, slot, value, files)
            except (ValueError, TypeError) as error:
                reject(index, "cfg_region_boundary", str(error), slot["slot_id"])
                continue
        elif slot["kind"] == "occurrence_region":
            from skillflow.cfg.construction.occurrence_region import validate_region
            try:
                value = validate_region(assembly.facts, slot, value, files)
            except (ValueError, TypeError) as error:
                reject(index, "cfg_region_boundary", str(error), slot["slot_id"])
                continue
        elif slot["kind"] == "action_region":
            try:
                value = _acquisition_changes(assembly, slot, value, files)
            except (ValueError, TypeError) as error:
                reject(index, "cfg_region_boundary", str(error), slot["slot_id"])
                continue
        edits.append((index, slot, value))
    result = _compile_edits(assembly, edits, files)
    if assembly.cfg is not None and result.cfg is None:
        independent = []
        components = _edit_components(assembly, edits)
        for group in components:
            candidate = _compile_edits(assembly, group, files)
            if candidate.cfg is not None:
                independent.extend(group)
            else:
                for index,slot,_ in group:
                    reject(index, "cfg_slot_rejected", "This dependency group has no independently valid merge.",
                           slot["slot_id"], candidate.gaps)
        result = _compile_edits(assembly, independent, files)
        if result.cfg is None:
            for index, slot, _ in independent:
                reject(index, "cfg_slot_merge_conflict", "Individually valid changes conflict when combined.",
                       slot["slot_id"], result.gaps)
            result = assembly
    return replace(result, patch_diagnostics=diagnostics)

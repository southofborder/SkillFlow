"""Connect collection versions to the actual incoming edges of a loop."""
import re
from collections import defaultdict

from skillflow.cfg.construction.calls import _edges, _role_for_op, _text, source_span
from skillflow.common.source.javascript import _ID


_FOR = re.compile(rf"for\s*\(\s*(?:const|let|var)\s+({_ID})\s+of\s+({_ID})\s*\)\s*\{{?")
_PUSH = re.compile(rf"({_ID})\.push\((.*)\)\s*;?", re.DOTALL)


def _walk(start, successors, excluded):
    visited, pending = set(), [start]
    while pending:
        ref = pending.pop()
        if ref not in visited and ref not in excluded:
            visited.add(ref)
            pending.extend(successors.get(ref, ()))
    return visited


def _replace_input(block, seed, current):
    for row in [*block["operations"], block["exit"]]:
        for key in ("inputs", "conditions", "values"):
            for v in row.get(key, []):
                if v.get("result") == seed:
                    v["result"] = current


def move_loop_predecessor(blocks, previous, resume):
    """Move a continuation's outgoing edges, preserving each merge value's producer."""
    tail = blocks[resume]
    for ref in _edges(tail):
        for op in blocks.get(ref, {}).get("operations", []):
            preds = op.get("metadata", {}).get("transfer_predecessors")
            if not isinstance(preds, list) or previous not in preds:
                continue
            slots = [i for i, pred in enumerate(preds) if pred == previous]
            if len(slots) > 1:
                # Several throwing actions can share a label before splitting.
                # Match by the moved result, independent of split and input order.
                moved = {name for step in tail["operations"] for name in step["outputs"]}
                slots = [i for i in slots if op["inputs"][i].get("result") in moved]
            if len(slots) == 1:
                preds[slots[0]] = resume


def _declared_updates(blocks, back, header, seed_block, exit_block, files):
    """Match existing array versions without treating arbitrary loop outputs as updates."""
    updates = {}
    seeds = {v for op in blocks[seed_block]["operations"] for v in op["outputs"]}
    for ref in back:
        b = blocks[ref]
        if not b["operations"] or b["exit"].get("on_throw") == header:
            return
        op = b["operations"][-1]
        if len(op["outputs"]) != 1:
            return
        updates[ref] = op
        seeds.intersection_update(v.get("result") for v in op["inputs"])
    if len(seeds) != 1:
        return
    seed = seeds.pop()
    versions = {ref: op["outputs"][0] for ref, op in updates.items()}
    end = blocks[exit_block]["exit"]
    # A collection expression can name the empty and nonempty versions in its
    # single return. Distinct return expressions must keep their own ports.
    paired = (end["kind"] == "return" and len(end["values"]) == len(versions) + 1
              and {v.get("result") for v in end["values"]} == {seed, *versions.values()}
              and re.match(r"(?:return\s+)?[\w$.]+\.map\s*\(", _text(source_span(end), files)) is not None)
    if not paired:
        # A source append, possibly inside a composite operation with a log or
        # projection, changes the array created by the preheader declaration.
        init = next(o for o in blocks[seed_block]["operations"] if seed in o["outputs"])
        source = _text(source_span(init), files)
        for op in updates.values():
            # An assignment such as n = xs.push(item) names the length.
            push = re.search(rf"(?:^|[;{{}})])\s*({_ID})\.push\s*\(", _text(source_span(op), files))
            if not push or not re.search(
                rf"\b(?:const|let|var)\s+{re.escape(push[1])}\s*(?::[^=]*)?=\s*\[\s*\]", source
            ):
                return
    return seed, versions, updates, paired


def carry_loop_values(facts):
    """A merge selects the previous iteration's value on a backedge.
    Transfer it there when its producer occurs at or after the merge."""
    from skillflow.cfg.construction.exceptions import _name
    from skillflow.cfg.instantiation.compact_calls import redirect, _selects_predecessor

    blocks = {b["ref"]: b for b in facts["blocks"]}
    # A direct self edge needs the same place for a version transfer as a
    # backedge through a separate continuation. Never repeat the update.
    for header, b in list(blocks.items()):
        end = b["exit"]
        if header in _edges(b) and _selects_predecessor(b):
            ref = _name(blocks, header + ".back")
            redirect(end, header, ref)
            blocks[ref] = dict(ref=ref, source_kind="normal", operations=[],
                               exit=dict(kind="jump", target=header, source=end["source"]))
            facts["blocks"].append(blocks[ref])
            move_loop_predecessor(blocks, header, ref)
    incoming = defaultdict(list)
    for ref, block in blocks.items():
        for target in _edges(block):
            incoming[target].append(ref)
    entries = {r for r, b in blocks.items() if not incoming[r] or b.get("function")} | {facts["entry"]}
    names = {n for b in blocks.values() for op in b["operations"] for n in [op["ref"], *op["outputs"]]}
    for header, block in blocks.items():
        producers = {out: i for i, row in enumerate(block["operations"]) for out in row["outputs"]}
        for i, op in enumerate(block["operations"]):
            preds = op.get("metadata", {}).get("transfer_predecessors")
            if (not preds or len(op["outputs"]) != 1 or len(preds) < 2
                    or sorted(preds) != sorted(incoming[header])):
                continue
            for pred, arg in zip(preds, op["inputs"]):
                value = arg.get("result")
                if producers.get(value, -1) < i:
                    continue
                # Reaching this exit must require passing through the header.
                parents = _walk(pred, incoming, {header})
                if entries & parents or not any(header in incoming[p] for p in parents):
                    continue
                producer, end = block["operations"][producers[value]], block["exit"]
                if end.get("producer") == producer["ref"]:
                    thrown = producer["metadata"].get("throw_output") == value
                    if end["on_return" if thrown else "on_throw"] in parents:
                        continue  # The version is absent on this outcome.
                previous = blocks[pred]
                name = _name(names, value + ".carried")
                names.add(name)
                # The copy uses the header value. Keep a protected producer next to its dispatch.
                ops = previous["operations"]
                at = -1 if previous["exit"]["kind"] == "outcome_dispatch" else len(ops)
                ops.insert(at, dict(ref=name, opcode="value", outputs=[name],
                    source=previous["exit"]["source"] or op["source"],
                    inputs=[{"result": value} for _ in incoming[pred]],
                    metadata={"transfer_predecessors": list(incoming[pred])}))
                arg["result"] = name


def connect_loop_versions(facts, files):
    """Bind authored versions before local calls consume their return values."""
    connect_collection_updates(facts, files, declared=True)


def connect_collection_updates(facts, files, *, declared=False):
    """Merge authored versions or add missing versions for an unversioned source array."""
    blocks = {b["ref"]: b for b in facts["blocks"]}
    incoming = defaultdict(list)
    successors = {ref: _edges(b) for ref, b in blocks.items()}
    for ref, dests in successors.items():
        for dest in dests:
            incoming[dest].append(ref)
    definitions = {out: (ref, op) for ref, b in blocks.items() for op in b["operations"] for out in op["outputs"]}
    for header, block in blocks.items():
        end = block["exit"]
        if (end["kind"] != "branch" or len(end["arms"]) != 2 or len(end["conditions"]) != 1
                or block["source_kind"] != "normal" or len(incoming[header]) < 2
                or any(o.get("metadata", {}).get("transfer_predecessors") for o in block["operations"])
                or not declared and not _FOR.fullmatch(_text(source_span(end), files))):
            continue
        reaching = _walk(header, incoming, set())
        starts = [t for t in successors[header] if t in reaching]
        exits = [t for t in successors[header] if t not in reaching]
        if len(starts) != 1 or len(exits) != 1 or any(t not in blocks for t in [*starts, *exits]):
            continue
        body = _walk(starts[0], successors, {header}) & reaching
        back = [p for p in incoming[header] if p in body]
        if not back or len(incoming[header]) != len(back) + 1:
            continue
        if declared:
            first = next(ref for ref in incoming[header] if ref not in back)
            binding = _declared_updates(blocks, back, header, first, exits[0], files)
            if binding:
                seed, versions, updates, paired = binding
                current = header + ".accumulated"
                if current in definitions:
                    continue
                for ref, op in updates.items():
                    op["inputs"] = [v for v in op["inputs"] if v.get("result") != versions[ref]]
                    if op["inputs"] and op["inputs"][0].get("result") == seed and _role_for_op(op) == "value":
                        op.setdefault("metadata", {}).update(collection_operation="append", accumulator_index=0)
                if paired:
                    blocks[exits[0]]["exit"]["values"] = [{"result": seed}]
                _merge(blocks, header, incoming, successors, body, exits[0], seed, versions)
            continue
        members = [op for op in blocks[starts[0]]["operations"]
                   if source_span(op) == source_span(end) and op["inputs"] == end["conditions"]
                   and _role_for_op(op) == "value" and len(op["outputs"]) == 1]
        if len(members) != 1:
            continue
        members[0].setdefault("metadata", {})["collection_operation"] = "member"
        end.setdefault("metadata", {})["collection_operation"] = "has_member"
        # A body may append on distinct success and failure exits. Take only the
        # value committed on that edge. A thrown push does not commit its value.
        updates = {}
        for ref in back:
            b = blocks[ref]
            if not b["operations"] or b["exit"].get("on_throw") == header:
                break
            op = b["operations"][-1]
            push = _PUSH.fullmatch(_text(source_span(op), files))
            if not push or _role_for_op(op) != "value" or len(op["inputs"]) < 2:
                break
            seed = op["inputs"][0].get("result")
            if seed not in definitions or definitions[seed][0] in body | {header}:
                break
            init = definitions[seed][1]
            if not re.fullmatch(rf"(?:const|let|var)\s+{re.escape(push[1])}\s*(?::[^=]*)?=\s*\[\s*\]\s*;?",
                                _text(source_span(init), files)):
                break
            updates[ref] = (seed, op, push[2])
        if not updates or len(updates) != len(back) or len({v[0] for v in updates.values()}) != 1:
            continue
        seed = next(iter(updates.values()))[0]
        current = header + ".accumulated"
        versions = {ref: ref + ".appended" for ref in updates}
        if any(v in definitions for v in [current, *versions.values()]):
            continue
        _merge(blocks, header, incoming, successors, body, exits[0], seed, versions)
        for ref, (_, op, item) in updates.items():
            op["outputs"].append(versions[ref])
            meta = op.setdefault("metadata", {})
            meta["collection_operation"] = "append"
            meta["accumulator_index"] = len(op["outputs"]) - 1
            if not re.fullmatch(_ID, item.strip()) or len(op["inputs"]) != 2 or len(op["outputs"]) != 1:
                op.setdefault("constraints", []).append(
                    "The last output is the array after appending the source item on normal completion. "
                    "The exceptional edge retains the incoming array.")


def _merge(blocks, header, incoming, successors, body, exit_block, seed, versions):
    current = header + ".accumulated"
    # Do not rename consumers also reachable without passing this header.
    outside = set()
    for root in blocks:
        if not incoming[root]:
            outside.update(_walk(root, successors, {header}))
    consumers = body | (_walk(exit_block, successors, {header}) - outside)
    for ref in consumers & blocks.keys():
        _replace_input(blocks[ref], seed, current)
    block = blocks[header]
    block["operations"].insert(0, {
        "ref": current, "opcode": "collection_merge", "role": "value", "source": source_span(block["exit"]),
        "inputs": [{"result": versions.get(ref, seed)} for ref in incoming[header]], "outputs": [current],
        "metadata": {"transfer_predecessors": incoming[header]}})

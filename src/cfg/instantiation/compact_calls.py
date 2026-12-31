"""Keep invocation arguments path-sensitive without duplicating a callee body."""
from collections import Counter

from skillflow.common.llm.recording import canonical_sha256
from skillflow.cfg.instantiation.collections import move_loop_predecessor
from skillflow.cfg.construction.calls import _edges, source_call


def _incoming(blocks):
    return Counter(t for b in blocks.values() for t in _edges(b))


def _selects_predecessor(block):
    return any(op.get("metadata", {}).get("transfer_predecessors") for op in block["operations"])


def join_argument_branches(blocks, files, owners):
    """Factor a shared final call out of a diamond. Leave argument evaluation in its own arms."""
    incoming = _incoming(blocks)
    outputs = {v for b in blocks.values() for op in b["operations"] for v in op["outputs"]}
    for branch in list(blocks.values()):
        end = branch["exit"]
        if end["kind"] != "branch" or len(end["arms"]) != 2:
            continue
        refs = _edges(branch)
        if any(ref not in blocks or incoming[ref] != 1 for ref in refs):
            continue
        arms = [blocks[ref] for ref in refs]
        if any(not a["operations"] or a["exit"]["kind"] != "jump" or a.get("function")
               or a["source_kind"] != "normal" for a in arms):
            continue
        tail = arms[0]["exit"]["target"]
        if (tail != arms[1]["exit"]["target"] or tail not in blocks or tail == branch["ref"]
                or _selects_predecessor(blocks[tail])):
            continue
        left, right = (a["operations"][-1] for a in arms)
        target = left.get("local_entry")
        if not target or target != right.get("local_entry") or left["source"] != right["source"]:
            continue
        call = source_call(left["source"], files)
        if (not call or call.receiver or call.path or len(call.args) != len(left["inputs"])
                or any(op["outputs"] or len(op["inputs"]) != len(call.args) or op.get("constraints")
                       or op.get("source_actions") or op["metadata"].keys() - {"source_instruction"}
                       for op in (left, right))):
            continue
        # The resulting port still carries undefined. The callee default is
        # selected from that value at the single invocation.
        pairs = {i: [x, y] for i, (x, y) in enumerate(zip(left["inputs"], right["inputs"]))
                 if canonical_sha256(x) != canonical_sha256(y)}
        join = branch["ref"] + ".arguments"
        names = {i: f"{join}.{i}" for i in pairs}
        if join in blocks or outputs.intersection(names.values()) or left["ref"] in names.values():
            continue
        merged = []
        for i, name in names.items():
            merged.append(dict(ref=name, opcode="value", source=end["source"], inputs=pairs[i],
                               outputs=[name], metadata={"transfer_predecessors": refs.copy()}))
            left["inputs"][i] = {"result": name}
        for arm in arms:
            arm["operations"].pop()
            arm["exit"]["target"] = join
        blocks[join] = dict(ref=join, source_kind="normal", operations=[*merged, left],
                            exit=dict(kind="jump", target=tail, source=left["source"]))
        owners[join] = owners.get(branch["ref"])
        outputs.update(names.values())


def redirect(end, old, new):
    for field in ("target", "on_return", "on_throw"):
        if end.get(field) == old:
            end[field] = new
    for arm in end.get("arms", []):
        if arm["target"] == old:
            arm["target"] = new


def skip_empty(blocks, roots, *, unlocated_only=False):
    """Bypass an empty arm, keeping distinct outcomes and predecessor selection."""
    previous = {ref: [] for ref in blocks}
    for ref, b in blocks.items():
        for target in _edges(b):
            if target in previous:
                previous[target].append(ref)
    for ref, b in list(blocks.items()):
        parents = previous[ref]
        end = b["exit"]
        if (not parents or ref in roots or b.get("function") or b["operations"] or b["source_kind"] != "normal"
                or unlocated_only and end.get("source")
                or end["kind"] != "jump" or b.get("constraints") or end.get("constraints")):
            continue
        target = end["target"]
        if (target not in blocks or target == ref or target in parents
                or len(parents) > 1 and (end.get("source") or _selects_predecessor(blocks[target]))
                or any(target in _edges(blocks[p]) for p in parents)):
            continue
        for parent in parents:
            redirect(blocks[parent]["exit"], ref, target)
        previous[target].remove(ref)
        previous[target].extend(parents)
        if len(parents) == 1:
            move_loop_predecessor(blocks, ref, parents[0])
        del blocks[ref]


def collapse_bridges(blocks, roots, *, ordered=False, published=()):
    """Elide compiler jumps inside a straight line, preserving source ops and transfer identities."""
    roots = set(roots).union(published)
    if ordered:
        skip_empty(blocks, roots)
    incoming = _incoming(blocks)
    for ref in list(blocks):
        b = blocks.get(ref)
        if not b or ref in published:
            continue
        if b["source_kind"] != "normal":
            # A public default binds after the isolated context acquisition.
            # Insert it at the start of its existing body instead of forcing a
            # second body block during acquisition lowering.
            if ordered and b["source_kind"] == "context" and b["exit"]["kind"] == "jump":
                ops, target = b["operations"], b["exit"]["target"]
                body = blocks.get(target)
                if (len(ops) == 2 and ops[1].get("metadata", {}).get("parameter_defaults")
                        and body and body["source_kind"] == "normal" and incoming[target] == 1
                        and target not in roots and not body.get("constraints")
                        and not _selects_predecessor(body)
                        and all(op["ref"] != ops[1]["ref"] for op in body["operations"])):
                    body["operations"].insert(0, ops.pop())
            continue
        while b["exit"]["kind"] == "jump" and not b["exit"].get("constraints"):
            if not ordered and b["exit"].get("metadata", {}).get("source_instruction"):
                break
            target = b["exit"]["target"]
            after = blocks.get(target)
            if (not after or target == ref or target in roots or incoming[target] != 1
                    or after["source_kind"] != "normal" or after.get("constraints")
                    or not ordered and after["exit"]["kind"] == "outcome_dispatch"):
                break
            # With one incoming jump the return slot has a single source. Keep its
            # position, result identity and call path, but no predecessor selection.
            merges = [o for o in after["operations"] if o.get("metadata", {}).get("transfer_predecessors")]
            if any(not ordered or op["opcode"] != "local_return" or len(op["inputs"]) != 1
                   or op["metadata"]["transfer_predecessors"] != [ref] for op in merges):
                break
            refs = {op["ref"] for op in b["operations"]}
            collisions = [op for op in after["operations"] if op["ref"] in refs]
            if any(not ordered or op["opcode"] != "local_return" for op in collisions):
                break
            # Arguments and the synthetic return share the call's name while
            # in separate blocks. Only the synthetic local label needs a suffix.
            if collisions:
                refs.update(o["ref"] for o in after["operations"])
                for op in collisions:
                    op["ref"] += ".result"
                    while op["ref"] in refs:
                        op["ref"] += "_"
                    refs.add(op["ref"])
            for op in merges:
                del op["metadata"]["transfer_predecessors"]
            # An argument-free public entry may start with a jump into its
            # first local call. Its initialization belongs to the entry.
            if source := b["exit"].get("metadata", {}).get("initial_state_from"):
                first = after["operations"][0] if after["operations"] else after["exit"]
                first.setdefault("metadata", {})["initial_state_from"] = source
            b["operations"].extend(after["operations"])
            b["exit"] = after["exit"]
            del blocks[target]
            move_loop_predecessor(blocks, target, ref)

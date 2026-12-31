"""Compile an ordered traversal to versioned member and control operations."""
from collections import defaultdict

from skillflow.cfg.construction.calls import source_span
from skillflow.cfg.instantiation.collections import _FOR, _walk


def ordered_traversals(cfg, files=None, records=None):
    """Bind an explicit source traversal to the existing dispatch and member.

    A private has-next value from an older ordered graph is just an alias for
    the iterable. The traversal decision belongs to the terminator alone.
    """
    from collections import Counter
    from skillflow.processing.compiler.records import _input, _row
    from skillflow.common.source.typescript import source_facts

    # A multiline callback can extend well beyond the loop header. Match its
    # opening line and the actual library signature, not a method name alone.
    maps = Counter((c["source"]["file"], c["source"]["start_line"])
                   for c in source_facts(files or {})["calls"]
                   if c.get("array_method") and c["callee"] == "map" and c["direct"])

    def traversal(op):
        if _FOR.fullmatch(op["metadata"].get("script_content", "").strip()):
            return True
        span = source_span(op)
        return span and maps[span["file"], span["start_line"]] == 1

    from skillflow.cfg.instantiation.templates import template_instances
    templates = template_instances(cfg) if records else {}

    def supplied_member(op):
        # Only an unconditional member is evidence for a typed traversal.
        # A protected read may instead fail on a non-collection operand.
        row = (records or {}).get(templates.get(op["id"], op["id"]), {})
        return any(a.get("op") == "member" and a.get("input") == _input()
                   for s in row.get("segments", []) for a in s.get("ops", []))

    blocks = cfg["blocks"]
    uses = Counter(v["identifier"] for b in blocks.values() for ir in b["instructions"]
                   for v in ir["inputs"] if v["type"] == "result")
    outgoing = defaultdict(list)
    for e in cfg["edges"]:
        outgoing[e["source_block_id"]].append(e["target_block_id"])
    result = {}
    for key, block in blocks.items():
        rows = block["instructions"]
        if not rows or len(outgoing[key]) != 2:
            continue
        end = rows[-1]
        if end["opcode"] != "dispatch" or end["metadata"].get("branch_test") != {"input_index": 0, "test": "truthy"}:
            continue
        yes, no = outgoing[key]
        members = [op for op in blocks[yes]["instructions"]
                   if op["opcode"] == "value" and op["metadata"].get("origin_ref")
                   and len(op["inputs"]) == 1
                   and ((len(op["outputs"]) == 1 and traversal(op))
                        or (op["inputs"] == end["inputs"] and supplied_member(op)))]
        if len(members) != 1:
            continue
        item, = members
        span = source_span(item)
        test = source_span(end)
        if (not test or test["file"] != span["file"] or test["start_line"] != span["start_line"]
                or key not in _walk(yes, outgoing, {no})):
            continue
        if item["inputs"] != end["inputs"]:
            alias = rows[-2] if len(rows) > 1 else None
            if (not alias or alias["opcode"] != "value" or source_span(alias) != span
                    or alias["inputs"] != item["inputs"] or alias["outputs"] != end["inputs"]
                    or uses[alias["outputs"][0]["identifier"]] != 1):
                continue
            result[alias["id"]] = _row(alias, [], [_input()])
        result[end["id"]] = _row(end, [{"op": "branch", "input": _input(), "predicate": "has_member",
                                        "true_target": yes, "false_target": no}], [])
        if supplied_member(item):
            continue  # Keep its member, projections and error routes intact.
        result[item["id"]] = _row(item, [{"op": "member", "input": _input(), "output": "selected"}],
                                 [{"kind": "local", "name": "selected"}])
    return result

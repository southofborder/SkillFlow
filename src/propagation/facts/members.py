"""Locate members of recorded append chains, including cyclic loop summaries."""
from collections import defaultdict

from skillflow.propagation.data.summary import content_options


def member_versions(data, version, index):
    """Return (possible item versions, may lack index) or None for an unmapped chain.

    An append can supply position i exactly when its base can have length i.
    Traverse only predecessors of this observed value, then count forward from
    the empty roots. Subsequent appends preserve an existing position.
    """
    if type(index) is not int or index < 0:
        return None
    following = defaultdict(set)
    pending, seen, level = [version], set(), set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        for c in content_options(data, current):
            if c["form"] == "literal" and c["value"] == []:
                level.add(current)
            elif c["form"] == "accumulated_collection" and c["mode"] == "item":
                following[c["base"]].add((current, c["added"]))
                pending.append(c["base"])
            else:
                return None
    if not level:
        return None
    missing = version in level
    for _ in range(index):
        next_level = {out for base in level for out, _ in following[base]}
        missing |= version in next_level
        if next_level == level:
            break
        level = next_level
    items = frozenset(item for base in level for _, item in following[base])
    return (items, missing) if items or missing else None

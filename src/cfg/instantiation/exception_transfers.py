"""Expose actual raised values to local callers that read their caught exception."""
from copy import deepcopy

from skillflow.cfg.instantiation.activations import _exception_uses, _reachable


def _propagate(blocks, block, op, outputs):
    """Give this exceptional edge its own exit. A bare exit may serve several producers."""
    end = block["exit"]
    escape = blocks.get(end["on_throw"])
    if not escape or escape["operations"]:
        return False
    tail = escape["exit"]
    if (tail["kind"] != "return" or tail["values"]
            or tail.get("metadata", {}).get("completion") != "throw"):
        return False
    meta = op["metadata"]
    port = meta.get("throw_output", meta.get("throw_value"))
    if port not in op["outputs"]:
        # In an ordered protected action the named outputs are all success
        # results. The caller's catch consumes a separate exceptional value.
        if len(op["outputs"]) > 1 and not meta.get("protected_action"):
            return False
        if not isinstance(port, str) or not port or port in outputs:
            port = block["ref"] + ".raised"
            while port in outputs:
                port += "_"
        outputs.add(port)
        op["outputs"].append(port)
    meta["throw_output"] = port
    name = block["ref"] + ".propagate"
    while name in blocks:
        name += "_"
    copy = deepcopy(escape)
    copy["ref"] = end["on_throw"] = name
    copy["exit"]["values"] = [{"result": port}]
    blocks[name] = copy
    return True


def connect_exception_values(blocks):
    """Follow implicit unwinding and explicit propagation before specializing local calls."""
    pending = []
    outputs = {name for b in blocks.values() for op in b["operations"] for name in op["outputs"]}
    for b in blocks.values():
        end = b["exit"]
        if end["kind"] == "outcome_dispatch" and b["operations"]:
            op = b["operations"][-1]
            if op["ref"] != end["producer"]:
                continue
            used = _exception_uses(blocks, b)
            # A separate named error result belongs to this producer only on its exceptional route.
            meta = op["metadata"]
            port = meta.get("throw_output", meta.get("throw_value"))
            if isinstance(port, str) and port in used and port not in outputs:
                op["outputs"].append(port)
                meta["throw_output"] = port
                outputs.add(port)
            if op.get("local_entry") and used.intersection(op["outputs"]):
                pending.append(op["local_entry"])

    visited = set()
    while pending:
        root = pending.pop()
        if root in visited:
            continue
        visited.add(root)
        for b in _reachable(root, blocks):
            end = b["exit"]
            for op in b["operations"]:
                if end["kind"] == "outcome_dispatch" and end["producer"] == op["ref"]:
                    if not _propagate(blocks, b, op, outputs):
                        continue
                if op.get("local_entry"):
                    pending.append(op["local_entry"])

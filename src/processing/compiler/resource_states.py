"""Bind a known resource property at its address, independently of content."""

from skillflow.processing.compiler.outcomes import _error_port, complete_outcomes
from skillflow.processing.compiler.records import _input, _row
from skillflow.cfg.construction.calls import source_span
from skillflow.processing.compiler.state_addresses import address_keys
from skillflow.common.source.typescript import calls_at


# Normal completion guarantees the indicated state. Only a read returns
# that state as a result. A used API return is a separate source fact.
_EXISTENCE = {"existsSync": None, "mkdirSync": True, "unlinkSync": False,
              "rmdirSync": False, "rmSync": False}
_ASYNC = {"mkdir": True, "unlink": False, "rmdir": False, "rm": False}


def _contract(ir, files):
    calls = calls_at(source_span(ir), files)
    index = ir["metadata"].get("call_index")
    if index is not None:
        calls = calls[index:index + 1]
    if len(calls) != 1:
        return
    call, = calls
    module = (call.get("module") or "").removeprefix("node:")
    if module not in {"fs", "fs/promises"}:
        return
    method = call["callee"] if call.get("receiver") else call.get("imported_name")
    if module == "fs/promises" and not call["awaited"]:
        return
    contract = _ASYNC if module == "fs/promises" else _EXISTENCE
    if method not in contract:
        return
    after = contract[method]
    reading = after is None
    if ir["opcode"] != ("read" if reading else "write"):
        return
    if len(ir["outputs"]) - int(_error_port(ir) is not None) != int(reading):
        return
    offset = len(ir["inputs"]) - len(call["args"])
    if not call["args"] or offset not in (0, 1):
        return
    return offset, after


def resource_transfers(cfg, files):
    """Generate a single property slot for each proved address in this CFG."""
    sites = {}
    for block in cfg["blocks"].values():
        for ir in block["instructions"]:
            if ir["opcode"] in {"read", "write"} and ir["metadata"].get("origin_ref"):
                match = _contract(ir, files)
                if match:
                    sites[ir["id"]] = ir, *match
    if not sites:
        return {}, {}
    keys = address_keys(cfg, {k: i for k, (_, i, _) in sites.items()}, files)
    names, locations, rules = {}, {}, {}
    for key, (ir, address, after) in sites.items():
        target = names.setdefault(keys[key], "exists_" + key)
        span = source_span(ir)
        slot = locations.setdefault(target, dict(kind="storage", name="Path existence " + target,
            access_scope="task", retention="persistent", state_only=True, operand_refs=[], evidences=[]))
        slot["operand_refs"].append(dict(instruction_id=key, side="input", index=address))
        if span not in slot["evidences"]:
            slot["evidences"].append(span)
        if after is None:
            op = dict(op="read", location=target, output="exists")
            outputs = [dict(kind="local", name="exists")]
        else:
            op = dict(op="write", target=target, mode="replace", input=dict(kind="literal", value=after))
            controls = [_input(i) for i in range(address + 1, len(ir["inputs"]))]
            if controls:
                op["controls"] = controls
            outputs = []
        row = _row(ir, [op], outputs)
        complete_outcomes(ir, row, locations)
        rules[key] = row
    return rules, locations

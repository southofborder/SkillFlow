"""Bind private local names and identify control records in a sequence."""
from __future__ import annotations

from skillflow.processing.compiler.choices import _port
from skillflow.processing.compiler.conditions import conditional_cases


_UNIT_KEYS = {"inputs", "outputs", "relations", "effects"}


def _is_unit(record):
    return isinstance(record, dict) and bool(_UNIT_KEYS.intersection(record))


def _local_control(record):
    ops = record.get("ops")
    return (record.get("mode") == "local" and "returns" not in record
            and isinstance(ops, list) and bool(ops)
            and all(isinstance(op, dict) and op.get("op") in {"branch", "merge", "member", "append"}
                    for op in ops))


def _unbound_raises(group):
    """A throw still stops normal execution when no port receives its implicit value."""
    if group.get("kind") != "cases" or not isinstance(group.get("cases"), list):
        return ()
    outcome = group.get("outcome")
    if isinstance(outcome, dict) and outcome.get("exception_index") is not None:
        return ()
    return [case for case in group["cases"] if isinstance(case, dict) and case.get("disposition") == "throw"
            and case.get("raise") == {"kind": "local", "name": "__raised__"}]


def _source(ir):
    meta = ir.get("metadata", {})
    rows = [r["source"] for r in meta.get("source_actions", []) if r.get("source")]
    if not rows and meta.get("source_span"):
        rows.append(meta["source_span"])
    return [{k: row[k] for k in ("file", "start_line", "end_line")} for row in rows
            if all(k in row for k in ("file", "start_line", "end_line"))]


def _rename_refs(value, names):
    if not names:
        return
    if isinstance(value, list):
        for child in value:
            _rename_refs(child, names)
    elif isinstance(value, dict):
        if value.get("kind") == "local" and value.get("name") in names:
            value["name"] = names[value["name"]]
        elif value.get("kind") != "literal":
            for child in value.values():
                _rename_refs(child, names)


def _scope_unit(segment, ports, names, unique):
    """Resolve earlier inputs before assigning a private name to this unit's result."""
    declared = set()
    _rename_refs(segment.get("model_inputs"), names)
    for op in segment["ops"]:
        _rename_refs(op, names)
        name = op.get("output")
        if name is not None:
            if name in declared:
                raise ValueError(f"Duplicate local {name} in the same unit")
            declared.add(name)
            names[name] = op["output"] = unique() if name in names else name
    _rename_refs(segment.get("returns"), names)
    _rename_refs(ports, names)


def _value_choice(choice, evidence):
    """Select already available values in place, without a second observation."""
    items = [{"kind": "alternatives", "guard": c["guard"], "items": [c["yield"]]}
             for c in choice["cases"]]
    ref = {"kind": "alternatives", "items": items}
    sources = [{"reason": "Select a value in the current outcome.", **e} for e in evidence if "file" in e]
    copy = {"op": "compute", "output": choice["output"], "inputs": [ref], "dependencies": ["derived"],
            "expression": {"expression": {"op": "ref", "value": ref}, "evidences": sources}}
    return {"mode": "local", "returns": [], "ops": [copy], "evidences": evidence}


def _nested_choices(group, unique):
    """Keep pure choices in their arm. Gate extra operations by the outer test."""
    from skillflow.processing.units.selectors import guard_operand
    from skillflow.processing.units.literals import literal_choice
    from skillflow.processing.compiler.conditions import conditional_cases

    for arm in group.get("cases", ()):
        steps = arm.get("segments", [])
        choices = [op for s in steps for op in s.get("ops", ()) if op.get("kind") == "cases"]
        if not choices:
            continue
        if not any(c.get("segments") for choice in choices for c in choice["cases"]):
            # Keep the selection next to its producers. Pulling a read out
            # of this outcome would also run it on paths that never use it.
            arm["segments"] = [
                _value_choice(part, step["evidences"]) if part.get("kind") == "cases" else part
                for step in steps for part in _split_choices(step)]
            continue
        guard = arm.get("guard")
        if not guard:
            raise ValueError("Keep conditional operations in their CFG arms. Select only available values here.")

        def gated(value, body=()):
            empty = {"kind": "literal", "value": None}
            values = [empty] * (len(guard["tests"]) + 1)
            values[guard["outcome"]] = value
            result = conditional_cases(unique(), guard, *values)
            if body:
                result["cases"][guard["outcome"]]["segments"] = list(body)
            return result

        parts = [part for step in steps for part in _split_choices(step)]
        last = max(i for i, part in enumerate(parts) if part.get("kind") == "cases")
        names = {}
        for step in parts[:last+1]:
            _rename_refs(step, names)
            if step.get("kind") != "cases":
                # Earlier computations stay in the same arm, including their original scope.
                if (step.get("mode") != "local" or step.get("returns")
                        or any(op.get("op") not in {"relate", "build", "compute", "select_part"}
                               for op in step["ops"])):
                    raise ValueError("Keep conditional effects and short-circuit work in CFG branches")
                for op in step["ops"]:
                    _rename_refs(op, names)
                    result = gated(_port(op["output"]), [{**step, "ops": [op]}])
                    names[op["output"]] = result["output"]
                    yield result
                continue
            test = step["cases"][0]["guard"]
            inactive = step["cases"][literal_choice(None, test)]
            if any(not (op.get("op") == "select_part" and op.get("on_missing") == "absent")
                   for s in inactive.get("segments", []) for op in s["ops"]):
                raise ValueError("Keep a potentially failing conditional field access in its CFG arm")
            subject = gated(guard_operand(test))
            yield subject
            for branch in step["cases"]:
                branch["guard"].pop("input_index", None)
                branch["guard"]["operand"] = _port(subject["output"])
            names[step["output"]] = step["output"] = unique()
            yield step
        tail = parts[last+1:]
        _rename_refs(tail, names)
        _rename_refs(arm.get("yield"), names)
        arm["segments"] = tail


def _split_choices(segment):
    """Place generated selectors between the preceding and following operations."""
    if not any(op.get("kind") == "cases" for op in segment.get("ops", ())):
        yield segment
        return
    step = {**segment, "ops": [], "returns": []}
    for op in segment["ops"]:
        if op.get("kind") != "cases":
            step["ops"].append(op)
            continue
        if step["ops"] or step.get("model_inputs"):
            yield step
            step = {**step, "ops": [], "model_inputs": []}
        yield op
    step["returns"] = segment.get("returns", [])
    if step["ops"] or step["returns"]:
        yield step


def _invocation_phases(groups):
    """A thrown invocation may have sent the same request without getting a reply."""
    def requests(case, kind):
        return [(op.get("location", op.get("target")), op.get("receiver"), op.get("inputs", []))
                for step in case.get("segments", ()) for op in step.get("ops", ()) if op.get("op") == kind]

    for group in groups:
        if "body" in group:
            _invocation_phases(group["body"])
        if not group.get("outcome"):
            continue
        cases = group["cases"]
        normal = [requests(case, "call") for case in cases if case.get("disposition") == "return"]
        for case in cases:
            if case.get("disposition") == "throw" and case.get("phase") == "local_error":
                sent = requests(case, "deliver")
                if len(sent) == 1 and sent in normal and not requests(case, "call"):
                    case["phase"] = "post_request_error"

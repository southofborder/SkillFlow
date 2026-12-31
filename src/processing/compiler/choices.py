"""Lower field maps and ordered choices using the actual input ports."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy

from skillflow.cfg.ir.conditions import selector
from skillflow.processing.compiler.conditions import conditional_cases
from skillflow.processing.compiler.relations import FieldRule


def _port(value, inputs=None):
    if type(value) is int:
        if inputs is None:
            return {"kind": "input", "index": value}
        if value >= len(inputs):
            raise ValueError(f"Reference {value} is outside this unit's {len(inputs)} inputs")
        return deepcopy(inputs[value])
    if isinstance(value, str):
        return {"kind": "local", "name": value}
    return deepcopy(value)


def _field_references(field):
    if field.get("copy_from") is not None:
        yield field["copy_from"]
    yield from field.get("depends", [])
    yield from field.get("uncertain", [])
    for need in field.get("needs", []):
        yield from need["depends"]
        yield from need.get("uncertain", [])


def compact_relation_inputs(op: dict) -> dict:
    """Project a generated relate operation onto the inputs its fields use.

    Slot numbers are local to this operation. Preserve each ValueRef (and its
    CFG index), including repeated operands in their original relative order.
    Authored demands may target any original slot, so leave those intact.
    """
    if op["op"] != "relate":
        raise ValueError("Expected a field relation")
    projected = deepcopy(op)
    if op.get("demands"):
        return projected
    refs = [ref for field in projected["fields"] for ref in _field_references(field)]
    slots = [ref["input_index"] for ref in refs]
    if any(type(i) is not int or not 0 <= i < len(op["inputs"]) for i in slots):
        raise ValueError("Relation refers to an unavailable input")
    selected = sorted(set(slots))
    remap = {slot: i for i, slot in enumerate(selected)}
    projected["inputs"] = [projected["inputs"][i] for i in selected]
    for ref, slot in zip(refs, slots):
        ref["input_index"] = remap[slot]
    return projected


def _relation_ops(name, fields, inputs, reason, unique, *, split, shared=False):
    """Use exact projection/construction when paths name fixed leaves."""
    for field in fields:
        FieldRule.model_validate(field)
    if shared:
        # A single authored computation covering consecutive pure actions
        # must stay indivisible when assigning those actions to its result.
        yield {"op": "relate", "inputs": inputs, "output": name, "fields": fields, "reason": reason}
        return
    if len(fields) == 1:
        field = fields[0]
        source = field.get("copy_from")
        if not field["path"] and source and not field["depends"] and not field["uncertain"]:
            if not source["path"]:
                # Keep the local name and one traceable whole-copy contract.
                split = True
            elif all(type(k) in (str, int) for k in source["path"]):
                yield {"op": "select_part", "input": _port(source["input_index"], inputs),
                       "path": source["path"], "output": name}
                return
    fixed = all(f["property"] == "value" and f["path"] and
                all(type(key) in (str, int) for key in f["path"]) for f in fields)
    if not fixed:
        op = {"op": "relate", "inputs": inputs, "output": name, "fields": fields, "reason": reason}
        yield compact_relation_inputs(op) if split else op
        return
    parts = []
    for field in fields:
        source = field.get("copy_from")
        if (source and not field.get("depends") and not field.get("uncertain")
                and all(type(key) in (str, int) for key in source["path"])):
            value = _port(source["input_index"], inputs)
            if source["path"]:
                tmp = unique()
                yield {"op": "select_part", "input": value, "path": source["path"], "output": tmp}
                value = _port(tmp)
        else:
            tmp = unique()
            yield compact_relation_inputs({"op": "relate", "inputs": inputs, "output": tmp,
                                           "fields": [{**field, "path": []}], "reason": reason})
            value = _port(tmp)
        parts.append({"path": field["path"], "value": value})
    yield {"op": "build", "container": "object" if isinstance(parts[0]["path"][0], str) else "list",
           "parts": parts, "output": name}


def inherited_updates(base, fields):
    """A symbolic member has no fixed offset. Preserve the old collection
    and the new values as a joint dependency of just that collection.
    A separately returned selected member can still have an exact update.
    """
    from skillflow.processing.contracts.inputs import _selector_prefix
    fixed, groups = [], defaultdict(list)
    assigned = []
    for field in fields:
        path = field["path"]
        if any(_selector_prefix(path, old) or _selector_prefix(old, path) for old in assigned):
            raise ValueError("Inherited member updates must not overlap")
        assigned.append(path)
        if {"kind": "each"} not in path or "if" in field or field["property"] != "value":
            fixed.append(field)
        else:
            groups[tuple(path[:path.index({"kind": "each"})])].append(field)
    for prefix, rows in groups.items():
        old = {**base, "path": base["path"] + list(prefix)}
        required = [{**old, "property": "value"}]
        uncertain = []
        for row in rows:
            if source := row.get("copy_from"):
                required.append({**source, "property": "value"})
            required.extend(row["depends"])
            uncertain.extend(row["uncertain"])
        # A member replacement changes neither cardinality nor the rest of
        # the container. Keep any supplied inverse on its original subpath.
        needs = [{"property": "cardinality", "depends": [{**old, "property": "cardinality"}]}]
        for row in rows:
            needs.extend({**need, "path": row["path"][len(prefix):] + need.get("path", [])}
                         for need in row.get("needs", ()))
        fixed.append(dict(path=list(prefix), property="value", depends=required, uncertain=uncertain, needs=needs))
    return fixed


def _choice_ops(name, fields, ir, unique, resolve, ordinary, ops, *, base=None):
    """Compile choices and object members, inheriting untouched paths from an optional base."""
    from skillflow.processing.compiler.records import _absent

    optional = []

    def arm(ref):
        # A projection belongs to the selected arm. Never eagerly access the
        # missing field of an unselected alternative.
        if ref == {"kind": "undefined"}:
            local = unique()
            return _port(local), [_absent(local)]
        if isinstance(ref, dict) and "input_index" in ref:
            source = resolve(ref["input_index"])
            if ref["path"]:
                local = unique()
                return _port(local), [{"op": "select_part", "input": source,
                                      "path": ref["path"], "output": local}]
            return source, []
        return resolve(ref), []

    def choose(output, row):
        condition = row["if"]
        tested = resolve(condition["input_index"])
        if tested["kind"] == "input":
            if ir["inputs"][tested["index"]]["type"] == "external_resource":
                raise ValueError("Test the value read from the resource, not its address")
            subject = {"input_index": tested["index"]}
        else:
            subject = {"operand": tested}
        guard = {**subject, **selector(condition, ir)}
        values = [row["then"]]
        fallback = row["else"]
        while isinstance(fallback, dict) and "if" in fallback:
            test = fallback["if"]
            if (test["input_index"], test["path"]) != (condition["input_index"], condition["path"]):
                # A fallback can select among values already present. Never
                # pull a field access or an effect out of a short-circuit arm.
                start = len(ops)
                nested = choose(unique(), {**fallback, "path": []})
                if any(c.get("segments") for op in ops[start:] for c in op.get("cases", ())):
                    raise ValueError("Use successive CFG tests for short-circuit operations")
                fallback = nested["value"]
                break
            guard["tests"].extend(selector(test, ir)["tests"])
            values.append(fallback["then"])
            fallback = fallback["else"]
        values.append(fallback)
        present = [v != {"kind": "omit"} for v in values]
        when = None
        if not all(present):
            if not row["path"] or type(row["path"][0]) is not str or not any(present):
                raise ValueError("omit selects absence of an object member only")
            if base is not None:
                # Omission removes even a previously present field of the inherited object.
                optional.append((row["path"], guard, values))
                return None
            flag = unique()
            ops.append(conditional_cases(flag, guard, *[{"kind": "literal", "value": v} for v in present]))
            when = _port(flag)
            if sum(present) == 1:
                selected = values[present.index(True)]
                if isinstance(selected, (int, str)) or selected.get("kind") in {"literal", "local", "input"}:
                    return {"value": resolve(selected), "when": when}
            values = [v if keep else {"kind": "undefined"} for v, keep in zip(values, present)]
        emit_cases(output, guard, [arm(v) for v in values])
        return {"value": _port(output), **({"when": when} if when else {})}

    def emit_cases(output, guard, arms):
        refs, operations = zip(*arms)
        group = conditional_cases(output, guard, *refs)
        for case, steps in zip(group["cases"], operations):
            if steps:
                case["segments"] = [{"mode": "local", "ops": steps, "returns": []}]
        ops.append(group)

    if len(fields) == 1 and not fields[0]["path"]:
        choose(name, fields[0])
        return
    parts, children = [], defaultdict(list)
    for field in fields:
        path = field["path"]
        if not path or type(path[0]) is not str:
            raise ValueError("Use a whole-value choice or distinct object members")
        if base is not None:
            if field.get("property", "value") != "value" or any(type(k) not in (str, int) for k in path):
                raise ValueError("Replace an inherited member with a value at a fixed field path")
        if "if" in field:
            if selected := choose(unique(), field):
                parts.append({"path": path, **selected})
        else:
            # Keep fixed siblings distinct. Only the mapped part of e.g.
            # payload.rows[*].name needs an intermediate field relation.
            stop = next((i for i, k in enumerate(path) if type(k) not in (int, str)), len(path))
            children[tuple(path[:stop])].append({**field, "path": path[stop:]})
    for key, rows in children.items():
        source = rows[0].get("copy_from")
        if (len(rows) == 1 and not rows[0]["path"] and source and
                not rows[0]["depends"] and not rows[0]["uncertain"] and
                all(type(k) in (str, int) for k in source["path"])):
            value = resolve(source)
        else:
            child = unique()
            ordinary(child, rows)
            value = _port(child)
        parts.append({"path": list(key), "value": value})
    if base is None:
        ops.append({"op": "build", "container": "object", "parts": parts, "output": name})
        return
    for i, (path, guard, values) in enumerate(optional):
        output = name if not parts and i == len(optional) - 1 else unique()
        arms = []
        for v in values:
            local = unique()
            if v == {"kind": "omit"}:
                steps = [{"op": "exclude_parts", "input": base, "paths": [path], "output": local}]
            else:
                value, steps = arm(v)
                steps.append({"op": "update_fields", "input": base, "output": local,
                              "updates": [{"path": path, "value": value}]})
            arms.append((_port(local), steps))
        emit_cases(output, guard, arms)
        base = _port(output)
    if parts:
        ops.append({"op": "update_fields", "input": base, "updates": parts, "output": name})

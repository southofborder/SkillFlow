"""Match response fields, receiver references and uses to real calls."""
import re

from skillflow.cfg.construction.calls import (
    ARGUMENTS, PROJECTION, RAW_RESPONSE, _actions, _arguments, _parse_call, _role, source_call,
    source_span,
)
from skillflow.common.source.javascript import _ID


def _name_indices(ir, name):
    if not name or not re.fullmatch(_ID, name):
        return []
    return [
        i
        for i, row in enumerate(ir.get("inputs", []))
        if row.get("type") != "literal"
        and re.split(r"[.:/]", row.get("semantic_name") or row.get("identifier", ""))[-1] == name
    ]


def _statement(ir):
    span = source_span(ir)
    text = ir.get("metadata", {}).get("script_content")
    if span and isinstance(text, str):
        return _parse_call(span, text.strip())


def _receiver_indices(ir, name, definitions):
    """A data-flow definition can identify a receiver even with a qualified CFG label."""
    indices = _name_indices(ir, name)
    if not name or not definitions:
        return indices
    span = source_span(ir)
    for i, port in enumerate(ir["inputs"]):
        producer = definitions.get(port.get("identifier")) if port["type"] == "result" else None
        at = source_span(producer) if producer else None
        if (at and span and at["file"] == span["file"] and at["end_line"] < span["start_line"]
                and (assignment := _statement(producer)) and assignment.assigned == name and i not in indices):
            indices.append(i)
    return indices


def bind_unit_receiver(ir, row, locations, definitions, files=None):
    """Bind a proven object on the invocation itself, or on a legacy location."""
    if ir.get("metadata", {}).get("origin_ref") and files:
        from skillflow.common.source.typescript import calls_at
        sites = calls_at(source_span(ir), files)
        selected = ir["metadata"].get("call_index")
        if selected is not None:
            sites = sites[selected:selected+1]
        if len(sites) != 1 or not sites[0].get("receiver") or sites[0].get("module"):
            return
        indices = _receiver_indices(ir, sites[0]["receiver"], definitions)
        calls = [op for s in row.get("segments", ()) for op in s.get("ops", ())
                 if op.get("op") in ("call", "deliver")]
        if len(indices) == len(calls) == 1 and len(sites[0]["args"]) == len(calls[0]["inputs"]):
            i = indices[0]
            if ir["inputs"][i]["type"] == "result":
                calls[0].setdefault("receiver", {"kind": "input", "index": i})
        return
    if not any(a["kind"] in (RAW_RESPONSE, PROJECTION) for a in _actions(ir)):
        return
    invocation = _statement(ir)
    if not invocation or not invocation.receiver:
        return
    indices = _receiver_indices(ir, invocation.receiver, definitions)
    targets = {op["location"] for segment in row.get("segments", []) for op in segment.get("ops", [])
               if op.get("op") == "call" and op.get("receiver") is None}
    if len(indices) != 1 or len(targets) != 1:
        return
    location = locations.get(next(iter(targets)))
    if not location or location.get("kind") not in {"remote", "tool"}:
        return
    refs = location.setdefault("operand_refs", [])
    if not any(ref["instruction_id"] == ir["id"] for ref in refs):
        refs.append({"instruction_id": ir["id"], "side": "input", "index": indices[0]})


def _same_or_outer(owner, anchor):
    return all(anchor.get(path) == choice for path, choice in owner.items())


def _check_object_arguments(ir, record, call, ops, parameters):
    """Check explicit shorthand and renamed properties against their proved caller versions."""
    if len(call.args) != 1 or not call.args[0].startswith("{") or not call.args[0].endswith("}"):
        return
    fields = _arguments(call.args[0][1:-1]) or ()
    actual = {}
    for field in fields:
        key = re.match(rf"({_ID})(?:\s*:|$)", field)
        if not key:
            actual.clear()  # A subsequent spread or computed key can replace earlier fields.
            continue
        actual.pop(key[1], None)
        part = re.fullmatch(rf"({_ID})(?:\s*:\s*({_ID}))?", field)
        if not part:
            continue
        arg = part[2] or part[1]
        indices = [
            i for i, operand in enumerate(ir["inputs"]) if parameters.get(operand.get("identifier")) == arg
        ]
        if len(indices) == 1:
            actual[part[1]] = {"kind": "input", "index": indices[0]}
    if not actual:
        return
    # A direct formal or literal cannot acquire the field of a newly
    # constructed object by being forwarded as its entire value. Recurse
    # through the local structural operations only; opaque values and shared
    # names from different cases do not establish a contradiction.
    producers = {}
    for _, op in ops:
        name = op.get("output")
        if name:
            producers[name] = None if name in producers else op

    def disproves(ref, path, index, seen):
        kind = ref["kind"]
        if kind == "literal":
            return True  # A constant has no version of the caller's variable.
        if kind == "input":
            i = ref["index"]
            if not 0 <= i < len(ir["inputs"]):
                return False
            if not path:
                operand = ir["inputs"][i]
                return (
                    operand["type"] == "literal"
                    or i != index
                    and operand.get("identifier") in parameters
                    and operand.get("identifier") != ir["inputs"][index].get("identifier")
                )
            if i == index or ir["inputs"][i]["type"] == "literal":
                return True
            # A previously constructed options object might already carry the
            # exact field from the expected parameter.
            return False
        if kind != "local" or ref["name"] in seen:
            return False
        op = producers.get(ref["name"])
        if not op:
            return False
        seen = seen | {ref["name"]}
        if op["op"] == "select_part":
            return disproves(op["input"], (*op["path"], *path), index, seen)
        if op["op"] == "exclude_parts":
            if any(tuple(k) == path[: len(k)] for k in op["paths"]):
                return True
            return disproves(op["input"], path, index, seen)
        if op["op"] not in {"build", "update_fields"}:
            return False
        if not path:
            return op["op"] == "build"  # A new container is not a forwarded formal.
        parts = op.get("parts", op.get("updates", []))
        for field in reversed(parts):
            key = tuple(field["path"])
            if key == path[: len(key)]:
                return disproves(field["value"], path[len(key) :], index, seen)
            if path == key[: len(path)]:
                return False  # Deeper overlapping edits need a finer value proof.
        return op["op"] == "build" or disproves(op["input"], path, index, seen)

    if len(ir["outputs"]) == 1:
        for row in record.get("output_bindings", []):
            for field, expected in actual.items():
                if disproves(row["value"], (field,), expected["index"], frozenset()):
                    yield f"The returned object argument's {field!r} field must use its source parameter at input[{expected['index']}]."


def extended_projection(ir, action):
    span = source_span(ir)
    return bool(span and span["file"] == action["source"]["file"]
                and span["end_line"] > action["source"]["end_line"])


def _uses_selected_value(record, path):
    """Follow a destructured response through projections, choices and returned members."""
    from skillflow.processing.units.selectors import guard_operand
    from skillflow.processing.compiler.conditions import copied_source

    def raw(ref, names):
        return (ref.get("kind") == "input" and ref["index"] == 0
                or ref.get("kind") == "local" and names.get(ref["name"]) == "raw")

    def uses(ref, names, keys=()):
        if raw(ref, names):
            if tuple(keys[:len(path)]) != path:
                raise ValueError("Wrong response path")
            return True
        return ref.get("kind") == "local" and names.get(ref["name"]) == "selected"

    def visit(segments, names):
        for step in segments:
            if step.get("kind") == "cases":
                depends = False
                for case in step["cases"]:
                    inner = names.copy()
                    guard = case.get("guard")
                    if guard:
                        depends |= uses(guard_operand(guard), names, guard["path"])
                    visit(case.get("segments", []), inner)
                    depends |= uses(case.get("yield", {}), inner)
                if depends and step.get("output"):
                    names[step["output"]] = "selected"
            for op in step.get("ops", []):
                kind = op["op"]
                if kind == "select_part":
                    if op["input"]["kind"] == "input" and op["input"]["index"] != 0:
                        raise ValueError("Wrong response source")
                    depends = uses(op["input"], names, op["path"])
                elif kind == "relate":
                    copy = copied_source(op)
                    if copy and not copy[1] and raw(copy[0], names):
                        names[op["output"]] = "raw"
                        continue
                    depends = False
                    for field in op["fields"]:
                        for dep in (field.get("copy_from"), *field.get("depends", []), *field.get("uncertain", [])):
                            if dep is not None:
                                depends |= uses(op["inputs"][dep["input_index"]], names, dep.get("path", []))
                elif kind == "build":
                    depends = False
                    for part in op["parts"]:
                        depends |= uses(part["value"], names)
                        if part.get("when"):
                            depends |= uses(part["when"], names)
                else:
                    raise ValueError("Expected a local projection")
                if depends:
                    names[op["output"]] = "selected"

    selected = {}
    try:
        visit(record["segments"], selected)
    except (ValueError, IndexError):
        return False
    outputs = record.get("output_bindings", [])
    return len(outputs) == 1 and selected.get(outputs[0]["value"].get("name")) == "selected"


def _raw_case_result(case):
    """A pure whole-value alias still carries this case's raw response."""
    raw = set()
    for segment in case.get("segments", []):
        for op in segment.get("ops", []):
            if op["op"] == "call":
                raw.add(op["output"])
            elif op["op"] == "relate" and len(op["fields"]) == 1:
                field = op["fields"][0]
                copy = field.get("copy_from")
                if (copy and not field.get("path") and not copy.get("path")
                        and not field.get("depends") and not field.get("uncertain")
                        and copy["input_index"] < len(op["inputs"])
                        and op["inputs"][copy["input_index"]].get("name") in raw):
                    raw.add(op["output"])
    return (case.get("yield") or {}).get("name") in raw


def binding_issues(ir, record, actions, bindings, processing, files, coordinates, at, pairs, parameters,
                   definitions=None):
    """Bind a projected result to the same compatible invocation, arguments and receiver."""
    for action in actions:
        kind, ref = action["kind"], action["ref"]
        if kind not in {ARGUMENTS, PROJECTION, RAW_RESPONSE}:
            continue
        call = source_call(action["source"], files)
        if not call:
            continue
        path_map = {tuple(p): c for p, c in coordinates}
        owned = [tuple(p) for p in bindings[ref]]
        ops = [(p, at(record, p)) for p in owned if len(p) >= 2 and p[-2] == "ops"]
        if kind == ARGUMENTS:
            yield from _check_object_arguments(ir, record, call, ops, parameters)
            if not call.path and any(op["op"] in {"call", "receive", "deliver"} for _, op in ops):
                yield (
                    "A caller already entering the source-matched callee body must bind its actual "
                    "arguments here. Repeating that invocation also executes it in the shared body."
                )
            continue
        if not call.path:
            continue
        if kind == PROJECTION and len(actions) == 1:
            if extended_projection(ir, action):
                if not _uses_selected_value(record, call.path):
                    yield f"Compute the result from the destructured member {list(call.path)} of input[0]."
                continue
            selects = [op for _, op in ops if op["op"] == "select_part"]
            if (len(selects) != 1 or len(ops) != 1 or selects[0]["path"] != list(call.path)
                    or selects[0]["input"] != {"kind": "input", "index": 0}
                    or any(row["value"] != {"kind": "local", "name": selects[0]["output"]}
                           for row in record.get("output_bindings", []))):
                yield "Select the destructured member once from the previously acquired raw response."
            continue
        call_actions = [a for a in actions if _role(a) == "call" and a["source"] == action["source"]]
        if len(call_actions) != 1:
            continue
        anchors = {tuple(p) for p in bindings[call_actions[0]["ref"]]}
        acquisitions = []
        for pos in anchors:
            if len(pos) < 2 or pos[-2] != "ops":
                continue
            op = at(record, pos)
            if op["op"] == "call" or (op["op"] == "receive" and pairs and pairs.get(pos) in anchors):
                acquisitions.append((pos, op))
        for i, (left, _) in enumerate(acquisitions):
            for right, _ in acquisitions[i + 1 :]:
                if all(
                    k not in path_map[right] or path_map[right][k] == v for k, v in path_map[left].items()
                ):
                    yield "The same physical invocation executes twice on a compatible processing path."
                    break
        selects = [(p, op) for p, op in ops if op["op"] == "select_part"]
        if kind == RAW_RESPONSE:
            if (any(op["input"] == {"kind": "local", "name": returned["output"]}
                    for _, op in selects for _, returned in acquisitions)
                    or any(not _raw_case_result(case) for segment in record.get("segments", [])
                           if (segment.get("outcome") or {}).get("return_index") is not None
                           for case in segment["cases"] if case["disposition"] == "return")
                    or any(row["value"] not in [{"kind": "local", "name": op["output"]} for _, op in acquisitions]
                           for row in record.get("output_bindings", []))):
                yield "Forward the raw response here. The next source-matched instruction destructures it."
        elif not selects or any(
            op["path"] != list(call.path)
            or not any(
                _same_or_outer(path_map[c], path_map[p])
                and c < p
                and op["input"] == {"kind": "local", "name": returned["output"]}
                for c, returned in acquisitions
            )
            for p, op in selects
        ):
            yield f"The local projection must select {list(call.path)} from the paired result of this source call."
        for pos, op in acquisitions:
            refs = processing.get("locations", {}).get(op["location"], {}).get("operand_refs", [])
            request = op if op["op"] == "call" else at(record, pairs[pos])
            receiver = request.get("receiver")
            # A direct port can be compared with the source. Local handles
            # follow their own producers. Old unanchored calls keep the name check.
            anchored = receiver is not None or any(ref["instruction_id"] == ir["id"] for ref in refs)
            indices = _receiver_indices(ir, call.receiver, definitions if anchored else None)
            if len(indices) == 1:
                index = indices[0]
                if receiver is None:
                    bound = {"instruction_id": ir["id"], "side": "input", "index": index} in refs
                else:
                    bound = receiver["kind"] != "input" or receiver["index"] == index
                if not bound:
                    yield f"Bind the source receiver {call.receiver!r} at input[{index}] to the actual call."
            if len(call.args) != len(op.get("inputs", [])):
                yield "Use the arguments supplied at the identified invocation, in source order."
            else:
                for arg, val in zip(call.args, op["inputs"]):
                    indices = _name_indices(ir, arg)
                    if len(indices) == 1 and val != {"kind": "input", "index": indices[0]}:
                        yield f"Bind argument {arg!r} to its own input[{indices[0]}]."
        if kind == PROJECTION and len(ir["outputs"]) == 1:
            for row in record.get("output_bindings", []):
                if row["value"] not in [{"kind": "local", "name": op["output"]} for _, op in selects]:
                    yield "Bind the destructured CFG output to this projection's selected value."


def projection_bindings(record, actions, coordinates, at):
    owners = {a["ref"]: [] for a in actions}
    invoke, select = [a["ref"] for a in actions]
    acquired = False
    for path, _ in coordinates:
        if path[0] == "output_bindings":
            owners[select].append(list(path))
        elif len(path) >= 2 and path[-2] == "ops":
            kind = at(record, path)["op"]
            if kind in {"call", "deliver", "receive"}:
                owners[invoke].append(list(path))
                acquired |= kind in {"call", "receive"}
            elif not acquired and kind in {"build", "relate", "select_part"}:
                # Local packet preparation belongs to the same invocation.
                # Only a selection on the acquired result can own the output.
                owners[invoke].append(list(path))
            elif kind == "select_part":
                owners[select].append(list(path))
            else:
                return None
        else:
            return None
    return owners if all(owners.values()) else None

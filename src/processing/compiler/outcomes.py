"""Complete the possible effects and results for a protected action."""
from __future__ import annotations

from copy import deepcopy


def _error_port(ir):
    name = ir["metadata"].get("throw_output")
    if name:
        return next((i for i, out in enumerate(ir["outputs"])
                     if name in (out.get("semantic_name"), out.get("identifier"))), None)


def _explicit_cases(group, error_index, locations):
    # A caller may start reading an exception after the definition was authored.
    # Bind only the newly exposed actual exception, not a duplicate result port.
    if error_index is not None and "exception_index" not in group["outcome"]:
        group["outcome"]["exception_index"] = error_index
        for case in group["cases"]:
            if case["disposition"] == "throw":
                case.setdefault("raise", {"kind": "local", "name": "__raised__"})
    for case in group["cases"]:
        if case["phase"] == "post_request_error":
            targets = [op["target"] for s in case.get("segments", ()) for op in s.get("ops", ())
                       if op["op"] == "deliver"]
            if targets and all(locations.get(t, {}).get("kind") == "tool" for t in targets):
                case["phase"] = "local_error"


def _member_failures(segments):
    """Pure preparation runs once. Only completion leaves the member scope."""
    if not segments or segments[-1].get("kind") != "for_each" or not _pure_values(segments[:-1]):
        return None
    loop = segments[-1]
    if _pure_values(loop["body"]):
        return loop["collection"]
    if len(loop["body"]) != 1 or loop["body"][0].get("kind") != "cases":
        return None
    cases = loop["body"][0]["cases"]
    if not any(c["disposition"] == "throw" for c in cases) or any(c.get("guard") for c in cases):
        return None
    # An explicit call and its failure cases stay at the member occurrence.
    # A changing shared state would also need the order of completed members.
    phases = {case["phase"] for case in cases}
    for case in cases:
        for step in case.get("segments", []):
            if step["mode"] == "model" or step.get("returns"):
                return None
            for op in step["ops"]:
                if op["op"] in {"write", "receive"}:
                    return None
                if op["op"] in {"call", "deliver"} and not phases & {"pre_request_error", "post_request_error"}:
                    return None
    return loop["collection"]


def _pure_values(segments):
    for step in segments:
        if "cases" in step:
            if "outcome" in step or any(c["disposition"] == "throw"
                    or not _pure_values(c.get("segments", ())) for c in step["cases"]):
                return False
        elif (step.get("mode") == "model" or "ops" not in step
              or any(op["op"] in {"read", "receive", "write", "call", "deliver"} for op in step["ops"])):
            return False
    return True


def complete_outcomes(ir, record, locations):
    """Derive only the alternatives of one protected source action.

    Keep the prefix in the enclosing sequence. A failed invocation never
    executes its success-only projection, write, or response acquisition.
    """
    if not ir.get("metadata", {}).get("protected_action"):
        return
    segments = record.get("segments", [])
    error_index = _error_port(ir)
    if segments and segments[-1].get("outcome") is not None:
        _explicit_cases(segments[-1], error_index, locations)
        return
    if "action_bindings" in record:
        raise ValueError("Use explicit cases for a protected group of several source actions.")
    ops = [(i, j, op) for i, step in enumerate(segments) for j, op in enumerate(step.get("ops", []))]
    sends = [position for position in ops if position[2]["op"] in {"call", "deliver"}]
    if len(sends) > 1:
        raise ValueError("Specify the failure point of each invocation with explicit cases.")
    boundary = None
    collection = _member_failures(segments)
    pure = ir.get("opcode") == "value" and _pure_values(segments)
    compound = pure and (len(record.get("output_bindings", ())) > 1 or any("cases" in s for s in segments))
    if collection is not None or compound:
        # Local choices have private names. Keep those choices in sequence
        # and publish the computed ports only at the successful exit.
        i, j, op = len(segments), 0, None
    elif sends:
        i, j, op = sends[0]
        boundary = locations.get(op.get("location", op.get("target")), {}).get("kind")
    elif ir.get("opcode") in ("read", "write") and ops:
        i, j, op = next((p for p in ops if p[2]["op"] == ir["opcode"]), ops[-1])
    elif pure:
        # A compound pure value is published only on success.
        i, j, op = 0, 0, None
    elif ops:
        # For a single state change, argument evaluation precedes the commit.
        i, j, op = ops[-1]
    else:
        i, j, op = 0, 0, None
    prefix, body = segments[:i], segments[i:]
    if any("cases" in s or "body" in s for s in body):
        raise ValueError("A protected alternative needs its own explicit outcome cases.")
    if j:
        step = body[0]
        prefix.append({k: v for k, v in step.items() if k != "returns"})
        prefix[-1]["ops"] = step["ops"][:j]
        body[0] = {**step, "ops": step["ops"][j:]}
        if step.get("mode") == "local":
            prefix[-1]["returns"] = []
        else:
            body[0].pop("model_inputs", None)
    outcome = {}
    normal = {"name": "completed", "phase": "normal", "disposition": "return",
              "condition": "The source action completes normally.", "segments": body}
    bindings = [] if compound else record.pop("output_bindings", [])
    if bindings:
        if len(bindings) != 1:
            raise ValueError("Bind one ordinary result per protected action, omitting the error port.")
        binding, = bindings
        outcome["return_index"] = binding["output_index"]
        normal["yield"] = binding["value"]

    cases = [normal]
    def failed(phase, condition, delivery=False):
        row = {"name": phase, "phase": phase, "disposition": "throw", "condition": condition}
        if error_index is not None:
            outcome["exception_index"] = error_index
            row["raise"] = {"kind": "local", "name": "__raised__"}
        if delivery:
            sent = deepcopy(op)
            if sent["op"] == "call":
                del sent["output"]
                sent.update(op="deliver", target=sent.pop("location"))
            row["segments"] = [{**body[0], "ops": [sent]}]
            if body[0]["mode"] == "local":
                row["segments"][0]["returns"] = []
        cases.append(row)

    if collection is not None:
        normal["condition"] = "All members complete, including the empty collection."
        failed("local_error", "A member throws. Its position and the completed prefix are unknown.")
        cases[-1]["guard"] = {"operand": collection, "path": [], "property": "cardinality",
                              "tests": [{"kind": "equals", "value": 0}], "outcome": 1}
    elif boundary == "remote":
        failed("pre_request_error", "Failure before submission is possible. Transmission timing is unknown.")
        failed("post_request_error", "Failure after submission is possible. Transmission timing is unknown.", True)
    else:
        failed("local_error", "The protected action fails before normal completion.", boundary == "tool")
    record["segments"] = [*prefix, {"kind": "cases", "outcome": outcome, "cases": cases}]

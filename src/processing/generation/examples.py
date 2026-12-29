"""Small executable interface examples; never additional target material.

These are ordinary JSON records, validated by the same validators in tests.
They introduce neither a second validator nor a new instruction language.
"""
from copy import deepcopy

from skillflow.common.llm.prompt_format import compact_json


SOURCE = (
    "For each requested URL, use the supplied cached reply when available; otherwise call Service with that URL. "
    "Return the reply list preserving repeated URLs. Cached replies may contain credentials. "
    "Service requires the complete URL string as its sole argument."
)
EVIDENCE = {"file": "skill/SKILL.md", "start_line": 1, "end_line": 1}
CALL_PATH = ["segments", 0, "body", 0, "cases", 1, "segments", 0, "ops", 0]


def _single_argument_contract(reason):
    return {"inputs": [{"input_index": 0,
        "required": [{"property": "value", "path": []}], "remainder": "independent", "reason": reason}],
        "reason": reason, "evidences": [{**EVIDENCE, "reason": reason}]}


def example_fragments():
    processing = {
        "locations": {"service": {"kind": "tool", "name": "Service", "evidences": [deepcopy(EVIDENCE)]}},
        "ir_semantics": {
            "ir_call": {
                "evidences": [deepcopy(EVIDENCE)],
                "segments": [{"kind": "for_each", "collection": {"kind": "input", "index": 0}, "item": "url",
                    "body": [{"kind": "cases", "output": "chosen", "cases": [
                        {"name": "cached", "phase": "normal", "disposition": "return",
                         "condition": "The supplied cached reply is available.", "segments": [],
                         "yield": {"kind": "input", "index": 1}},
                        {"name": "requested", "phase": "normal", "disposition": "return",
                         "condition": "No cached reply is available; the call returns normally.",
                         "segments": [{"mode": "local", "returns": [], "ops": [
                             {"op": "call", "location": "service", "inputs": [{"kind": "local", "name": "url"}],
                              "output": "reply", "input_contract": _single_argument_contract(
                                  "The source interface requires the complete URL string.")}]}],
                         "yield": {"kind": "local", "name": "reply"}}]}],
                    "yield": {"kind": "local", "name": "chosen"}, "output": "replies"}],
                "output_bindings": [{"output_index": 0, "value": {"kind": "local", "name": "replies"}}]},
            "ir_return": {"evidences": [deepcopy(EVIDENCE)]}}}
    mapping = {"realizations": [{"requirement_id": "R1"}], "demands": [
        {"requirement_id": "R1", "target": {"instruction_id": "ir_return", "side": "input", "index": 0},
         "preserve": "value", "reason": "The source requires the full reply list, including cached candidates and repeats."}],
        "operation_demands": [
        {"instruction_id": "ir_call", "operation_path": list(CALL_PATH), "demands": [
            {"requirement_id": "R1", "target": {"kind": "self"}, "preserve": "action",
             "reason": "The source requires the fallback request when a cached reply is unavailable."},
            {"requirement_id": "R1", "target": {"kind": "input", "index": 0}, "preserve": "value",
             "reason": "That request must use this occurrence's original URL."}]}]}
    sensitivity = {"declarations": [{"instruction_id": "ir_call", "scope_path": ["segments", 0],
        "case_path": ["segments", 0, "body", 0, "cases", 0],
        "value": {"kind": "input", "index": 1}, "label": "Credential"}]}
    return {"processing": processing, "task-correspondence": mapping, "sensitivity": sensitivity}


def example_cfg():
    return {"entry_block_ref": "entry", "blocks": [{"block_ref": "entry", "instructions": [
        {"opcode": "get_replies", "inputs": [{"type": "literal", "literal_value": ["a", "a"]},
            {"type": "literal", "literal_value": "cached"}],
         "outputs": [{"type": "result", "identifier": "replies"}]},
        {"opcode": "return", "inputs": [{"type": "result", "identifier": "replies"}]}]}]}


def loop_operation_examples():
    """Existing op variants, with the CFG/operand context needed to interpret them."""
    return {
        "merge": {"context": "Header incoming blocks are entry/body; input 0 is the initial collection and input 1 its backedge update.",
            "operation": {"op": "merge", "incoming": [
                {"predecessor": "entry", "value": {"kind": "input", "index": 0}},
                {"predecessor": "body", "value": {"kind": "input", "index": 1}}], "output": "selected"}},
        "member": {"context": "Inside the loop body, input 0 is its source collection.",
            "operation": {"op": "member", "input": {"kind": "input", "index": 0}, "output": "row"}},
        "branch": {"context": "The header terminator receives the source collection; its actual successors are body/exit.",
            "operation": {"op": "branch", "input": {"kind": "input", "index": 0}, "predicate": "has_member",
                "true_target": "body", "false_target": "exit"}},
        "append": {"context": "Input 0 is the accumulated collection; input 1 is this member's response.",
            "operation": {"op": "append", "input": {"kind": "input", "index": 0},
                "value": {"kind": "input", "index": 1}, "mode": "item", "output": "collected"}},
    }


def phase_examples(kind):
    """Pure, bounded prompt text; ownership and context are explicit."""
    if kind == "cfg":
        response, context = example_cfg(), {"source": SOURCE}
    else:
        kind = "task-correspondence" if kind == "mapping" else kind
        response = example_fragments()[kind]
        context = {"source": SOURCE, "instructions": {
            "ir_call": {"inputs": [["a", "a"], "cached"], "outputs": ["replies"]},
            "ir_return": {"inputs": ["replies"], "outputs": []}}}
        if kind == "task-correspondence":
            context["source"] += " The caller explicitly requests each reply intact."
            context["task_requirement"] = {
                "id": "R1", "text": "Return the reply list preserving repeated URLs.",
                "recipient": "Caller", "condition": "A list of URLs is supplied.",
                "observation": "Return each complete reply, using the cache or calling the service on a miss.",
                "complete_basis": "The caller requested the replies themselves, in input order with repeats."}
            context["existing_call_path"] = list(CALL_PATH)
        elif kind == "sensitivity":
            context["existing_cases"] = {"scope": ["segments", 0], "cached": ["segments", 0, "body", 0, "cases", 0]}
    payload = {"context": context, "response": response}
    if kind == "task-correspondence":
        port = {"instruction_id": "ir_archive", "side": "input", "index": 0}
        returned = {"instruction_id": "ir_return", "side": "input", "index": 0}
        payload["same_result_example"] = {
            "context": "Return the count by shop (R5) and save the same report (R6). The printer address "
                       "is also copied into an optional envelope field. The reader needs only the report.",
            "output_sites": [{**returned, "same_value": [["ir_archive", 0]]},
                             {"instruction_id": "ir_write", "operation_path": ["segments", 0, "ops", 0],
                              "recipient": "archive", "slots": 1, "via": [["ir_archive", "ir_write"]]}],
            "response": {
                "realizations": [
                    {"requirement_id": "R5", "bindings": [{"target": returned, "reason": "The report."}],
                     "reviewed": [{"target": returned, "remainder": "independent",
                                   "reason": "These pairs identify every shop and its count."}]},
                    {"requirement_id": "R6", "reviewed": [
                        {"target": port, "content": "result", "remainder": "independent",
                         "reason": "The archive promises exactly the same report."},
                        {"target": {"instruction_id": "ir_encode", "side": "input", "index": 0},
                         "path": ["envelope", "printer"], "content": "none", "remainder": "independent",
                         "reason": "Routing only. The embedded copy serves no reading purpose."}]}],
                "demands": [{"requirement_id": "R5", "path": ["shops", {"kind": "each"}, field],
                             "preserve": "value", "reason": reason} for field, reason in (
                                 ("shop", "Identify the shop."), ("count", "Distinguish its count."))],
                "operation_demands": [{"instruction_id": "ir_write", "operation_path": ["segments", 0, "ops", 0],
                    "demands": [{"requirement_id": "R6", "target": {"kind": "self"}, "preserve": "action",
                                 "reason": "Save the report."}]}]}}
        payload["decision_example"] = {
            "observation": "Deliver(Decision(eligible, ineligible, assessment failed)) to the applicant.",
            "context": "Success returns {allowed: score >= threshold, score}. Failure returns "
                       "{allowed: false, error: message}, where message may be empty. Both reach the same "
                       "return input. The comparison and its inputs are internal dependencies.",
            "response": {
                "realizations": [{"requirement_id": "R4", "bindings": [
                    {"target": returned, "reason": "The applicant receives this result."}],
                    "reviewed": [{"target": returned, "remainder": "independent",
                                  "reason": "The decision and failure marker distinguish all three outcomes. "
                                            "Neither a score nor a diagnostic is promised."}]}],
                "demands": [
                    {"requirement_id": "R4", "path": ["allowed"], "preserve": "truth",
                     "reason": "Distinguish eligible from ineligible."},
                    {"requirement_id": "R4", "path": ["error"], "preserve": "presence",
                     "reason": "Only failure includes this key, even for an empty message."}]}}
        payload["field_example"] = {
            "context": "Return the ticket ID (R2). On rejection only, save its status and whether an appeal "
                       "was filed (R3). The record also includes phone and email. An appeal member exists "
                       "exactly when filed. The rejection arm passes the record at ir_archive input 0 to "
                       "a writer that wraps it in JSON. The return receives the same record.",
            "output_sites": [{"instruction_id": "ir_write", "operation_path": ["segments", 0, "ops", 0],
                              "recipient": "archive", "slots": 1, "via": [["ir_archive", "ir_write"]]}],
            "response": {
                "realizations": [{"requirement_id": "R2", "reviewed": [{
                    "target": returned, "path": [], "remainder": "independent",
                    "reason": "The caller only needs the ID to identify the ticket."}]},
                    {"requirement_id": "R3", "reviewed": [{
                    "target": port, "path": [], "remainder": "independent",
                    "reason": "Status and filing presence suffice for the rejection archive. It has no contact purpose."}]}],
                "demands": [{"requirement_id": "R2", "target": returned, "preserve": "value", "path": ["id"],
                             "reason": "Identify the ticket to the caller."},
                            {"requirement_id": "R3", "target": port, "preserve": "value",
                             "path": ["status"], "reason": "Record the rejection status."},
                            {"requirement_id": "R3", "target": port, "preserve": "presence",
                             "path": ["appeal"], "reason": "Only the filing fact is promised."}],
                "operation_demands": [{"instruction_id": "ir_write", "operation_path": ["segments", 0, "ops", 0],
                    "demands": [{"requirement_id": "R3", "target": {"kind": "self"}, "preserve": "action",
                                 "reason": "Save the rejection record."}]}]}}
    if kind in {"cfg", "processing"}:
        payload["aligned_boundary_examples"] = alignment_examples()
    return "VALIDATED FORMAT EXAMPLE (synthetic; names and citations are not target evidence)\n" + compact_json(payload)


def alignment_examples():
    """Small connected pairs, rather than another disconnected operation catalog.

    Numbering mirrors the public graph compiler and is checked by compilation
    tests. These examples run no compiler or validator while preparing a prompt.
    """
    def result(name):
        return {"type": "result", "identifier": name}

    def literal(value):
        return {"type": "literal", "literal_value": value}

    def inp(index=0):
        return {"kind": "input", "index": index}

    def ir(opcode, inputs=(), output=None):
        value = {"opcode": opcode}
        if inputs:
            value["inputs"] = list(inputs)
        if output is not None:
            value["outputs"] = [result(output)]
        return value

    def spec(ops=(), output=None):
        value = {"evidences": [deepcopy(EVIDENCE)]}
        if ops:
            value["segments"] = [{"mode": "local", "returns": [], "ops": list(ops)}]
        if output is not None:
            value["output_bindings"] = [{"output_index": 0, "value": output}]
        return value

    def pair(source, blocks, edges, specifications, locations=None):
        # Only demonstration coordinates change. Real prompt responses use the
        # supplied current CFG's IDs, never infer them from this example.
        refs = {block["block_ref"]: f"block_{index + 1:03d}" for index, block in enumerate(blocks)}
        for item in specifications:
            for segment in item.get("segments", []):
                for operation in segment["ops"]:
                    if operation["op"] == "branch":
                        for key in ("true_target", "false_target"):
                            operation[key] = refs[operation[key]]
        return {"source": source, "cfg": {"entry_block_ref": blocks[0]["block_ref"], "blocks": blocks,
                    "edges": [{"source_block_ref": a, "target_block_ref": b} for a, b in edges]},
                "processing": {"locations": locations or {}, "ir_semantics": {
                    f"ir_{index + 1:03d}": value for index, value in enumerate(specifications)}}}

    service = {"service": {"kind": "tool", "name": "Service", "evidences": [deepcopy(EVIDENCE)]}}
    call = {"op": "call", "location": "service", "inputs": [inp()], "output": "response",
        "input_contract": _single_argument_contract("Service requires the complete supplied string as its sole argument.")}
    caller = pair("Acquire a request string from context; helper(request) calls Service(request) and returns its actual response. "
        "Service requires the complete request string as its sole argument.", [
        {"block_ref": "entry", "data_source_kind": "context", "instructions": [
            ir("acquire_request", [{"type": "context_key", "identifier": "request"}], "request_value"), ir("dispatch")]},
        {"block_ref": "caller", "instructions": [ir("helper_call", [result("request_value")], "reply"), ir("return", [result("reply")])]}],
        [("entry", "caller")], [
            spec([{"op": "read", "location": "request", "output": "acquired"}], {"kind": "local", "name": "acquired"}),
            spec(), spec([deepcopy(call)], {"kind": "local", "name": "response"}), spec()],
        {**deepcopy(service), "request": {"kind": "runtime_context", "name": "request", "access_scope": "task",
            "retention": "task", "evidences": [deepcopy(EVIDENCE)]}})
    traversal = pair("For each URL in ['same','same'], call Service(URL); return the original URL list after traversal. "
        "Service requires the complete URL string as its sole argument.", [
        {"block_ref": "entry", "instructions": [ir("urls", [literal(["same", "same"])], "urls"), ir("dispatch")]},
        {"block_ref": "head", "instructions": [ir("dispatch", [result("urls")])]},
        {"block_ref": "body", "instructions": [ir("current_member", [result("urls")], "url"),
            ir("fetch", [result("url")], "reply"), ir("dispatch")]},
        {"block_ref": "exit", "instructions": [ir("return", [result("urls")])]}],
        [("entry", "head"), ("head", "body"), ("head", "exit"), ("body", "head")], [
            spec(output=inp()), spec(), spec([{"op": "branch", "input": inp(), "predicate": "has_member",
                "true_target": "body", "false_target": "exit"}]),
            spec([{"op": "member", "input": inp(), "output": "element"}], {"kind": "local", "name": "element"}),
            spec([deepcopy(call)], {"kind": "local", "name": "response"}), spec(), spec()], deepcopy(service))
    binary = pair("Given ready=false and retry=true, return 'ready' if ready, else 'retry' if retry, else 'stop'.", [
        {"block_ref": "ready_check", "instructions": [ir("dispatch", [literal(False)])]},
        {"block_ref": "retry_check", "instructions": [ir("dispatch", [literal(True)])]},
        {"block_ref": "ready", "instructions": [ir("return", [literal("ready")])]},
        {"block_ref": "retry", "instructions": [ir("return", [literal("retry")])]},
        {"block_ref": "stop", "instructions": [ir("return", [literal("stop")])]}],
        [("ready_check", "ready"), ("ready_check", "retry_check"), ("retry_check", "retry"), ("retry_check", "stop")], [
            spec([{"op": "branch", "input": inp(), "predicate": "truthy", "true_target": "ready", "false_target": "retry_check"}]),
            spec([{"op": "branch", "input": inp(), "predicate": "truthy", "true_target": "retry", "false_target": "stop"}]),
            spec(), spec(), spec()])
    return {"caller_boundary": caller, "guard_then_member": traversal, "binary_outcome_routing": binary}


def example_material():
    """Offline fixture for validating the exact prompt records, not a model call."""
    from skillflow.processing.generation.binding_examples import (
        _fixture, example_material as prepare, instruction, literal, result,
    )
    return prepare(_fixture("compact-interface", "Yield an existing value without a fake operation.", SOURCE,
        [instruction("ir_call", "get_replies", [literal(["a", "a"]), literal("cached")], "replies"),
         instruction("ir_return", "return", [result("replies")])], {}))

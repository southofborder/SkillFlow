"""One ordered graph across prose, typed declarations, and program-owned control cuts."""
from copy import deepcopy

import pytest

from skillflow.common.validation import StructuralValidationError
from skillflow.processing.binding import definition_scope, deferred_ports, execution_processing
from skillflow.processing.compiler.controls import program_processing_controls
from skillflow.processing.assembly.fragments import validate_fragment
from skillflow.cfg.construction.facts import assemble_graph_facts
from skillflow.cfg.construction.validation import FACTS, GraphFactsCorrection, validate_graph
from skillflow.cfg.construction.prompts import build_graph_facts_prompt
from skillflow.cfg.ir.references import cfg_instructions


def compile_rules(files, rows, make, locations=None):
    candidate = {"entry": rows[0]["label"], "instructions": rows}
    original = deepcopy(candidate)
    a = assemble_graph_facts(candidate, files=files, require_local_definitions=True, defer_calls=True)
    assert a.cfg and not a.gaps, a.gaps
    assert candidate == original
    source = {"files": [{"path": f.removeprefix("skill/"), "content": body} for f, body in files.items()]}
    ctx = dict(cfg=a.cfg, source=source, require_processing_records=True)
    instructions = cfg_instructions(a.cfg)
    generated = program_processing_controls(a.cfg, files)
    owners = instructions.keys() - generated.keys() - deferred_ports(a.cfg)
    payload = {"ir_semantics": {k: make(instructions[k]) for k in owners}, "locations": locations or {}}
    selected = validate_fragment("processing", payload, ctx, validation_gaps=definition_scope(a.cfg))
    graph, proc, gaps = execution_processing(a.cfg, a.facts, selected, source)
    assert not gaps and set(proc["ir_semantics"]) == set(cfg_instructions(graph))
    return graph, proc


def test_prose_program_keeps_response_at_the_end_of_a_straight_line():
    name = "skill/plan.md"
    files = {name: "Receive a query.\nClean it.\nAsk a service.\nFormat the answer.\nReturn it."}
    rows = [
        dict(label="start", function=dict(public=True, params=["q"]), source=[name, 1]),
        dict(ref="clean", inputs=["q"], outputs=["x"], source=[name, 2]),
        dict(ref="ask", inputs=["x"], outputs=["reply"], source=[name, 3], on_throw="propagate"),
        dict(ref="format", inputs=["reply"], outputs=["formatted"], source=[name, 4]),
        {"return": ["formatted"], "source": [name, 5]}]
    locations = {"remote": dict(kind="remote", name="service", evidences=[
        dict(file=name, start_line=3, end_line=3, reason="This service receives the request.")])}

    def rule(ir):
        if ir["metadata"].get("protected_action"):
            return dict(mode="local", inputs=[0, dict(name="v", response=0)], outputs=["v"],
                        effects=[dict(kind="deliver", target="remote", fields=[0])])
        return dict(mode="model", outputs=["value"],
                    relations=[dict(output="value", depends=[dict(input_index=0, property="value")])])

    graph, proc = compile_rules(files, rows, rule, locations)
    region, = [b["instructions"] for b in graph["blocks"].values()
               if any(i["metadata"].get("origin_ref", "").endswith("/ask") for i in b["instructions"])]
    clean, ask, dispatch = region
    assert clean["metadata"]["origin_ref"].endswith("/clean")
    assert dispatch["metadata"]["outcome_dispatch"]["producer"] == ask["id"]
    assert ask["metadata"]["origin_ref"].endswith("/ask")
    group, = proc["ir_semantics"][ask["id"]]["segments"]
    assert {c["phase"] for c in group["cases"]} == {"normal", "pre_request_error", "post_request_error"}


def test_prose_invokes_a_typed_definition_with_an_inline_expression():
    doc, code = "skill/recipe.md", "skill/lib.ts"
    files = {doc: "Check the supplied input.\nReport it.",
             code: "export function check(x: number) {\n const y = Boolean(x === 5);\n return y;\n}"}
    rows = [
        dict(label="main", source=[doc, 1]),
        dict(ref="invoke", local_entry="f1", inputs=[dict(literal=5)], outputs=["answer"], source=[doc, 1]),
        {"return": ["answer"], "source": [doc, 2]},
        dict(label="f1"),
        dict(ref="check", inputs=["f1.x"], outputs=["y"], source=[code, 2]),
        {"return": ["y"], "source": [code, 3]}]

    def make(ir):
        assert ir["metadata"]["origin_ref"].endswith("/check")
        expr = dict(op="eq", left=dict(op="ref", value=dict(kind="input", index=0)),
                    right=dict(op="literal", value=5))
        return dict(mode="local", outputs=["passed"], relations=[dict(output="passed", expression=expr)])

    graph, proc = compile_rules(files, rows, make)
    instances = [k for k, ir in cfg_instructions(graph).items() if ir["metadata"].get("origin_ref", "").endswith("/check")]
    assert len(instances) == 2
    for key in instances:
        op, = proc["ir_semantics"][key]["segments"][0]["ops"]
        assert op["op"] == "compute" and op["expression"]["expression"]["op"] == "eq"


def test_cut_moves_predecessors_preserving_the_original_condition():
    doc = "skill/plan.md"
    files = {doc: "If enabled, submit and format. Otherwise use zero. Return the chosen result."}
    rows = [dict(label="main", source=[doc, 1]),
            dict(ref="get", inputs=[dict(context_key="enabled")], outputs=["x"]),
            {"branch": "x", "then": "a", "else": "b"},
            dict(label="a"), dict(ref="op", inputs=["x"], outputs=["r"], on_throw="propagate"),
            dict(ref="format", inputs=["r"], outputs=["av"]), dict(jump="m"),
            dict(label="b"), dict(ref="other", inputs=[dict(literal=0)], outputs=["bv"]),
            dict(label="m"), dict(ref="select", inputs=[{"from":"a", "result":"av"},
                 {"from":"b", "result":"bv"}], outputs=["y"]), {"return":["y"]}]
    graph = {"entry": "main", "instructions": [dict(r, source=[doc, 1]) for r in rows]}
    assembly = assemble_graph_facts(graph, files=files, require_local_definitions=True, defer_calls=True)
    assert assembly.cfg, assembly.gaps
    controls = program_processing_controls(assembly.cfg, files)
    merge, = [ir for ir in cfg_instructions(assembly.cfg).values() if ir["metadata"].get("transfer_predecessors")]
    preds = merge["metadata"]["transfer_predecessors"]
    assert preds[0] != "a" and preds[1] == "b"
    assert controls[merge["id"]]["segments"][0]["ops"][0]["op"] == "merge"


@pytest.mark.parametrize("empty_arm", [False, True])
def test_only_structural_selection_inherits_source_from_its_predecessors(empty_arm):
    f = "skill/choice.md"
    files = {f: "Check the condition.\nUse X.\nUse Y.\nReturn selected value."}
    rows = [dict(label="start", source=[f, 1]),
            dict(ref="in", inputs=[dict(context_key="enabled")], outputs=["flag"], source=[f, 1]),
            {"branch": "flag", "then": "a", "else": "b", "source": [f, 1]},
            dict(label="a"), dict(jump="end", source=[f, 2]),
            dict(label="b"), dict(jump="end", source=[f, 3]), dict(label="end"),
            dict(ref="choice", inputs=[{"from":"b", "literal":"Y"}, {"from":"a", "literal":"X"}], outputs=["value"]),
            {"return":["value"], "source":[f, 4]}]
    if empty_arm:
        del rows[4]["source"]
    assembly = assemble_graph_facts({"entry":"start","instructions":rows}, files=files, defer_calls=True)
    assert assembly.cfg, assembly.gaps
    merge, = [ir for ir in cfg_instructions(assembly.cfg).values() if ir["metadata"].get("transfer_predecessors")]
    assert merge["metadata"]["source_span"] == dict(file=f, start_line=1 if empty_arm else 2, end_line=3)
    assert "source" not in rows[-2]
    assert merge["id"] in program_processing_controls(assembly.cfg, files)


@pytest.mark.parametrize("branch_line", [1, 2])
def test_empty_bypass_can_have_multiple_controls_and_feed_multiple_joins(branch_line):
    f = "skill/rule.md"
    files = {f: "Check availability.\nCheck priority.\nUse the match.\nReturn the selections."}
    rows = [dict(label="begin", source=[f, 1]),
            dict(ref="read", inputs=[dict(context_key="enabled")], outputs=["flag"], source=[f, 1]),
            {"branch":"flag", "then":"choose", "else":"skip", "source":[f,1]},
            dict(label="choose"), {"branch":"flag", "then":"matched", "else":"skip", "source":[f,branch_line]},
            dict(label="matched"), dict(jump="join", source=[f, 3]),
            dict(label="skip"), dict(jump="bypass"),
            dict(label="bypass"), dict(jump="join"), dict(label="join"),
            dict(ref="left", inputs=[{"from":"bypass","literal":"X"},{"from":"matched","literal":"Y"}], outputs=["a"]),
            dict(ref="right", inputs=[{"from":"bypass","literal":False},{"from":"matched","literal":True}], outputs=["b"]),
            {"return":["a","b"],"source":[f,4]}]
    from skillflow.cfg.construction.ordered import ordered_facts
    wire = {"entry":"begin", "instructions":rows}
    facts = ordered_facts(wire, files)
    bypass = next(x for x in facts["blocks"] if x["ref"] == "bypass")
    assert bypass["exit"]["source"] == dict(file=f, start_line=1, end_line=branch_line)
    assembly = assemble_graph_facts(wire, files=files, defer_calls=True)
    assert assembly.cfg, assembly.gaps
    joins = [ir for ir in cfg_instructions(assembly.cfg).values() if ir["metadata"].get("transfer_predecessors")]
    assert len(joins) == 2
    for join in joins:
        assert join["metadata"]["source_span"] == dict(file=f, start_line=1, end_line=3)
        assert join["id"] in program_processing_controls(assembly.cfg, files)


def test_structural_origin_does_not_join_unrelated_files():
    from skillflow.cfg.construction.ordered import ordered_facts
    files = {"skill/a.md":"Observe.\nReturn.", "skill/b.md":"Transform."}
    rows = [dict(label="start"),
            dict(ref="read", inputs=[dict(context_key="x")], outputs=["x"], source=["skill/a.md",1]),
            {"branch":"x", "then":"arm", "else":"skip", "source":["skill/a.md",1]},
            dict(label="arm"), dict(jump="skip", source=["skill/b.md",1]),
            dict(label="skip"), dict(jump="out"), dict(label="out"),
            dict(ref="join", inputs=[{"from":"skip","result":"x"}], outputs=["y"]),
            {"return":["y"],"source":["skill/a.md",2]}]
    with pytest.raises(StructuralValidationError) as exc:
        ordered_facts({"instructions":rows},files)
    assert [d["path"] for d in exc.value.diagnostics] == ["/instructions/8/source"]


@pytest.mark.parametrize("catch", ["except ValueError:", "except:"])
def test_simple_except_routes_the_same_exception_across_inlined_calls(catch):
    f = "skill/library.py"
    files = {f: ("def attempt():\n    try:\n        return read()\n    except Exception:\n        pass\n    return\n\n"
                 f"def main():\n    try:\n        return attempt()\n    {catch}\n        return 0\n")}
    rows = [
        dict(label="caller", function=dict(public=True), source=[f, 8]),
        dict(ref="invoke", inputs=[], outputs=["answer"], source=[f, 10], local_entry="inner", on_throw="failed"),
        {"return":["answer"], "source":[f, 10]},
        dict(label="failed", source=[f, 11]), {"return":[{"literal":0}], "source":[f, 12]},
        dict(label="inner", function=dict(public=False), source=[f, 1]),
        dict(ref="attempt", inputs=[], outputs=["value"], source=[f, 3], on_throw="ignored"),
        {"return":["value"], "source":[f, 3]}, dict(label="ignored", source=[f, 4]), dict(jump="default", source=[f, 5]),
        dict(label="default"), {"return":[], "source":[f, 6]}]
    def make(_):
        return dict(mode="local", outputs=["v"], relations=[dict(output="v", expression={"op":"literal","value":"ok"})])

    graph, proc = compile_rules(files, rows, make)
    instructions = list(cfg_instructions(graph).values())
    caught = [ir for ir in instructions if ir["opcode"] == "python_handler_merge"]
    if catch == "except:":
        # Only the inner clause tests an exception. The caller just returns 0.
        assert len(caught) == 1
        assert not any(ir["opcode"] == "local_return" and ir["metadata"].get("completion") == "throw"
                       for ir in instructions)
        escape = next(e for e in graph["edges"] if e.get("condition_text") == "does not match Python handler")
        target = graph["blocks"][escape["target_block_id"]]["instructions"][0]
        assert target["opcode"] == "return" and target["inputs"][0]["literal_value"] == 0
        return
    assert len(caught) == 2
    thrown, = [ir for ir in instructions if ir["opcode"] == "local_return" and ir["metadata"].get("completion") == "throw"]
    assert any(ir["inputs"] == thrown["outputs"] for ir in caught)
    assert any(ir["outputs"] == thrown["inputs"] for ir in caught)


def test_protected_call_exposes_two_success_values_and_one_interface():
    name = "skill/guide.md"
    files = {name: "Read the supplied document.\nRequest two properties using its key.\nReturn both."}
    rows = [dict(label="start", function=dict(public=True, params=["q"]), source=[name, 1]),
            dict(ref="ask", inputs=["q"], outputs=["left", "right"], source=[name, 2], on_throw="propagate"),
            {"return":["left", "right"], "source":[name, 3]}]
    evidence = [dict(file=name, start_line=2, end_line=2, reason="This service receives the key.")]
    locations = {"remote": dict(kind="remote", name="service", evidences=evidence)}
    def rule(ir):
        key = dict(path=["key"], property="value")
        slot = dict(input_index=0, required=[dict(**key, if_present=True)], remainder="independent", reason="Key only.")
        effect = dict(kind="deliver", target="remote", fields=[0], required=[dict(input_index=0, **key)],
                      input_contract=dict(inputs=[slot], reason="The key is required.", evidences=evidence))
        return dict(mode="local", inputs=[0, dict(name="reply", response=0)], outputs=["a","b"],
                    relations=[dict(output=k, copy_from=dict(input_index=1, path=[k])) for k in ("a","b")],
                    effects=[effect])
    graph, proc = compile_rules(files, rows, rule, locations)
    call, = [ir for ir in cfg_instructions(graph).values() if ir["metadata"].get("protected_action")]
    record = proc["ir_semantics"][call["id"]]
    assert [b["output_index"] for b in record["output_bindings"]] == [0, 1]
    group, = record["segments"]
    normal, before, after = group["cases"]
    assert group["outcome"] == {} and not before.get("segments")
    for case in (normal, after):
        slot, = case["segments"][0]["ops"][0]["input_contract"]["inputs"]
        assert slot["required"] == [dict(path=["key"], property="value")]
    assert [op["op"] for op in after["segments"][0]["ops"]] == ["deliver"]


def test_interactive_reply_is_not_another_delivery():
    name = "skill/guide.md"
    files = {name: "Given an operator and a change.\nAsk the operator for confirmation.\nReturn the answer."}
    rows = [dict(label="start", function=dict(public=True, params=["person","prompt"]), source=[name,1]),
            dict(ref="ask", inputs=["person","prompt"], outputs=["answer"], source=[name,2]),
            {"return":["answer"], "source":[name,3]}]
    locations = {"audience": dict(kind="user", name="operator", access_scope="recipient", evidences=[
        dict(file=name, start_line=2, end_line=2, reason="Ask for confirmation.")])}
    def make(_):
        return dict(inputs=[0, 1, dict(name="reply", response=0)], outputs=["reply"],
                    effects=[dict(kind="deliver", target="audience", receiver=0, fields=[1])])
    graph, proc = compile_rules(files, rows, make, locations)
    ask, = [r for r in proc["ir_semantics"].values() if r.get("segments")]
    call, = ask["segments"][0]["ops"]
    assert call["op"] == "call" and call["inputs"] == [{"kind":"input", "index":1}]
    assert call["output"] == "reply" and call["receiver"]["index"] == 0


def test_all_unlocated_actions_are_returned_in_one_correction():
    path = "skill/guide.md"
    value = {"instructions": [dict(label="begin", source=[path, 1]),
        dict(ref="read", inputs=[dict(context_key="choice")], outputs=["x"]),
        dict(ref="format", inputs=["x"], outputs=["y"]), {"return": ["y"], "source": [path, 3]}]}
    with pytest.raises(StructuralValidationError) as exc:
        validate_graph(FACTS, value, {"files": {path: "Read.\nFormat.\nReturn."}})
    assert [d["path"] for d in exc.value.diagnostics] == ["/instructions/1/source", "/instructions/2/source"]


def test_ordered_correction_preserves_accepted_rows_and_repairs_real_source_input():
    doc = "skill/plan.md"
    files = {doc: "Use 1.\nReturn it."}
    rows = [dict(label="main", source=[doc, 1]),
            dict(ref="one", inputs=[dict(literal=1)], outputs=["value"], source=[doc, 1]),
            {"return":["missing"], "source":[doc, 2]}]
    previous = dict(entry="main", instructions=deepcopy(rows))
    strategy = GraphFactsCorrection(files, require_local_definitions=True, defer_calls=True)
    context = dict(files=files, graph_facts_strategy=strategy, require_local_definitions=True, defer_calls=True)
    with pytest.raises(StructuralValidationError) as exc:
        validate_graph(FACTS, previous, context)
    errors = exc.value.diagnostics
    assert strategy.can_correct(previous, errors)
    assert "Numbered rows" in strategy.build_prompt("full source", previous, errors)
    fixed = strategy.merge(previous, {"edits":[{"index":2, "rows":[{"return":["value"], "source":[doc, 2]}]}]})
    assert previous["instructions"] == rows and fixed["instructions"][:2] == rows[:2]
    assert validate_graph(FACTS, fixed, context)["cfg"]
    with pytest.raises(StructuralValidationError):
        strategy.merge(previous, {"edits":[{"index":7, "rows":[]}]})


def test_ordered_request_and_correction_do_not_reintroduce_old_block_schema():
    files = {"skill/plan.md": "Ask for a query, then return the cleaned query."}
    prompt = build_graph_facts_prompt(files=files, documents={"flow":"Use the request."},
                                      global_requirements="Trace dependencies.")
    assert "ORDERED SOURCE INSTRUCTIONS" in prompt and "GRAPH FACTS FORMAT" not in prompt
    assert files["skill/plan.md"] in prompt


def test_correction_cannot_move_a_formula_to_a_different_valid_instruction():
    from skillflow.processing.generation.correction import correction_scope, merge_slots
    before = dict(target={"instruction_id":"a", "path":[]}, expression={"op":"literal","value":True})
    after = dict(before, target={"instruction_id":"b", "path":[]})
    candidate = dict(expressions=[before], ir_semantics={"a":{}, "b":{}})
    records = {"/expressions/0":before, "/ir_semantics/b":{}}
    scope = correction_scope(candidate, [dict(path=k, code="local_issue") for k in records], records)
    update = dict(replacements=[dict(record_id="/expressions/0", value=after),
                                dict(record_id="/ir_semantics/b", value={"outputs":[]})])
    result = merge_slots(candidate, update, scope, validate_gap=None, instruction_ids={"a","b"})
    assert result == dict(candidate, ir_semantics={"a":{}, "b":{"outputs":[]}})


def test_receiver_uses_bound_object_without_adding_a_payload_argument():
    from skillflow.processing.compiler.projections import bind_unit_receiver
    ir = {"metadata": {"origin_ref": "ask", "script_content":"const reply = await session.ask(query);",
                       "source_span":dict(file="skill/api.ts", start_line=1, end_line=1)},
          "inputs":[dict(type="result", identifier=n) for n in ("f.session", "f.query")]}
    call = dict(op="call", location="service", inputs=[dict(kind="input", index=1)])
    bind_unit_receiver(ir, {"segments":[dict(ops=[call])]}, {}, {}, {"skill/api.ts":ir["metadata"]["script_content"]})
    assert call["receiver"] == dict(kind="input", index=0)
    assert call["inputs"] == [dict(kind="input", index=1)]


def _conditional_loop():
    f = "skill/loop.md"
    files = {f: "Start with two values.\nCheck for another item.\nSkip empty items.\n"
                "Update just the first value.\nReturn the pair."}
    rows = [
        dict(label="start"), dict(ref="init", inputs=[dict(literal=0)], outputs=["seed"], source=[f, 1]),
        dict(label="head"),
        *[dict(ref="select_" + n, outputs=[n], inputs=[
            {"from": "start", "result": "seed"}, {"from": "skip", "result": n},
            {"from": "take", "result": "updated" if n == "x" else n}]) for n in ("x", "y")],
        {"branch": "x", "then": "scan", "else": "done", "source": [f, 2]},
        dict(label="scan"), {"branch": "y", "then": "take", "else": "skip", "source": [f, 3]},
        dict(label="skip"), dict(jump="head", source=[f, 3]),
        dict(label="take"), dict(ref="edit", inputs=["x"], outputs=["updated"], source=[f, 4]),
        dict(jump="head", source=[f, 4]),
        dict(label="done"), {"return": ["x", "y"], "source": [f, 5]}]
    return files, rows


def test_each_back_edge_carries_only_the_values_unchanged_on_that_edge():
    files, rows = _conditional_loop()
    cfg, proc = compile_rules(files, rows, lambda ir: dict(mode="local", outputs=[0]))
    ops = list(cfg_instructions(cfg).values())
    by_result = {v["identifier"]: op for op in ops for v in op["outputs"]}
    x, y = [op for op in ops if len(op["inputs"]) == 3]
    for merge, slots in ((x, [1]), (y, [1, 2])):
        assert merge["inputs"][0] == ops[0]["outputs"][0]
        for i in slots:
            carrier = by_result[merge["inputs"][i]["identifier"]]
            assert carrier["inputs"] == merge["outputs"]
            assert proc["ir_semantics"][carrier["id"]]["output_bindings"] == [
                dict(output_index=0, value=dict(kind="input", index=0))]
    assert by_result[x["inputs"][2]["identifier"]]["metadata"]["origin_ref"].endswith("/edit")


def test_protected_back_edge_carries_values_without_changing_the_outcome_producer():
    files, rows = _conditional_loop()
    f, = files
    files[f] = files[f].replace("Skip empty items.", "Report empty items, then skip them.")
    rows.insert(9, dict(ref="notify", inputs=[dict(literal="Empty")], source=[f, 3], on_throw="propagate"))
    locations = {"log": dict(kind="remote", name="messages", evidences=[
        dict(file=f, start_line=3, end_line=3, reason="Report empty items.")])}

    def make(ir):
        if ir["metadata"].get("protected_action"):
            return dict(mode="local", outputs=[], effects=[dict(kind="deliver", target="log", fields=[0])])
        return dict(mode="local", outputs=[0])

    graph, proc = compile_rules(files, rows, make, locations)
    region, = [b["instructions"] for b in graph["blocks"].values()
               if any(i["metadata"].get("protected_action") for i in b["instructions"])]
    *copies, notify, dispatch = region
    assert dispatch["metadata"]["outcome_dispatch"]["producer"] == notify["id"]
    merges = [i for i in cfg_instructions(graph).values() if len(i["inputs"]) == 3]
    assert len(merges) == len(copies) == 2
    for merge, copy in zip(merges, copies):
        assert copy["inputs"] == merge["outputs"]
        assert copy["outputs"] == [merge["inputs"][1]]
        assert proc["ir_semantics"][copy["id"]]["output_bindings"] == [
            dict(output_index=0, value=dict(kind="input", index=0))]
    group, = proc["ir_semantics"][notify["id"]]["segments"]
    assert {case["phase"] for case in group["cases"]} == {"normal", "pre_request_error", "post_request_error"}


@pytest.mark.parametrize("bad", ["initial", "bypass", "ordinary"])
def test_only_a_real_back_edge_can_reuse_the_merge_result(bad):
    files, rows = _conditional_loop()
    f, = files
    if bad == "initial":
        rows[3]["inputs"][0]["result"] = "x"
    elif bad == "bypass":
        rows.insert(2, {"branch": "seed", "then": "head", "else": "skip", "source": [f, 1]})
    else:
        rows[11]["inputs"] = ["updated"]
    result = assemble_graph_facts(dict(entry="start", instructions=rows), files=files,
                                  require_local_definitions=True, defer_calls=True)
    assert "result_read_before_definition" in {g["code"] for g in result.gaps}

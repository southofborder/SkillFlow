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

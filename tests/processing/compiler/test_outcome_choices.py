"""A value choice may consume earlier results of this outcome only."""
import pytest

from skillflow.common.validation import StructuralValidationError
from skillflow.processing.assembly.fragments import validate_fragment
from skillflow.processing.generation.binding_examples import (
    _fixture, example_material, evidence, instruction, literal, local, result,
)


def sample(flag, *, staged=True, available=None):
    text = "Use the saved view if available. Otherwise select the saved fallback or the requested layout."
    choose = instruction("ir_choose", "choose", [literal(x) for x in (flag, "a", "b", "c", "d", "e")], "view")
    if available is not None:
        choose["inputs"].append(literal(available))
    material = example_material(_fixture("layout", text, text, [
        choose, instruction("ir_return_view", "return", [result("view")])], {}))
    locations = {key: dict(kind="storage", name=key, evidences=[evidence()]) for key in ("primary", "fallback")}
    start = dict(inputs=[dict(source="primary", name="saved")],
                 relations=[dict(output="ready", depends=[dict(input_index=0, property="value")])])
    fields = [dict(output="short" if i < 3 else "long", path=[f"f{i}"], copy_from=dict(input_index=i))
              for i in range(1, 6)]
    acquire = dict(inputs=[dict(source="fallback", name="other"), 1, 2, 3, 4, 5], relations=fields)
    choice = {"input_index": 0, "test": "truthy"}
    other = [acquire]
    if staged:
        acquire["relations"].append(dict(output="use_backup", depends=[dict(input_index=0, property="value")]))
        other.extend([
            dict(inputs=[0, "short", "long"], relations=[{"output": "layout", "if": choice, "then": 1, "else": 2}]),
            dict(inputs=["use_backup", "other", "layout"],
                 relations=[{"output": "result", "if": choice, "then": 1, "else": 2}])])
    else:
        acquire["inputs"].append(0)
        fields.insert(0, {"output": "result", "if": choice, "then": 0,
                          "else": {"if": {**choice, "input_index": 6}, "then": "short", "else": "long"}})
    initial = dict(inputs=["saved"], relations=[dict(output="result", copy_from=dict(input_index=0))])
    arms = [{"name": name, "phase": "normal", "disposition": "return", "condition": description,
             "segments": segments, "yield": local("result")}
            for name, description, segments in (("first", "ready", [initial]), ("second", "not ready", other))]
    if available is not None:
        for i, arm in enumerate(arms):
            arm["guard"] = dict(input_index=6, path=[], tests=[dict(kind="equals", value=True)], outcome=i)
    record = dict(evidences=[evidence()], segments=[start, dict(kind="cases", output="view", cases=arms)],
                  output_bindings=[dict(output_index=0, value=local("view"))])
    wire = dict(outcome="completed", realizations=[dict(requirement_id="R1")], demands=[
        dict(requirement_id="R1", target=dict(instruction_id="ir_return_view", side="input", index=0),
             preserve="value", reason=text)])
    wire.update(validate_fragment("processing", dict(locations=locations, ir_semantics={
        "ir_choose": record, "ir_return_view": dict(evidences=[evidence()])}), material))
    return material, wire


@pytest.mark.parametrize("staged", [True, False])
def test_read_and_selectors_stay_inside_their_actual_outcome(staged):
    _, wire = sample(True, staged=staged)
    start, group = wire["ir_semantics"]["ir_choose"]["segments"]
    assert start["ops"][0]["location"] == "primary"
    assert all("guard" not in case for case in group["cases"])
    first, second = group["cases"]
    assert not any(op["op"] == "read" for step in first["segments"] for op in step["ops"])
    assert second["segments"][0]["ops"][0]["location"] == "fallback"
    for segment in second["segments"][-2:]:
        op, = segment["ops"]
        assert op["expression"]["expression"] == {"op": "ref", "value": op["inputs"][0]}
        assert [arm["guard"]["outcome"] for arm in op["inputs"][0]["items"]] == [0, 1]
        assert segment["mode"] == "local" and not segment["returns"]


def test_a_partial_guard_cannot_be_used_as_a_complete_choice():
    from skillflow.processing.generation.response import compile_flat_response
    material, wire = sample(True)
    arm = wire["ir_semantics"]["ir_choose"]["segments"][1]["cases"][1]
    op = arm["segments"][-1]["ops"][0]
    op["inputs"][0]["items"].pop()
    with pytest.raises(StructuralValidationError) as exc:
        compile_flat_response(wire, material)
    assert any(d["code"] == "selector_evidence" for d in exc.value.diagnostics)


def test_declared_inputs_and_expressions_shift_once_after_an_unused_port_is_removed():
    from skillflow.processing.compiler.lowering import lower_record
    from skillflow.processing.compiler.removed_inputs import rewrite_wire

    ir = instruction("select", "value", [literal(v) for v in ("unused", False, [], "a", "b", "c")], "picked")
    ir["metadata"]["source_span"] = {**evidence(), "file": "skill/choose.ts"}
    unit = {"inputs": [1, 2, 3, 4, 5], "relations": [
        {"output": "answer", "if": {"input_index": 0, "test": "truthy"}, "then": 2,
         "else": {"if": {"input_index": 1, "test": "truthy", "path": ["length"]}, "then": 3, "else": 4}}]}
    arms = [dict(name="ok", condition="ok", phase="normal", disposition="return", segments=[unit],
                 **{"yield": local("answer")}),
            dict(name="abort", condition="abort", phase="local_error", disposition="throw")]
    record = lower_record(dict(segments=[dict(kind="cases", output="picked", cases=arms)],
                               output_bindings=[dict(value=local("picked"), output_index=0)]), ir, {})
    cfg = {"blocks": {"entry": {"instructions": [ir]}}}
    edited = rewrite_wire({"ir_semantics": {"select": record}}, cfg, [("select", 0)])
    steps = edited["ir_semantics"]["select"]["segments"][0]["cases"][0]["segments"]
    for segment, expected in zip(steps, (1, 0), strict=True):
        op, = segment["ops"]
        ref, = op["inputs"]
        assert ref == op["expression"]["expression"]["value"]
        for item in ref["items"]:
            assert item["guard"]["input_index"] == expected
            if expected == 1:
                assert item["guard"]["property"] == "cardinality" and not item["guard"]["path"]

"""A write can depend on operands that are never its stored content."""
import pytest

from skillflow.processing.generation.response import compile_flat_response
from skillflow.processing.compiler.removed_inputs import rewrite_wire
from skillflow.propagation.backward.material import prepare_demand_review
from skillflow.propagation.facts.index import prepare_doe_material
from skillflow.cfg.input_removal import remove_inputs
from skillflow.processing.generation.binding_examples import (
    _fixture, evidence, example_material, goal, inp, instruction, literal,
)
from skillflow.processing.assembly.services import to_payload
from skillflow.propagation.forward.conditions import payload_input_indices
from skillflow.cfg.ir.references import cfg_instructions
from skillflow.task.models import Task
from skillflow.propagation.facts.loading import materials_from_result
from skillflow.processing.material import prepare_material
from skillflow.propagation.forward.solver import propagate


def write_fixture(mode="replace", *, readback=False):
    fixture = _fixture("write", "Keep path and options separate from content.",
        "Write with the requested options, or unbind the destination. Preserve the requested result.",
        [instruction("ir_save", "write", [literal("body"), literal("path"), literal("encoding")]),
         instruction("ir_end", "return", [])], {})
    op = {"op": "write", "mode": mode, "target": "dest", "controls": [inp(2)]}
    if mode != "delete":
        op["input"] = inp()
    ops = [op]
    if readback:
        ops.append({"op": "read", "location": "dest", "output": "saved",
                    "demands": [goal({"kind": "output"})]})
    else:
        op["demands"] = [goal({"kind": "self"}, "action")]
    wire = {"outcome": "completed", "realizations": [{"requirement_id": "R1"}],
            "locations": {"dest": {"kind": "storage", "name": "destination",
                "operand_refs": [{"instruction_id": "ir_save", "side": "input", "index": 1}],
                "evidences": [evidence()]}},
            "ir_semantics": {"ir_save": {"evidences": [evidence()],
                "segments": [{"mode": "local", "ops": ops, "returns": []}]},
                "ir_end": {"evidences": [evidence()]}}}
    return example_material(fixture), wire


@pytest.mark.parametrize("mode,readback", [("replace", True), ("replace", False), ("append", False), ("delete", False)])
def test_write_controls_remain_action_dependencies_and_never_enter_saved_content(mode, readback):
    material, wire = write_fixture(mode, readback=readback)
    saved, raw, compiled, mapping = compile_flat_response(wire, material)
    solved = propagate(material["cfg"], to_payload(compiled))
    assert solved.status == "complete", solved.diagnostics
    record = solved.records.get("ir_save").events[0].atomic_ops[0]
    assert payload_input_indices(record) == (() if mode == "delete" else (0,))
    assert not record.changes[0].after.intersection(record.inputs[-1])
    if mode == "replace":
        assert record.changes[0].after == record.inputs[0]
    facts = materials_from_result(solved, material=material, raw_annotation=raw,
        compiled_annotation=compiled, mapping=mapping, wire_annotation=saved)
    assert len(prepare_doe_material(facts).sinks) == int(mode != "delete")
    review = prepare_demand_review(facts, Task.model_validate(material["task"]), facts.annotation,
        {"goals": compiled["demands"], "expressions": compiled["expressions"]}).to_dict()
    required = {row["node"]["slot"] for row in review["derivations"].values()
                if row["node"]["kind"] == "ir_input" and row["node"]["instruction_id"] == "ir_save"}
    assert required == ({0, 1, 2} if readback else {1, 2})
    for sink in review["sinks"]:
        assert len(sink["actual_payload"][0]["inputs"]) == 1
        assert all(item["input_index"] == 0 for item in sink["unestablished_ranges"])
        assert all(review["derivations"][item]["node"]["slot"] != 1 for item in sink["demanded_information"])


@pytest.mark.parametrize("as_default", [True, False])
def test_omitted_write_option_remaps_remaining_controls_and_task_slots(as_default):
    material, wire = write_fixture()
    op = wire["ir_semantics"]["ir_save"]["segments"][0]["ops"][0]
    cfg_instructions(material["cfg"])["ir_save"]["inputs"].append(literal("mode"))
    op["controls"].append(inp(3))
    op["demands"] = [goal(inp(2))]
    removed = {("ir_save", 2)}
    projected = rewrite_wire(wire, material["cfg"], removed, defaults=removed if as_default else set())
    cfg = remove_inputs(material["cfg"], removed)
    effective = prepare_material(material["source"], cfg, task_baseline=material["task"])
    saved, _, _, _ = compile_flat_response(projected, effective)
    write = saved["ir_semantics"]["ir_save"]["segments"][0]["ops"][0]
    assert write["input"] == inp()
    assert write["controls"] == ([{"kind": "literal", "value": "encoding"}, inp(2)] if as_default else [inp(2)])
    assert write["demands"][0]["target"] == inp(2 if as_default else 1)

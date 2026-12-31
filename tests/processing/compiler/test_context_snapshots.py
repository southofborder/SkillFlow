"""A context input already carries the value captured on instruction entry."""
import pytest

from skillflow.common.validation import StructuralValidationError
from skillflow.processing.compiler.actions import checked_action_bindings
from skillflow.processing.compiler.lowering import lower_record


def snapshot(fields, kind="context", locations=None, **ports):
    source = dict(file="skill/guide.md", start_line=1, end_line=1)
    inputs = [dict(type="context_key", identifier=name) for name in ("surface", "selection")]
    action = dict(ref="take", kind="receive", source=source)
    ir = dict(id="capture", opcode="receive", inputs=inputs, outputs=[dict(type="result", identifier="pair")],
              metadata=dict(source_actions=[action]))
    block = dict(data_source_kind=kind, instructions=[ir])
    material = dict(cfg=dict(blocks={"entry": block}),
                    source=dict(files=[dict(path="guide.md", content="Collect the current view and selection.")]))
    unit = dict(outputs=["combined"], relations=[dict(output="combined", **field) for field in fields], **ports)
    processing = {"locations": locations or {}}
    record = lower_record(unit, ir, processing)
    checked_action_bindings({**processing, "ir_semantics": {"capture": record}}, material)
    return record


def parts():
    return [dict(path=[name], copy_from=dict(input_index=i)) for i, name in enumerate(("view", "item"))]


def test_captured_values_can_form_one_object_without_a_second_acquisition():
    op, = snapshot(parts())["segments"][0]["ops"]
    assert op["op"] == "build"
    assert [(p["path"], p["value"]) for p in op["parts"]] == [
        (["view"], {"kind": "input", "index": 0}), (["item"], {"kind": "input", "index": 1})]


def test_capture_can_compute_a_single_value_from_multiple_inputs():
    deps = [dict(input_index=i, property="value") for i in (1, 0)]
    op, = snapshot([dict(depends=deps)])["segments"][0]["ops"]
    assert op["op"] == "relate"
    assert [f["input_index"] for f in op["fields"][0]["depends"]] == [1, 0]


@pytest.mark.parametrize("previous", [False, True])
def test_context_capture_can_be_written_with_or_without_reading_the_previous_state(previous):
    ports = [0, 1] + ([dict(source="recent", name="old")] if previous else [])
    deps = [dict(input_index=i, property="value") for i in range(len(ports))]
    row = snapshot([dict(depends=deps)], locations={"recent": dict(kind="storage", name="recent")},
                   inputs=ports, effects=[dict(kind="mutate", target="recent", after="combined")])
    ops = [op for segment in row["segments"] for op in segment["ops"]]
    assert [op["op"] for op in ops] == (["read"] if previous else []) + ["relate", "write"]
    assert ops[-1]["input"] == {"kind": "local", "name": ops[-2]["output"]}


def test_ordinary_computation_still_cannot_replace_a_remote_receipt():
    with pytest.raises(StructuralValidationError) as exc:
        snapshot(parts(), "external")
    assert [d["code"] for d in exc.value.diagnostics] == ["source_action_role"]


@pytest.mark.parametrize("fields", [parts(), [dict(depends=[dict(input_index=1, property="value")])]])
def test_declaring_an_unused_snapshot_cannot_launder_a_literal(fields):
    literals = [dict(kind="literal", value=i) for i in (1, 2)]
    with pytest.raises(StructuralValidationError) as exc:
        snapshot(fields, inputs=[*literals, 0])
    assert [d["code"] for d in exc.value.diagnostics] == ["source_action_role"]

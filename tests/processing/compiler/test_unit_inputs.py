"""Omitted and null unit ports both use the instruction's inputs."""

from copy import deepcopy

import pytest

from skillflow.processing.compiler.lowering import lower_units
from skillflow.processing.generation.binding_examples import evidence, inp


@pytest.mark.parametrize("nested", [False, True])
def test_supplement_and_relation_share_the_same_default_inputs(nested):
    ir = dict(id="sample", opcode="value", metadata={}, outputs=[],
              inputs=[dict(type="result", identifier="v")])
    cfg = {"blocks": {"entry": {"instructions": [ir]}}}

    def compile_unit(**ports):
        unit = dict(mode="local", outputs=["answer"], evidences=[evidence()],
                    relations=[dict(output="answer", depends=[dict(input_index=0, property="value")])],
                    **ports)
        target = dict(instruction_id="sample", path=["segments", 0] if nested else [])
        wire = dict(ir_semantics={"sample": {"segments": [unit]} if nested else unit},
                    expressions=[dict(target=target, expression=dict(op="ref", value=inp()), evidences=[evidence()])])
        original = deepcopy(wire)
        result = lower_units(wire, cfg)
        assert wire == original
        return result

    default = compile_unit()
    assert default == compile_unit(inputs=None) == compile_unit(inputs=[0])
    record, errors = default
    assert not errors and not record["expressions"]
    op, = record["ir_semantics"]["sample"]["segments"][0]["ops"]
    assert op["expression"]["expression"]["value"] == inp()
    _, errors = compile_unit(inputs=[])
    assert any(issue["code"] == "computation_unit" for issue in errors)

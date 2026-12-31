"""Verify the selected versions, not just the existence of a compiled relation."""
import pytest

from skillflow.doe.review import prepare_joint_sensitivity_review
from skillflow.processing.assembly.services import to_payload
from skillflow.processing.generation.response import compile_flat_response
from skillflow.propagation.facts.loading import materials_from_result
from skillflow.propagation.forward.solver import propagate
from tests.processing.compiler.test_outcome_choices import sample


def run(flag, **options):
    material, wire = sample(flag, **options)
    saved, raw, compiled, mapping = compile_flat_response(wire, material)
    result = propagate(material["cfg"], to_payload(compiled))
    facts = materials_from_result(result, material=material, raw_annotation=raw,
                                  compiled_annotation=compiled, mapping=mapping, wire_annotation=saved)
    facts.record_store.validate(require_complete=True)
    demand = prepare_joint_sensitivity_review(facts, facts.annotation).demand_dict()
    inputs = {(n["slot"], d["property"]) for d in demand["derivations"].values()
              if (n := d["node"])["kind"] == "ir_input" and n["instruction_id"] == "ir_choose"}
    reads = [endpoint["name"] for event in facts.records["ir_choose"]["events"]
             for op in event["atomic_ops"] if op["op"] == "read" for endpoint in op["endpoints"]]
    return inputs, reads, demand


@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize("flag,selected", [(True, (1, 2)), (False, (3, 4, 5))])
def test_only_the_selected_layout_and_selector_are_needed(flag, selected, staged):
    inputs, reads, demand = run(flag, staged=staged)
    assert reads == ["primary", "fallback"]
    assert inputs == {(0, "truth")} | {(i, "value") for i in selected}
    # Two actual reads, one primary use and two layout constructions.
    # Selecting among them does not introduce new model deliveries.
    assert len(demand["sinks"]) == 5


@pytest.mark.parametrize("available", [True, False])
def test_an_outer_guard_still_controls_the_read_and_inner_calculation(available):
    inputs, reads, demand = run(True, available=available)
    assert reads == (["primary"] if available else ["primary", "fallback"])
    assert inputs == {(6, "truth")} | (set() if available else {(0, "truth"), (1, "value"), (2, "value")})
    assert not any(row["code"] == "missing_local_record" for row in demand["diagnostics"])

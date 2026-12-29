"""Endpoint lessons remain executable examples, not semantic auto-repair rules."""
from copy import deepcopy

import pytest

from skillflow.processing.generation.binding_examples import example_material, sink_demand_examples
from skillflow.processing.assembly.compiler import compile_response


@pytest.mark.parametrize("index", range(6))
def test_independent_endpoint_and_exception_lessons_compile_without_mutation(index):
    example = sink_demand_examples()[index]
    before = deepcopy(example)
    material = example_material(example)
    raw, compiled, mapping = compile_response(example["annotation"], material)
    assert compiled["demands"]
    assert mapping["events"]
    assert raw["task_revision_id"] == material["task"]["task_sha256"]
    assert before == example


@pytest.mark.parametrize("index", range(3))
def test_semantically_missing_payload_seeds_are_not_auto_added_or_schema_errors(index):
    example = sink_demand_examples()[index]
    material = example_material(example)
    before = deepcopy(example)
    raw, deficient, _ = compile_response(example["contrast"], material)
    _, complete, _ = compile_response(example["annotation"], material)
    assert len(complete["demands"]) > len(deficient["demands"]) or index == 0
    assert example == before
    def seed_count(node):
        if isinstance(node, dict):
            return len(node.get("demands", [])) + sum(seed_count(value) for key, value in node.items() if key != "demands")
        if isinstance(node, list):
            return sum(seed_count(value) for value in node)
        return 0
    assert seed_count(raw) == seed_count(example["contrast"]) == len(deficient["demands"])
    if index == 0:
        # A producer-output seed remains distinct from the actual receiving slot.
        assert deficient["demands"][0]["target"] != complete["demands"][0]["target"]
    if index == 1:
        assert {goal["preserve"] for goal in deficient["demands"]} == {"action"}
        assert {goal["preserve"] for goal in complete["demands"]} == {"action", "value"}

"""A bad binding needs a local repair even when it was skipped by semantic checks."""
from copy import deepcopy

import pytest

from skillflow.common.llm.instructions import _render
from skillflow.common.llm.sections import render_fragment_material
from skillflow.common.source.packet import source_packet
from skillflow.processing.assembly.correction import fragment_correction_strategy
from skillflow.processing.assembly.material import fragment_prompt_parts
from skillflow.task.bindings import realization_coverage


@pytest.mark.parametrize("ids, missing, extra", [
    (["A", "B"], [], []), (["A", "A"], ["B"], []),
    (["A", "B", "B"], [], []), (["C", "A"], ["B"], ["C"]),
])
def test_coverage_counts_the_original_ids_once(ids, missing, extra):
    issues = realization_coverage({"A", "B"}, ids)
    if ids == ["A", "B"]:
        assert not issues
        return
    issue, = issues
    assert issue["code"] == "realization_coverage"
    assert issue["context"] == {"missing": missing, "unexpected": extra}


@pytest.mark.parametrize("section", ["bindings", "reviewed"])
def test_repair_keeps_the_actual_owner_and_neighbors(section):
    graph = {"block_prefix": "", "calls": [],
             "definitions": {"ir_003": ["value", None, {"description": "Elsewhere. " * 80}]},
             "blocks": {"source": [[[1, None, [], [3], 0]], []],
                        "read": [[[2, None, [3], [], 0]], []],
                        "unrelated": [[[3, None, [], [], 0]], []]}}
    data = dict(task={"requirements": [{"id": "A"}, {"id": "B"}], "issues": []},
                cfg=graph, documents={"processing": {"ir_semantics": {}}})
    prefix = render_fragment_material("task-correspondence", data)
    base = _render("Locate.", prefix, "Rules.", source_packet({"input": "All source."}), "Reply.")
    row = {"requirement_id": "B", section: [{"target": {"instruction_id": "ir_002", "side": "unknown"}}]}
    candidate = {"realizations": [{"requirement_id": "A"}, row]}
    original = deepcopy(candidate)
    ptr = "/realizations/1"
    diagnostic = dict(code="schema", path=ptr + "/" + section + "/0/target", message="Use a real target.")
    error = dict(diagnostic, audit={"raw_diagnostics": [{"message": "union alternative"}]})
    strategy = fragment_correction_strategy("task-correspondence")
    rendered = strategy.build_prompt(base, candidate, [error])
    _, view, suffix = fragment_prompt_parts(rendered)
    assert set(view["cfg"]["blocks"]) == {"source", "read"}
    assert view["correction"] == {"records": {ptr: row}, "diagnostics": [diagnostic]}
    assert "All source." in suffix
    assert "audit" in error and candidate == original
    updated = {"requirement_id": "B", section: [{"target": {"instruction_id": "ir_002", "side": "input", "index": 0}}]}
    corrected = strategy.merge(candidate, {"replacements": [{"record_id": ptr, "value": updated}]})
    assert corrected == {"realizations": [original["realizations"][0], updated]}

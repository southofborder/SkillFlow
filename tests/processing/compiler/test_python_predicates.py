"""Source test generation and feasibility share one value and its scope."""

import pytest

from skillflow.processing.compiler.conditions import branch_transfers
from skillflow.processing.units.selectors import CaseGuard
from skillflow.propagation.forward.selectors import selector_outcomes


def branch(source="if not items:", file="skill/runner.py", index="flag"):
    span = {"file": file, "start_line": 2, "end_line": 2}
    value = {
        "id": "test",
        "opcode": "value",
        "metadata": {"source_span": span, "script_content": source},
        "inputs": [{"type": "result", "identifier": "items"}],
        "outputs": [{"type": "result", "identifier": "flag"}],
    }
    read = {
        "id": "dispatch",
        "opcode": "dispatch",
        "metadata": {"source_span": span, "branch_test": {"input_index": 0, "test": "truthy"}},
        "inputs": [{"type": "result", "identifier": index}],
        "outputs": [],
    }
    cfg = {
        "blocks": {"main": {"instructions": [value, read]}},
        "edges": [{"source_block_id": "main", "target_block_id": t} for t in ("yes", "no")],
    }
    return dict(branch_transfers(cfg))


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, True),
        ([], True),
        ({}, True),
        ("", True),
        (0, True),
        (False, True),
        ([False], False),
        ({"flag": False}, False),
        ("0", False),
    ],
)
def test_source_negation_covers_empty_scalars_and_containers(value, expected):
    rows = branch()["test"]["segments"][0]["cases"]
    guard = CaseGuard.model_validate(rows[0]["guard"]).model_dump(mode="json")
    (selected,) = selector_outcomes({"v": {"content": {"form": "literal", "value": value}}}, "v", guard)
    assert rows[selected]["yield"] == {"kind": "literal", "value": expected}


@pytest.mark.parametrize(
    "source,file,slot",
    [
        ("if not items or override:", "skill/runner.py", "flag"),
        ("if not items:", "skill/runner.md", "flag"),
        ("if not items:", "skill/runner.py", "other"),
        ("if not check():", "skill/runner.py", "flag"),
    ],
)
def test_only_the_branch_consuming_the_whole_simple_test_gets_a_rule(source, file, slot):
    assert "test" not in branch(source, file, slot)


def test_source_branch_uses_the_language_of_the_predicate():
    def outcomes(path, content):
        predicate = branch("if fields:", file=path)["dispatch"]["segments"][0]["ops"][0]["selector"]
        return selector_outcomes({"v": {"content": content}}, "v", predicate)

    for fields in ([], {}, [False], {"count": 0}, "nonempty", 0, False, True):
        data = {"form": "literal", "value": fields}
        assert outcomes("app.py", data) == {int(not fields)}
    assert outcomes("app.js", {"form": "literal", "value": []}) == {0}
    assert outcomes("guide.md", {"form": "literal", "value": ["text"]}) == {1}
    symbolic = {
        "form": "known_parts",
        "parts_complete": False,
        "parts": [{"path": [{"kind": "element", "scope": "items"}], "data": "x"}],
    }
    assert outcomes("app.py", symbolic) == {0, 1}


def test_a_completed_append_establishes_python_truth_even_with_an_unknown_prefix():
    data = {
        "old": {"content": {"form": "opaque"}},
        "new": {
            "content": {"form": "accumulated_collection", "base": "old", "mode": "item", "added": "entry"}
        },
    }
    predicate = branch("if values:")["dispatch"]["segments"][0]["ops"][0]["selector"]
    assert selector_outcomes(data, "new", predicate) == {0}


def test_symbolic_element_does_not_establish_nonempty_input():
    guard = branch()["test"]["segments"][0]["cases"][0]["guard"]
    data = {
        "v": {
            "content": {
                "form": "known_parts",
                "parts_complete": False,
                "parts": [{"path": [{"kind": "element", "scope": "loop"}], "data": "x"}],
            }
        }
    }
    assert selector_outcomes(data, "v", guard) == {0, 1}
    data["v"]["content"] = {"form": "opaque", "known_object": True}
    assert selector_outcomes(data, "v", guard) == {0, 1}
    data["v"]["content"] = {"form": "literal", "value": []}
    assert selector_outcomes(data, "v", {"tests": [{"kind": "js_truthy"}], "path": []}) == {0}

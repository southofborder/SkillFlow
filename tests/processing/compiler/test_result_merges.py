"""A protected result belongs to the edge that defined it, not an input ordinal."""

from copy import deepcopy

import pytest

from skillflow.processing.compiler.calls import result_merges


def _branches(*, raises, target="join"):
    def protected(name):
        error = f"{name}.error"
        dispatch = {
            "producer": name,
            "on_throw": target if raises else "catch",
            "on_return": "continuation" if raises else target,
        }
        return {
            "instructions": [
                {
                    "id": name,
                    "metadata": {"throw_output": error},
                    "outputs": [{"identifier": f"{name}.value"}, {"identifier": error}],
                },
                {"id": name + ".dispatch", "metadata": {"outcome_dispatch": dispatch}},
            ]
        }

    chosen = "error" if raises else "value"
    join = {
        "id": "combined",
        "metadata": {"transfer_predecessors": ["left", "right"]},
        "inputs": [{"type": "literal", "value": "header"}]
        + [{"type": "result", "identifier": f"{name}.{chosen}"} for name in ["B", "A"]],
    }
    cfg = {"blocks": {"left": protected("A"), "right": protected("B"), "join": {"instructions": [join]}}}
    merge = {
        "op": "merge",
        "incoming": [
            {"value": {"kind": "input", "index": i + 1}, "predecessor": block}
            for i, block in enumerate(("left", "right"))
        ],
    }
    record = {
        "segments": [{"ops": [merge, {"op": "deliver", "inputs": [{"kind": "local", "name": "combined"}]}]}]
    }
    return cfg, {"combined": record}


@pytest.mark.parametrize("raises", [False, True])
def test_repair_only_predecessor_order_not_consumers(raises):
    cfg, records = _branches(raises=raises)
    expected = deepcopy(records)
    items = expected["combined"]["segments"][0]["ops"][0]["incoming"]
    items[0]["predecessor"], items[1]["predecessor"] = ("right", "left")
    assert dict(result_merges(cfg, records)) == expected
    assert not dict(result_merges(cfg, expected))
    assert records == _branches(raises=raises)[1]


@pytest.mark.parametrize("other", ["unknown", "B.error", "A.value"])
def test_no_reorder_from_partial_duplicate_or_other_exit(other):
    cfg, records = _branches(raises=True)
    cfg["blocks"]["join"]["instructions"][0]["inputs"][2]["identifier"] = other
    assert not dict(result_merges(cfg, records))

"""Protected iteration keeps preparation separate from per-member effects."""
from copy import deepcopy

import pytest

from skillflow.processing.compiler.outcomes import complete_outcomes


ACTION = dict(opcode="value", metadata=dict(protected_action=True))


def step(kind):
    return dict(mode="default", ops=[dict(op=kind)])


def batch(*prefix):
    cases = [dict(phase="normal", disposition="return", segments=[step("call")]),
             dict(phase="pre_request_error", disposition="throw"),
             dict(phase="post_request_error", disposition="throw", segments=[step("deliver")])]
    loop = dict(kind="for_each", collection=dict(kind="local", name="selected"),
                body=[dict(kind="cases", cases=cases)], output="rows")
    return dict(segments=[*prefix, loop],
                output_bindings=[dict(output_index=0, value=dict(kind="local", name="rows"))])


def test_prepare_then_map_preserves_member_outcomes_and_publishes_only_success():
    rule = batch(step("select_part"), step("relate"))
    original = deepcopy(rule)
    complete_outcomes(ACTION, rule, {})
    assert rule["segments"][:-1] == original["segments"]
    loop, final = rule["segments"][-2:]
    normal, failed = final["cases"]
    assert normal["yield"] == original["output_bindings"][0]["value"]
    assert not normal["segments"] and not failed.get("segments") and "yield" not in failed
    assert failed["guard"] == dict(operand=loop["collection"], path=[], property="cardinality",
                                   tests=[dict(kind="equals", value=0)], outcome=1)


def test_preparation_does_not_stand_in_for_missing_member_failures():
    rule = batch(step("relate"))
    rule["segments"][-1]["body"] = [step("call")]
    with pytest.raises(ValueError, match="explicit outcome"):
        complete_outcomes(ACTION, rule, {})


@pytest.mark.parametrize("prefix", [
    step("write"), step("read"), step("call"), dict(mode="model", ops=[]),
    dict(kind="cases", cases=[dict(phase="local_error", disposition="throw")]),
])
def test_independent_effect_or_failure_cannot_be_folded_into_member_completion(prefix):
    with pytest.raises(ValueError, match="explicit outcome"):
        complete_outcomes(ACTION, batch(prefix), {})

"""A merge uses only the value from the incoming edge taken by this call."""
import pytest

from skillflow.cfg.instantiation.activations import call_ports


def protected(name, outputs, ok, failed):
    return {"ref": name, "operations": [{"ref": name, "opcode": "call", "inputs": [], "outputs": outputs}],
            "exit": {"kind": "outcome_dispatch", "producer": name, "on_return": ok, "on_throw": failed}}


def join(*incoming):
    select = {"opcode": "value", "inputs": [{"result": value} for _, value in incoming],
              "outputs": ["selected"], "metadata": {"transfer_predecessors": [pred for pred, _ in incoming]}}
    return {"ref": "join", "operations": [select], "exit": {"kind": "return", "values": [{"result": "selected"}]}}


def test_later_failure_reaches_same_handler_without_consuming_first_error_on_success():
    first = protected("first", ["err1", "value1"], "second", "join")
    second = protected("second", ["value2", "err2"], "done", "join")
    second["operations"][0]["inputs"] = [{"result": "value1"}]
    done = {"ref": "done", "operations": [], "exit": {"kind": "return", "values": [{"result": "value2"}]}}
    blocks = {b["ref"]: b for b in (first, second, done, join(("second", "err2"), ("first", "err1")))}
    assert call_ports(blocks, first, 0) == (["value1"], ["err1"])
    assert call_ports(blocks, second, 0) == (["value2"], ["err2"])


@pytest.mark.parametrize("direct", ["normal", "exception"])
def test_join_matches_result_and_error_by_predecessor(direct):
    ok, failed = ("join", "other") if direct == "normal" else ("other", "join")
    call = protected("invoke", ["a", "b"], ok, failed)
    other = {"ref": "other", "operations": [], "exit": {"kind": "jump", "target": "join"}}
    merged = join(("other", "a"), ("invoke", "b"))
    blocks = {b["ref"]: b for b in (call, other, merged)}
    expected = (["b"], ["a"]) if direct == "normal" else (["a"], ["b"])
    assert call_ports(blocks, call, 0) == expected
    # An ordinary operation at the join consumes both values on both paths.
    del merged["operations"][0]["metadata"]
    with pytest.raises(ValueError, match="separate result and error ports"):
        call_ports(blocks, call, 0)


def test_ordinary_call_still_rejects_two_outputs():
    call = protected("invoke", ["a", "b"], "ok", "failed")
    call["exit"] = {"kind": "return", "values": [{"result": "a"}]}
    with pytest.raises(ValueError, match="one result"):
        call_ports({"invoke": call}, call, 0)

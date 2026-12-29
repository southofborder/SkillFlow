"""Merged construction alternatives use the merged member layout, including holes."""
import pytest

from skillflow.propagation.forward.conditions import validate_record_consumption
from skillflow.propagation.forward.interpreter import TransferInterpreter
from skillflow.propagation.facts.models import AtomicOpRecord


def construction(name, *, first=False, second=False):
    inputs = []
    members = []

    def slot(value):
        inputs.append([value])
        return len(inputs) - 1

    for field, enabled in (("first", first), ("middle", None), ("second", second), ("tail", None)):
        guard = slot(f"{field}:{enabled}") if enabled is not None else None
        value = slot(f"{field}:{name}") if enabled is not False else None
        members.append(dict(path=[field], when_input_index=guard, value_input_index=value))
    return AtomicOpRecord(op="build", inputs=inputs, members=members, outputs=[[name]], alternatives=[
        dict(inputs=inputs, outputs=[[name]], bindings={"choice": name})])


@pytest.mark.parametrize("reverse", [False, True])
def test_merged_optional_payload_is_empty_only_in_the_omitting_alternative(reverse):
    absent = construction("absent")
    present = construction("present", first=True)
    merged = TransferInterpreter._merge_operations([present, absent] if reverse else [absent, present])
    assert [(m.when_input_index, m.value_input_index) for m in merged.members] == [
        (0, 1), (None, 2), (3, None), (None, 4)]
    assert merged.inputs == [
        {"first:False", "first:True"}, {"first:present"}, {"middle:absent", "middle:present"},
        {"second:False"}, {"tail:absent", "tail:present"}]
    rows = {a.bindings["choice"]: a for a in merged.alternatives}
    assert rows["absent"].inputs == [
        {"first:False"}, set(), {"middle:absent"}, {"second:False"}, {"tail:absent"}]
    assert rows["present"].inputs == present.inputs
    assert rows["absent"].outputs == absent.outputs and rows["present"].outputs == present.outputs
    checked = AtomicOpRecord.model_validate_json(merged.model_dump_json())
    assert checked == merged
    guards = {f"{key}:{v}": {"content": {"form": "literal", "value": v}}
              for key in ("first", "second") for v in (False, True)}
    validate_record_consumption(checked, guards)


def test_equal_arity_with_different_present_members_still_requires_remapping():
    left = construction("left", first=True)
    right = construction("right", second=True)
    assert len(left.inputs) == len(right.inputs)
    merged = TransferInterpreter._merge_operations([left, right])
    rows = {a.bindings["choice"]: a.inputs for a in merged.alternatives}
    assert rows["left"] == [
        {"first:True"}, {"first:left"}, {"middle:left"}, {"second:False"}, set(), {"tail:left"}]
    assert rows["right"] == [
        {"first:False"}, set(), {"middle:right"}, {"second:True"}, {"second:right"}, {"tail:right"}]
    # A subsequent join keeps the holes already present in the earlier join.
    again = TransferInterpreter._merge_operations([merged, construction("neither")])
    new_rows = {a.bindings["choice"]: a.inputs for a in again.alternatives}
    assert new_rows.pop("neither") == [
        {"first:False"}, set(), {"middle:neither"}, {"second:False"}, set(), {"tail:neither"}]
    assert new_rows == rows


@pytest.mark.parametrize("slot", [0, 2])
def test_condition_and_unconditional_value_still_require_evidence(slot):
    row = construction("record", first=True).model_dump(mode="json")
    row["alternatives"][0]["inputs"][slot] = []
    with pytest.raises(ValueError):
        AtomicOpRecord.model_validate(row)


def test_skipped_conditional_delivery_keeps_the_condition_after_merged_payload_slots():
    def delivery(slots):
        return AtomicOpRecord(op="deliver", inputs=slots, when_input_index=len(slots) - 1,
                              alternatives=[dict(inputs=slots)])

    merged = TransferInterpreter._merge_operations([
        delivery([["off"]]), delivery([["left"], ["right"], ["on"]])])
    assert merged.when_input_index == 2
    assert merged.inputs == [{"left"}, {"right"}, {"on", "off"}]
    skipped, = [a for a in merged.alternatives if "off" in a.inputs[2]]
    assert skipped.inputs == [set(), set(), {"off"}]
    sent, = [a for a in merged.alternatives if "on" in a.inputs[2]]
    assert sent.inputs == [{"left"}, {"right"}, {"on"}]

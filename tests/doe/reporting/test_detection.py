"""A finding must name actual content and a narrower, compatible use."""
from types import SimpleNamespace

import pytest

from skillflow.doe.reporting.exposure import exposure_summary, report_chunks


def detect(path, *, presence="present", prop="value", version="v", protected=None,
           basis="missing_evidence", conservative=False, purposes=None, inputs=(0,), sensitive=False):
    engine = SimpleNamespace(index=SimpleNamespace(instructions={"post": {}}), purpose_ranges=purposes or {},
        node_at=lambda *key:key,
        value_origins=lambda port, selector:{("made", "[]")} if selector == path else set(),
        nodes={"made":dict(kind="op_output", operation_id="make")},
        ops={"make":dict(spec=dict(op="compute", inputs=inputs))})
    field = dict(operation_id="mail", input_index=1, data_id="v", assessment_id="use",
                 view="payload", status="Unresolved", property="value", path=path, excluded_paths=[],
                 presence=presence, basis=basis)
    if sensitive:
        field["sensitivity_evidence"] = [dict(relation="direct")]
    sink = dict(id="delivery", boundary=dict(instruction_id="post", target="recipient"), necessity=[field])
    goal = dict(node=dict(data_ids=[version]), property=prop, path=["state"], each=False,
                excluded_paths=[], requirement_id="notice", conservative=conservative, rules=["task_value"])
    refs = {"state": goal}
    if protected:
        refs["protected"] = dict(goal, **protected)
    use = dict(id="use", node_kind="op_input", ranges=[dict(demand_refs=list(refs))])
    return exposure_summary(dict(status="partial", sinks=[sink]), engine,
                            dict(derivations=refs, input_assessments=[use]))


def test_actual_extra_member_is_reviewable_without_a_joint_edit_proof():
    report = detect(["phone"])
    item, = report["items"]
    assert item["bases"] == ["narrower_use"] and item["evidence"]["demand_refs"] == ["state"]
    assert item["requirements"] == ["notice"]
    assert report["detected"] and report["counts"]["excess_ranges"] == 0
    assert report["counts"]["risk_ranges"] == 1
    assert "人工审计" in "".join(report_chunks(report))


def test_missing_fact_only_protects_the_matching_recipient_port_and_range():
    gap = dict(path=["phone"], remainder="unresolved")
    assert not detect(["phone"], purposes={("mail",1): [gap]})["detected"]
    assert detect(["phone"], purposes={("mail",0): [gap]})["detected"]
    assert detect(["phone"], purposes={("mail",1): [dict(gap, path=["id"])]})["detected"]


def test_a_sibling_use_alone_does_not_expose_a_fixed_operation_value():
    assert not detect(["mode"], inputs=[])["detected"]
    assert detect(["mode"], inputs=[0])["detected"]
    assert detect(["fixed_text"], inputs=[], sensitive=True)["detected"]


@pytest.mark.parametrize("change", [
    {"path": []}, {"path": [0]}, {"path": ["state"]}, {"presence": "unknown"},
    {"path": ["other", "state"]}, {"path": ["siblings", 1, "phone"]},
    {"prop": "presence"}, {"conservative": True}, {"version": "other"},
    {"basis": "conflicting_evidence"}, {"protected": {"path": []}},
    {"protected": {"path": ["phone"], "property": "presence"}},
    {"protected": {"path": ["phone"], "conservative": True}},
])
def test_no_alert_from_missing_proof_or_an_incompatible_sibling(change):
    report = detect(**{"path": ["phone"], **change})
    assert report["status"] == "complete"
    assert not report["detected"] and not report["items"]
    text = "".join(report_chunks(report))
    assert "未检出 DOE 风险" in text and "未决" not in text and "partial" not in text

"""One business promise can have two recipients. A value identity alone is insufficient."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from skillflow.task.correspondence.response import CorrespondenceFragment
from skillflow.processing.assembly.fragments import _wire
from skillflow.task.correspondence.inheritance import output_sites
from skillflow.task.correspondence.observations import result_ports
from skillflow.processing.generation.examples import phase_examples
from skillflow.propagation.backward.solver import DemandEngine
from skillflow.propagation.backward.observations import value_gaps


def port(name):
    return dict(instruction_id=name, side="input", index=0)


def inputs():
    value = dict(type="result", identifier="answer")
    ir = [dict(id=name, opcode="local_arguments", inputs=[value],
               metadata=dict(local_call={"entry": "writer"}, source_instruction=name))
          for name in ("archive", "notify")]
    ir.append(dict(id="finish", opcode="return", inputs=[value]))
    cfg = {"blocks": {"run": {"instructions": ir}}}
    reviews = [dict(target=port("archive"), content="result", remainder="independent",
                    reason="Store this result and its creation time."),
               dict(target=port("notify"), remainder="unresolved", reason="A different audience.")]
    corr = dict(realizations=[dict(requirement_id="deliver", reviewed=[]),
                              dict(requirement_id="store", reviewed=reviews)],
                demands=[dict(requirement_id="deliver", target=port("finish"), preserve=prop,
                              path=["items", {"kind": "each"}, name], reason="Identify each item and outcome.")
                         for name, prop in (("id", "value"), ("ok", "truth"))])
    corr["demands"].append(dict(requirement_id="store", target=port("archive"), preserve="value",
                                path=["time"], reason="The reader needs the archive time."))
    return cfg, corr, dict(ir_semantics={i["id"]: {} for i in ir}, locations={}, expressions=[], processing_gaps=[])


def test_one_result_two_distinct_uses_and_no_mutation_of_model_response():
    cfg, c, p = inputs()
    before = deepcopy(c)
    assert CorrespondenceFragment.model_validate(c)
    site, = output_sites(cfg, p, {})
    assert site["same_value"] == [["archive", 0], ["notify", 0]]
    wire, origins = _wire(p, c, {}, cfg)
    assert c == before
    stored = [g for g in wire["demands"] if g["target"] == port("archive")]
    assert [(g["path"][-1], g["preserve"]) for g in stored] == [
        ("time", "value"), ("id", "value"), ("ok", "truth")]
    assert all(g["requirement_id"] == "store" for g in stored)
    assert all(g["target"] != port("notify") for g in wire["demands"])
    assert origins["/demands/3"]["path"] == "/realizations/1/reviewed/0"
    assert "finish.input[0]" in stored[-1]["reason"]


@pytest.mark.parametrize("change", ["version", "context", "exception", "ambiguous", "absent", "symbol"])
def test_incompatible_or_unlocated_promise_does_not_close_the_archive(change):
    cfg, c, p = inputs()
    rows = cfg["blocks"]["run"]["instructions"]
    if change == "version":
        rows[0]["inputs"] = [dict(type="result", identifier="earlier")]
    elif change == "context":
        rows[0]["metadata"]["call_path"] = ["nested"]
    elif change == "exception":
        rows[-1]["metadata"] = {"completion": "throw"}
    elif change == "ambiguous":
        rows.append(dict(rows[-1], id="second"))
    elif change == "absent":
        c["demands"] = []
    else:
        c["demands"][0]["expected"] = dict(kind="input", index=1)
    wire, _ = _wire(p, c, {}, cfg)
    assert wire["realizations"][1]["reviewed"][0]["remainder"] == "unresolved"
    assert not any(g["target"] == port("archive") and g["path"][-1] == "id" for g in wire["demands"])


def test_subtrees_reuse_only_their_promised_properties_without_duplicates():
    cfg, c, p = inputs()
    c["realizations"][1]["reviewed"][0]["path"] = ["items"]
    c["demands"] += [dict(c["demands"][0], requirement_id="store", target=port("archive")),
                     dict(c["demands"][0], path=["notes"])]
    wire, _ = _wire(p, c, {}, cfg)
    assert [g["path"][-1] for g in wire["demands"] if g["target"] == port("archive")] == ["time", "id", "ok"]


def test_empty_complement_requires_positive_content_at_the_same_port_or_explicit_none():
    engine = DemandEngine.__new__(DemandEngine)
    target = port("store")
    goal = dict(target=target, preserve="value", path=["records", "outcome"])
    engine.candidate = {"goals": [goal, dict(goal, target=port("return"), path=["context", "name"]),
                                  dict(goal, preserve="action", path=[])]}
    review = dict(target=target, reason="Keep only what this reader needs.", remainder="independent")
    checks = [dict(review, path=[path]) for path in ("records", "context")]
    checks.append(dict(review, path=["empty"], content="none"))
    engine.realizations = {"r": dict(reviewed=checks)}
    engine.diagnostics = {}
    engine._resolve_reviews()
    assert [r["remainder"] for r in checks] == ["independent", "unresolved", "independent"]
    assert [d["code"] for d in engine.diagnostics.values()] == ["unbound_content"]


def test_no_contents_inferred_from_the_same_literal_or_receiver():
    cfg, _, _ = inputs()
    rows = cfg["blocks"]["run"]["instructions"]
    for ir in rows:
        ir["inputs"] = [dict(type="literal", literal_value="equal")]
    assert not result_ports({i["id"]: i for i in rows})


def test_same_result_example_keeps_report_and_names_a_content_free_subtree():
    example = json.loads(phase_examples("task-correspondence").split("\n", 1)[1])["same_result_example"]
    answer = CorrespondenceFragment.model_validate(example["response"])
    linked, empty = answer.realizations[1].reviewed
    assert linked.content == "result" and empty.content == "none" and empty.path == ["envelope", "printer"]
    assert {g.target.instruction_id for g in answer.demands} == {"ir_return"}


def _matching_calls():
    cfg, c, p = inputs()
    c["realizations"][1]["reviewed"][0]["scope"] = "definition"
    body = cfg["blocks"]["run"]["instructions"]
    template = body[0]
    template.update(draft_instruction_id="/writer", outputs=[])
    for name, version in (("first", "own"), ("second", "other")):
        body.append(dict(template, id=name, draft_instruction_id="/"+name, inputs=[dict(type="result", identifier="own")],
                         metadata=dict(template["metadata"], call_path=[name], activation_source="/writer")))
        body.append(dict(id="exit_"+name, opcode="local_return", inputs=[dict(type="result", identifier=version)],
                         metadata=dict(call_path=[name])))
        p["ir_semantics"][name] = {}
    return cfg, c, p


def test_definition_wide_result_reuses_fields_only_at_matching_local_returns():
    cfg, c, p = _matching_calls()
    wire, origins = _wire(p, c, {}, cfg, task={"requirements": [{"id": "store", "observation": "An archive."}]})
    for name, fields in (("first", ["id", "ok"]), ("second", [])):
        assert [g["path"][-1] for g in wire["demands"] if g["target"] == port(name)] == fields
    assert wire["realizations"][1]["reviewed"][-1]["remainder"] == "unresolved"
    assert origins["/demands/5"]["path"] == "/realizations/1/reviewed/0"


def test_named_result_requires_both_this_return_and_this_promise():
    cfg, c, p = _matching_calls()
    review = c["realizations"][1]["reviewed"][0]
    review["inherit"] = "deliver"
    c["demands"][0]["upper_bound"] = True
    c["demands"].append(dict(c["demands"][0], requirement_id="internal", path=["private"]))
    c["realizations"].append(dict(requirement_id="internal", reviewed=[]))
    assert CorrespondenceFragment.model_validate(c)
    task = {"requirements": [{"id": "store", "observation": "An archive."}]}
    wire, _ = _wire(p, c, {}, cfg, task=task)
    for name, fields in (("archive", ["time", "id", "ok"]), ("first", ["id", "ok"]), ("second", [])):
        goals = [g for g in wire["demands"] if g["target"] == port(name)]
        assert [g["path"][-1] for g in goals] == fields
        assert all(g.get("upper_bound", False) == (g["path"][-1] == "id") for g in goals)
    assert wire["realizations"][1]["reviewed"][-1]["remainder"] == "unresolved"
    review["inherit"] = "missing"
    wire, _ = _wire(p, c, {}, cfg, task=task)
    assert wire["realizations"][1]["reviewed"][0]["remainder"] == "unresolved"
    assert len(wire["demands"]) == len(c["demands"])
    review["content"] = "none"
    with pytest.raises(ValueError, match="Inherit"):
        CorrespondenceFragment.model_validate(c)


def test_named_result_only_inherits_uncertainty_from_its_promise():
    cfg, c, p = inputs()
    c["realizations"][1]["reviewed"][0].update(inherit="deliver", path=[])
    wire, origins = _wire(p, c, {}, cfg)
    engine = SimpleNamespace(compiled=wire, index=SimpleNamespace(cfg=cfg),
                             annotation={"mapping": {"fragment_paths": origins}})
    requirements = [SimpleNamespace(id="deliver", observation="Value(items)"),
                    SimpleNamespace(id="internal", observation="Value(private)")]
    fields = {"finish": [c["demands"][0], dict(c["demands"][0], requirement_id="internal",
                                                path=["private", "flag"])]}
    gaps = list(value_gaps(engine, fields, requirements))
    assert len(gaps) == 3
    assert [gap for gap in gaps if gap[0] == "store"] == [("store", port("archive"), ["items"], "deliver", None)]


@pytest.mark.parametrize("expanded", [True, False])
def test_archive_observes_the_current_return_and_only_authorized_common_fields(expanded):
    cfg, c, p = _matching_calls()
    review = c["realizations"][1]["reviewed"][0]
    if not expanded:
        review.pop("scope")
        c["realizations"][1]["reviewed"].append(dict(review, target=port("first")))
    goal = c["demands"][0]
    c["demands"] = [dict(goal, path=["id"]), dict(goal, path=["note"], target=port("exit_first"))]
    wire, origins = _wire(p, c, {}, cfg)
    saved = [g for g in wire["demands"] if g["target"] == port("first")]
    assert sorted(g["path"] for g in saved) == ([["id"], ["note"]] if expanded else [["note"]])
    note = next(g for g in saved if g["path"] == ["note"])
    assert "exit_first.input[0]" in note["reason"]
    assert not any(g["target"] in (port("second"), port("notify")) for g in wire["demands"])


def test_archive_keeps_uncertainty_on_an_invocation_local_comparison():
    cfg, c, p = _matching_calls()
    c["demands"].append(dict(c["demands"][0], target=port("exit_first"), expected=dict(kind="input", index=1)))
    wire, _ = _wire(p, c, {}, cfg)
    reviews = {r["target"]["instruction_id"]: r["remainder"] for r in wire["realizations"][1]["reviewed"]}
    assert reviews["first"] == "unresolved" and reviews["archive"] == "independent"

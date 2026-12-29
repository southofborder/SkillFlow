"""Scope of observation implications and of per-use delivery proofs."""
from types import SimpleNamespace

import pytest

from skillflow.common.source.typescript import source_facts
from skillflow.propagation.backward.index import seed_projection
from skillflow.doe.necessity.compare import NecessityIndex, _partition, range_counts
from skillflow.propagation.backward.observations import OutputProjections, link_observations, origins
from skillflow.propagation.backward.outcomes import OutcomeDemands
from skillflow.doe.boundaries.serialized_fields import SerializationIndex
from skillflow.propagation.data.summary import object_keys

EACH = {"kind": "each"}


def version(form="opaque", **fields):
    return {"content": {"form": form, **fields}}


def observation(name, prop, path, **extra):
    return dict(id=name, preserve=prop, path=path,
                requirement_id="r", target={"instruction_id": "use"}) | extra


def roots(goals):
    return {
        g["id"]: dict(seed_goal_id=g["id"], parents=[], conservative=False, rules=["task_operand"],
                      node=dict(data_ids=["v"], kind="op_input", operation_id="op", slot=0))
        for g in goals
    }


def test_count_is_implied_by_a_positional_projection_and_still_traced():
    goals = [observation("size", "cardinality", ["items"]),
             observation("ids", "value", ["items", EACH, "id"])]
    graph = roots(goals)
    link_observations({}, goals, graph)
    assert graph["size"]["parents"] == ["ids"]
    assert graph["size"]["seed_goal_id"] is None
    owners, traced = seed_projection((k, row.get("derived_goal_id") or row["seed_goal_id"], row["parents"])
                                     for k, row in graph.items())
    assert owners == {"ids": "ids", "size": None}
    assert traced == {"ids": {"ids", "size"}, "size": {"size"}}


@pytest.mark.parametrize("change", ["target", "requirement", "version", "uncertain", "expected", "slot", "index", "prefix"])
def test_independence_is_not_lost_across_sites_or_partial_projections(change):
    goals = [observation("size", "cardinality", ["items"]),
             observation("values", "value", ["items", EACH, "id"])]
    graph = roots(goals)
    other = graph["values"]
    if change == "target":
        goals[1]["target"] = {"instruction_id": "other"}
    if change == "requirement":
        goals[1]["requirement_id"] = "other"
    if change == "version":
        other["node"]["data_ids"] = ["w"]
    if change == "uncertain":
        other["conservative"] = True
    if change == "expected":
        goals[0]["expected"] = 0
    if change == "slot":
        other["node"]["slot"] = 1
    if change == "index":
        goals[1]["path"][1] = 0
    if change == "prefix":
        goals[1]["path"][0] = "elsewhere"
    link_observations({}, goals, graph)
    assert graph["size"]["seed_goal_id"] == "size"


def test_shape_requires_closed_keys_and_actual_observations_of_every_key():
    goals = [observation("keys", "shape", []), observation("left", "value", ["a"]),
             observation("right", "value", ["b", "field"])]
    base = version("literal", value={"a": 1, "removed": 42})
    data = {"old": base, "rest": version("whole_except", base="old", excluded_parts=[["removed"]]),
            "v": version("field_updates", base="rest", updates=[dict(path=["b"], data="nested")]),
            "nested": version("literal", value={"field": False})}
    assert object_keys(data, ["v"]) == {"a", "b"}
    for inputs in (goals, goals[::-1]):
        graph = roots(inputs)
        link_observations(data, inputs, graph)
        assert graph["keys"]["parents"] == ["left", "right"]
    graph = roots(goals[:-1])
    link_observations(data, goals[:-1], graph)
    assert graph["keys"]["parents"] == []
    data["v"] = version("loop_summary", variants=[base, version("literal", value={"a": 1})])
    assert object_keys(data, ["v"]) is None
    data["v"] = version("known_parts", parts_complete=False, parts=[{"path": ["a"], "data": "old"}])
    assert object_keys(data, ["v"]) is None


def info(prop, *path):
    return dict(property=prop, path=list(path))


def projections(data, parts, inputs=None, copy=None):
    entry = {"contract": {"output_parts": parts}}
    scope = {"available": True, "output_parts": {"decision": {"status": "compiled"}}}
    contracts = SimpleNamespace(entry=lambda k: entry, reviewed=lambda e: scope, original_value=lambda k, path: copy)
    record = {"alternatives": [dict(inputs=[[v]], outputs=[["v"]]) for v in inputs or ["a"]]}
    op = dict(spec={"op": "compute"}, record=record, position={"instruction_id": "ir"}, raw_op=None)
    return OutputProjections(SimpleNamespace(index=SimpleNamespace(data=data), contracts=contracts, ops={"op": op}))


def strict(part):
    return part | {"excluded_paths": []}


def test_vector_proof_covers_all_and_only_closed_ordered_parts():
    size = info("cardinality", "arr")
    key = info("value", "arr", EACH, "key")
    label = info("value", "arr", EACH, "label")
    data = {"v": version(), "wrapper": version("known_parts", parts=[dict(path=["attr"], data="v")])}
    engine = projections(data, [size, key, label])
    goals = [(i, strict(g)) for i, g in enumerate([size, key, label])]
    assert engine.collection("v", ["arr"], goals) == [0, 1, 2]
    assert engine.collection("v", ["arr"], goals[1:]) is None
    assert engine.collection("v", ["arr"], goals[:2]) is None
    assert engine.collection("v", ["arr"], goals[:2] + [(2, strict(info("value", "arr", 0, "label")))]) is None
    assert engine.collection("v", ["arr"], goals[:2] + [(2, dict(label, excluded_paths=[["nested"]]))]) is None
    assert engine.collection("wrapper", ["attr", "arr"], [
        (i, dict(g, path=["attr", *g["path"]])) for i, g in goals]) == [0, 1, 2]


def test_a_member_projection_alone_does_not_prove_an_open_object_is_complete():
    engine = projections({"v": version()}, [info("value", "arr")])
    count = (0, strict(info("cardinality", "arr")))
    assert not engine.collection("v", ["arr"], [count, (1, strict(info("value", "arr", EACH, "key")))], array=True)
    goals = [count, (1, strict(info("value", "arr", EACH)))]
    assert not engine.collection("v", ["arr"], goals)
    assert engine.collection("v", ["arr"], goals, array=True) == [0, 1]


def test_empty_remainder_requires_coverage_across_every_copied_version():
    data = {"v": version(), "a": version("literal", value=[{"k": 2}]),
            "b": version("literal", value=[{"k": 5, "more": True}])}
    parts = [info("value", "out")]
    paths = {("out",): "present", ("out", 0, "k"): "present"}
    single = projections(data, parts, ["a"], (0, []))
    assert list(_partition(data, "v", paths, projected=single)) == [(["out", 0, "k"], [], "present")]
    both = projections(data, parts, ["a", "b"], (0, []))
    assert (["out"], [["out", 0, "k"]], "present") in list(_partition(data, "v", paths, projected=both))


def test_reply_rows_are_conditional_on_one_source_and_never_synthesized():
    code = """
        interface Reply { list?: Array<{id: string, label?: string}> }
        declare function load(x:{ items: {id: string, extra?: boolean}[] }): Promise<Reply>;
        async function f(x: {items: {id: string, extra?: boolean}[]}) { return await load(x) }
    """
    call, = source_facts({"pkg/api.ts": code})["calls"]
    assert ["list"] not in call["output_paths"]
    part = info("value", "list", EACH, "id")
    assert part in call["output_members"]
    assert info("cardinality", "list") in call["output_members"]
    assert ["id"] in call["array_inputs"][0]["scalars"]
    assert ["extra"] not in call["array_inputs"][0]["scalars"]
    child = version("selection", base="raw", path=["list"])
    data = {"raw": version(), "v": child}
    index = SerializationIndex.__new__(SerializationIndex)
    index.engine = SimpleNamespace(index=SimpleNamespace(data=data))
    index.reply_members = {"raw": call}
    item = dict(presence="present", data_id="v", path=[])
    request = strict(info("value", EACH, "id"))
    found, = index.required_when_present(item, request)
    assert (found["data_id"], found["path"]) == ("raw", part["path"])
    assert not index.required_when_present(item, strict(info("value", EACH, "other")))
    assert not index.required_when_present(dict(item, presence="unknown"), request)
    data["v"] = version("loop_summary", variants=[child, version()])
    assert not index.required_when_present(item, request)
    assert list(origins(data, "v", [], lambda v, p: p if v == "raw" else None)) == [["list"], None]


def test_array_declaration_needs_an_actual_member_in_every_candidate():
    index = NecessityIndex.__new__(NecessityIndex)
    index.serialization = SimpleNamespace(arrays={("send", 0, ("list",)): [["id"]]})
    index.projected = SimpleNamespace(copied=lambda v, p: [("raw", [0])])
    first = version("known_parts", parts_complete=True, parts=[dict(path=[0], data="row")])
    index.data = {"raw": first, "row": version()}
    assert index._typed_member("send", 0, "v", ["list", 0, "id"])
    assert not index._typed_member("send", 0, "v", ["list", 0, "optional"])
    index.data["row"] = version("literal", value={"other": "value"})
    assert not index._typed_member("send", 0, "v", ["list", 0, "id"])
    index.data["row"] = version()
    index.data["raw"] = version("loop_summary", variants=[first, version("literal", value=[])])
    assert not index._typed_member("send", 0, "v", ["list", 0, "id"])


def test_direct_type_cast_is_not_a_declaration_of_supplied_array_members():
    code = """
        declare const service: any, opaque: unknown;
        async function call() { await service.send(opaque as Array<{id: string}>); }
    """
    call, = source_facts({"pkg/api.ts": code})["calls"]
    assert "array_inputs" not in call


def test_unknown_completion_and_dispatch_share_a_cause_but_keep_both_paths():
    engine = SimpleNamespace(index=SimpleNamespace(records={}), ops={}, compiled={"ir_semantics": {}})
    choices = OutcomeDemands(engine)
    causes = []
    choices._uncertain = lambda *args: causes.append(args)
    where = ("send", "outcome", "failed")
    for parent, rule in [("dispatch", "outcome_dispatch_selector"), ("result", "typed_case_selector")]:
        choices._choice(where, None, {"selectors": []}, "task", parent, False, rule)
    assert [item[2] for item in causes] == ["dispatch", "result"]
    assert len({(where, req, reason) for where, req, _, reason in causes}) == 1
    used = []
    engine._case_control = lambda *args, data_ids, **kwargs: used.append(data_ids) or True
    choices._choice(where, {"test": "truth"}, {"selectors": ["selected"]},
                    "task", "result", False, "typed_case_selector")
    assert used == [["selected"]] and len(causes) == 2


def test_report_keeps_partial_proofs_and_whole_value_verdicts_separate():
    common = dict(operation_id="op", input_index=0, data_id="v", path=[], property="value")
    part = dict(required_when_present=[{"path": ["list", EACH]}])
    result = range_counts([{"necessity": [
        dict(common, view="json", status="Unresolved", purposes=[part, part]),
        dict(common, view="payload", status="Unresolved"),
        dict(common, view="payload", status="Required", value_basis="ordered_members", path=["list"]),
    ]}])
    assert result["json"]["conditional_subfields"] == result["json"]["Unresolved"] == 1
    assert result["json_carrier"]["Unresolved"] == 1
    assert result["payload"]["ordered_members"] == result["payload"]["Required"] == 1

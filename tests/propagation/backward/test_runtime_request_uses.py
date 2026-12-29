"""Concrete package evidence for EM19 request uses, separate from Task seeds."""
from collections import deque
from copy import deepcopy
from types import SimpleNamespace

import pytest

from skillflow.propagation.backward.solver import DemandEngine, need
from skillflow.propagation.backward.contracts import InputContracts, REQUEST_VALUE_RULES
from skillflow.common.source.typescript import source_facts
from skillflow.cfg.ir.references import target_key
from skillflow.processing.contracts.runtime import CONTRACT_VERSION


FILE = "skill/pkg.ts"
FILES = {FILE: """
import {Connection, attach} from "external";
interface Options { region: string; noise: string; extra?: string }
declare const cfg: Options;
function validate(options: Options) {
    if (!options.region) throw new Error("region needed");
}
function create() {
    return new Connection({settings: {zone: cfg.region, notes: cfg.noise}, debug: true});
}
function createOuter() {
    const transport = create();
    return attach({transport, id: "unused"});
}
function sideEffect() {
    const instance = new Connection({zone: cfg.region});
    return false;
}
declare const client: any, id: string;
function locate() { return `tables/${id}`; }
interface Query {
    keyHeaders?: {label: string}[];
    rows?: {keyValues: {value: string}[]}[];
}
async function query(): Promise<Query> {
    const table = locate();
    const [reply] = await client.lookup({
        table, keys: [{label: "size"}], extra: [{label: "noise"}], debug: true,
    });
    return reply as Query;
}
async function fromPacket(): Promise<Query> {
    const table = locate();
    const packet = {table, keys: [{label: "size"}]};
    const [reply] = await client.named(packet);
    return reply as Query;
}
async function paired(): Promise<Query> {
    const [reply] = await client.paired({keys: [{label: "size"}, {label: "debug"}]});
    return reply as Query;
}
async function mixed(): Promise<Query> {
    const [reply] = await client.mixed({keys: [{label: "size"}, {label: id}]});
    return reply as Query;
}
async function changedPacket(): Promise<Query> {
    const packet = {keys: [{label: "size"}]};
    packet.keys.pop();
    const [reply] = await client.changed(packet);
    return reply as Query;
}
async function projection(): Promise<Query> {
    const table = locate();
    const [reply] = await client.project({resource: `${table}/schema`});
    return {rows: reply.rows || []};
}
async function diagnostic(): Promise<Query> {
    const [reply] = await client.inspect({actual: id, tag: locate()});
    return reply as Query;
}
async function unused(): Promise<Query> {
    const table = locate();
    await client.discard({table, keys: [{label:"size"}]});
    return {rows: []};
}
declare function other(q: {field: string; extra?: object; labels: string[]}): Promise<Query>;
async function declared() {
    return await other({field:"name", labels:[], extra:{debug: true}});
}
"""}


def _apply(name, payload, output, *, uncertain=False, content=()):
    call = next(c for c in source_facts(FILES)["calls"] if c["callee"] == name)
    spec = {"op": "deliver"}
    slot = dict(input_index=0, required=[], remainder="unresolved", content_paths=list(content))
    op = dict(position=dict(instruction_id="site"), spec=spec, raw_op=("request",),
              record=dict(inputs=[["payload"]]))
    data = dict(payload=dict(content=dict(form="literal", value=payload)))
    index = SimpleNamespace(instructions=dict(site=dict(metadata=dict(source_span=call["source"]))), data=data)
    rows = [dict(instruction_id="site", raw_path=("request",), kind="tool", contract=dict(inputs=[slot]))]
    target = SimpleNamespace(index=index, ops=dict(send=op), compiled=dict(input_contracts=rows),
                             annotation=dict(material=dict(runtime_contract=dict(version=CONTRACT_VERSION))))
    target.contracts = InputContracts(target)
    target.contracts._compiled = True
    target.contracts._files = FILES
    target.contracts.transfer = lambda *a: dict(requirements=[], gaps=[], contract_ids=["tool"])
    before = deepcopy((rows, op, data))
    uses = []
    target.input = lambda key, slot, n, req, rule, parent: uses.append((rule, n["path"]))
    DemandEngine._contract_transfer(target, "send", output, "business", "parent", uncertain)
    assert before == (rows, op, data)
    assert all(rule in REQUEST_VALUE_RULES for rule, _ in uses)
    return uses


def test_adapter_queries_require_the_matching_reply_and_fixed_column():
    packet = dict(table="tables/a", keys=[dict(label="size")], extra=[dict(label="noise")], debug=True)
    result = need(path=[0, "rows", {"kind":"each"}, "keyValues", {"kind":"each"}, "value"])
    assert _apply("lookup", packet, result) == [
        ("runtime_adapter_input", ["table"]), ("runtime_adapter_input", ["keys", 0, "label"])]
    assert _apply("named", packet, result) == _apply("lookup", packet, result)
    assert not _apply("changed", packet, result)
    assert not _apply("lookup", packet, need(path=[0, "unrelated"]))
    assert not _apply("lookup", packet, need("action"))
    assert not _apply("lookup", packet, result, uncertain=True)
    assert not _apply("lookup", packet, need(path=[1]))
    assert not _apply("discard", packet, result)


def test_shape_or_spelling_alone_does_not_justify_a_column_or_resource():
    packet = dict(table="tables/a", keys=[dict(label="size")])
    assert not _apply("lookup", packet, need("presence", [0]))
    assert not _apply("inspect", dict(actual="a", tag="tables/a"), need(path=[0]))
    prefix = [0, "rows", {"kind": "each"}]
    resource = [("runtime_adapter_input", ["table"])]
    assert _apply("lookup", packet, need(path=prefix+["keyDebug"])) == resource
    assert _apply("lookup", packet, need(path=prefix+["keyValues",0,"value"])) == resource
    assert _apply("lookup", packet, need(path=[0, "rows"], excluded=[prefix+["keyValues"]])) == resource


def test_resource_projected_with_a_default_is_not_an_output_guarantee():
    packet = dict(resource="tables/a/schema")
    assert _apply("project", packet, need("truth", [0, "rows"])) == [
        ("runtime_adapter_input", ["resource"])]
    assert not _apply("project", packet, need(path=[0, "other"]))
    assert not _apply("project", {}, need("truth", [0, "rows"]))


def test_declared_inputs_preserve_only_supplied_named_business_scalars():
    packet = dict(field="name", labels=[], extra=dict(debug=True))
    assert _apply("other", packet, need("action")) == [("runtime_declared_input", ["field"])]
    assert not _apply("other", packet, need("action"), content=[["field"]])
    assert not _apply("other", packet, need("value"))


def test_required_handle_selects_only_checked_configuration_fields():
    packet = dict(settings=dict(zone="north", notes="unused"), debug=True)
    assert _apply("Connection", packet, need()) == [("runtime_factory_input", ["settings", "zone"])]
    assert not _apply("Connection", packet, need("truth"))
    assert not _apply("Connection", packet, need("action"))
    assert not _apply("Connection", packet, need(path=["other"]))
    assert not _apply("Connection", packet, need(), uncertain=True)
    assert not _apply("Connection", {}, need())
    assert not _apply("Connection", packet, need(), content=[["settings"]])
    constructors = [c for c in source_facts(FILES)["calls"] if c["callee"] == "Connection"]
    assert "factory_inputs" not in constructors[1]


def test_nested_factory_result_keeps_the_constructed_handle_only():
    assert _apply("attach", {"transport": {}, "id": "unused"}, need()) == [
        ("runtime_factory_input", ["transport"])]


EACH = {"kind": "each"}
VALUE = ["rows", EACH, "keyValues", EACH, "value"]
HEADER = ["keyHeaders", EACH, "label"]


def _receiver(name="lookup", *, component=False, columns=("size",), path=VALUE, kind="value"):
    """One real seed port, a typed reply and its request. No direct request goal."""
    call = next(c for c in source_facts(FILES)["calls"] if c["callee"] == name)
    e = DemandEngine.__new__(DemandEngine)
    e.nodes, e._node_at, e.raw_ops, e.diagnostics, e.derivations = {}, {}, {}, {}, {}
    e.bound_goals, e.queue, e.path_budget = set(), deque(), 20
    e.purpose_ranges, e.delivery_ports, e.unavailable_actions, e.request_sources = {}, {}, {}, {}
    recipient = dict(instruction_id="end", side="input", index=0)
    e.targets = {target_key(recipient): dict(kind="input", instruction_id="end", raw_path=["inputs", 0])}
    prefix = ["section"] if component else []
    review = dict(target=recipient, path=prefix, remainder="unresolved", selection=dict(aligned=False))
    e.realizations = dict(report=dict(status="expressed", reviewed=[review], gaps=[]))
    task = SimpleNamespace(id="report", observation="Requested reading", facts={"reading": kind})
    e.task = SimpleNamespace(requirements=[task], issues=[])
    g = dict(id="goal", target=recipient, requirement_id="report", preserve="value",
             upper_bound=True, fact="reading", path=prefix + path)
    e.candidate = dict(goals=[g])
    packet = dict(keys=[dict(label=k) for k in columns], debug=True)
    data = dict(payload=dict(content=dict(form="literal", value=packet)),
                selected=dict(content=dict(form="selection", base="answer", path=[0])),
                answer=dict(content=dict(form="opaque")))
    if component:
        data["composite"] = dict(content=dict(form="known_parts", parts=[
            dict(path=["section"], data="selected"), dict(path=["other"], data="unused")]))
    e.index = SimpleNamespace(instructions=dict(site=dict(metadata=dict(source_span=call["source"]))),
                              data=data, producers={"answer": {"reply"}}, coverage={"end": "processed"})
    e.ops = dict(send=dict(spec=dict(op="deliver", target="adapter", request_id="live"), generated=False,
                          position=dict(instruction_id="site"), raw_op=("request",), record=dict(inputs=[["payload"]])),
                 reply=dict(spec=dict(op="receive"), generated=False, record=dict(outputs=[["answer"]])))
    slot = dict(input_index=0, required=[], remainder="unresolved")
    e.compiled = dict(input_contracts=[dict(instruction_id="site", raw_path=("request",),
                                            kind="tool", contract=dict(inputs=[slot]))])
    e.annotation = dict(material=dict(runtime_contract=dict(version=CONTRACT_VERSION)))
    e.contracts = InputContracts(e)
    e.contracts._compiled, e.contracts._files = True, FILES
    e.contracts.transfer = lambda *a: dict(requirements=[], gaps=[], contract_ids=["tool"])
    e.node("ir_input", ir="end", slot=0, data=["composite" if component else "selected"])
    e.node("op_input", ir="site", op="send", slot=0, data=["payload"])
    e.node("op_output", ir="site", op="reply", slot=0, data=["answer"])
    return e


def _query(e, path=VALUE, *, prop="value"):
    initial = deepcopy(e.candidate)
    e.seed()
    if not e.queue:
        return []
    root = e.queue[0][0]
    n = need(prop, [0, *path])
    e.emit(e.node_at("op_output", "site", "reply", 0), n, "report", "selected_path", root, True)
    parent = e.queue[-1][0]
    e._contract_transfer("send", n, "report", parent, True)
    assert initial == e.candidate
    assert e.derivations[root]["conservative"] and e.derivations[parent]["conservative"]
    found = [d for d in e.derivations.values() if d["node"]["operation_id"] == "send"]
    assert all(d["parents"] == [parent] and not d["conservative"] and
               d["rules"] == ["runtime_adapter_input"] for d in found)
    return [d["path"] for d in found]


@pytest.mark.parametrize("kind", ["identity", "value"])
@pytest.mark.parametrize("component", [False, True])
def test_named_row_uses_its_fixed_request_not_the_response_labels(component, kind):
    e = _receiver(component=component, kind=kind)
    assert _query(e) == [["keys", 0, "label"]]
    assert not _query(_receiver(component=component, kind=kind, path=HEADER), HEADER)


@pytest.mark.parametrize("name, columns", [
    ("paired", ("size", "debug")), ("paired", ("size",)),
    ("mixed", ("size",)), ("lookup", ("size", "other")), ("lookup", ("mismatch",)), ("lookup", ()),
])
def test_single_recognised_descriptor_is_not_a_unique_actual_choice(name, columns):
    assert not _query(_receiver(name, columns=columns))


@pytest.mark.parametrize("case", ["unbound", "known", "shape", "position", "conflict", "inactive",
                                  "opaque", "other_call", "missing_version", "unreviewed", "content"])
def test_no_unqualified_request_from_a_bound(case):
    e = _receiver()
    goal, = e.candidate["goals"]
    review, = e.realizations["report"]["reviewed"]
    if case == "unbound":
        goal.pop("fact")
    elif case == "known":
        review["known"] = {"reading": {"file": FILE}}
    elif case == "shape":
        e.task.requirements[0].facts["reading"] = "shape"
    elif case == "position":
        goal["path"] = [*VALUE[:-2], 0, "value"]
    elif case == "conflict":
        e.candidate["goals"].append(dict(goal, id="alternate", path=["other"]))
    elif case == "inactive":
        e.index.coverage["end"] = "infeasible"
    elif case == "opaque":
        e.index.data["selected"]["content"] = dict(form="opaque")
    elif case == "other_call":
        e.index.producers["answer"].add("different")
        e.ops["different"] = deepcopy(e.ops["reply"])
    elif case == "missing_version":
        e.ops["reply"]["record"]["outputs"][0].append("unseen")
    elif case == "unreviewed":
        review.pop("selection")
    elif case == "content":
        review["content"] = "none"
    assert not _query(e, goal["path"])


def test_bound_facts_do_not_transfer_actions_or_shape():
    for prop in ("shape", "action", "cardinality", "presence"):
        assert not _query(_receiver(), prop=prop)


def test_an_adjacent_purpose_or_outer_review_cannot_supply_a_selection():
    e = _receiver(component=True)
    e.realizations["report"]["reviewed"][0]["path"] = []
    assert not _query(e)
    e = _receiver()
    e.task.requirements.append(SimpleNamespace(id="log", observation="log", facts={"reading": "value"}))
    e.realizations["log"] = deepcopy(e.realizations["report"])
    e.realizations["report"]["reviewed"][0]["known"] = {"reading": {"file": FILE}}
    e.candidate["goals"].append(dict(e.candidate["goals"][0], id="log_goal", requirement_id="log"))
    assert not _query(e)
    assert {req for req, _, _ in e.contracts.query_facts} == {"log"}


def test_component_with_its_own_named_fact_can_adopt_an_existing_result():
    e = _receiver(component=True)
    e.task.requirements.append(SimpleNamespace(id="sensor", observation="measurement", facts={"size": "value"}))
    e.realizations["sensor"] = dict(status="expressed", reviewed=[], gaps=[])
    review = e.realizations["report"]["reviewed"][0]
    review.pop("selection")
    review["inherit"] = "sensor"
    assert _query(e) == [["keys", 0, "label"]]


@pytest.mark.parametrize("case", ["matching", "sibling", "missing", "undeclared", "presence", "conflict",
                                  "other_use", "known", "wrong_position"])
def test_a_component_keeps_the_source_of_an_adopted_fact(case):
    e = _receiver(component=True)
    g, = e.candidate["goals"]
    review, = e.realizations["report"]["reviewed"]
    e.task.requirements[0].facts = {"section": "presence"}
    e.task.requirements.append(SimpleNamespace(id="sensor", observation="Per-site reading.",
                                               facts={"reading": "presence" if case == "presence" else "value"}))
    e.realizations["sensor"] = dict(status="expressed", reviewed=[], gaps=[])
    review.pop("selection")
    review["inherit"] = "sensor"
    if case != "missing":
        g["fact_source"] = "sensor" if case != "undeclared" else "unrelated"
    if case == "known":
        review["known"] = {"reading": {"file": FILE}}
    if case == "other_use":
        review.pop("inherit")
    if case == "wrong_position":
        review["path"] = ["other"]
    if case in {"sibling", "conflict"}:
        prefix = "other" if case == "sibling" else "section"
        if case == "sibling":
            e.realizations["report"]["reviewed"].append(dict(review, path=[prefix]))
            e.index.data["unused"] = dict(content=dict(form="opaque"))
        e.candidate["goals"].append(dict(g, id="alternative", path=[prefix, "rows", EACH, "axes", EACH, "value"]))
    expected = [["keys", 0, "label"]] if case in {"matching", "sibling"} else []
    assert _query(e) == expected


@pytest.mark.parametrize("value", ["size", "other", None])
def test_a_request_assumption_needs_the_same_selector_in_every_real_packet(value):
    e = _receiver()
    e.index.data["v2"] = dict(content=dict(form="literal", value={} if value is None else dict(keys=[dict(label=value)])))
    e.ops["send"]["record"]["inputs"][0].append("v2")
    assert _query(e) == ([["keys", 0, "label"]] if value == "size" else [])


def test_explicit_response_rule_wins_over_adapter_inference():
    e = _receiver()
    e.contracts.transfer = lambda *a: dict(requirements=[], gaps=[], contract_ids=["tool"], selected_need=True)
    assert not _query(e)

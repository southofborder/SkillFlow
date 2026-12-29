from types import SimpleNamespace

from skillflow.doe.boundaries.serialized_fields import SerializationIndex

SOURCE = """export function capture(obj: {id: string, note?: string}) {
    const text = JSON.stringify(obj, null, 2)
    const changed = JSON.stringify(obj, ["id"])
    return {text, changed}
}
export function hidden(JSON: {stringify(x: unknown): string}, obj: unknown) {
    return JSON.stringify(obj)
}
export function custom(obj: {name: string; toJSON(): number}) {
    return JSON.stringify(obj)
}
"""


def literal(value):
    return {"form": "literal", "value": value}


def test_only_boolean_truth_and_empty_array_length_fix_the_value():
    engine = bundle(literal({"ok": False, "zero": 0, "empty": [], "more": [False], "obj": {}}))
    index = SerializationIndex(engine)

    def proof(name, prop):
        item = dict(data_id="a", path=[name], presence="present")
        return index.value_basis(item, dict(property=prop, path=[name]))

    assert proof("ok", "truth") == "boolean"
    assert proof("zero", "truth") is None
    assert proof("empty", "cardinality") == "empty_array"
    assert proof("more", "cardinality") is None
    assert proof("obj", "cardinality") is None
    # A partial projection has a list shape but does not prove length zero.
    engine.index.data["a"]["content"] = {"form":"known_parts", "parts_complete":False,
        "parts":[{"path":["items",0,"id"], "data":"unknown"}]}
    assert proof("items", "cardinality") is None
    engine.index.data["a"]["content"] = {"form":"loop_summary", "variants":[
        {"content":literal({"items":v})} for v in ([], [1])]}
    assert proof("items", "cardinality") is None


def test_boolean_item_type_applies_only_to_matching_emitted_members():
    engine = bundle(literal([]))
    engine.annotation["material"]["source"]["files"][0]["content"] = """function f(
    list: unknown[], flag: boolean, maybe: boolean | null) {
    list.push({flag, maybe});
}"""
    engine.index.instructions["push"] = {"metadata":{"source_span":{
        "file":"skill/sample.ts","start_line":3,"end_line":3}}}
    engine.ops["push"] = {"position":{"instruction_id":"push"},"spec":{"op":"append","mode":"item"},
                          "record":{"inputs":[["a"],["row"]],"outputs":[["result"]]}}
    engine.index.data["row"] = {"content":{"form":"known_parts", "parts_complete":True,
        "parts":[{"path":[k],"data":"unknown"} for k in ("flag","maybe")]}}
    item = dict(data_id="a",path=[0,"flag"],presence="conditional",
                member_evidence={"present":["row"], "absent":["b"]})
    goal = dict(property="truth", path=[{"kind":"each"},"flag"])
    index = SerializationIndex(engine)
    assert index.value_basis(item, goal) == "boolean"
    assert index.value_basis(item, dict(goal,path=[1,"flag"])) is None
    assert index.value_basis(item, dict(goal,path=[])) is None
    assert index.value_basis(item, dict(goal,excluded_paths=[[0,"flag"]])) is None
    assert index.value_basis(dict(item,path=[0,"maybe"]),dict(goal,path=[0,"maybe"])) is None
    assert index.value_basis(dict(item,presence="unknown"), goal) is None
    assert index.value_basis(dict(item,member_evidence={"present":["row","unknown"]}),goal) is None
    del engine.ops["push"]
    assert SerializationIndex(engine).value_basis(item,goal) is None


def test_optional_boolean_proof_is_scoped_to_its_json_encoder_and_when_present():
    engine = bundle({"form":"loop_summary", "variants":[
        {"content":literal({})}, {"content":{"form":"known_parts","parts_complete":True,
        "parts":[{"path":["ok"],"data":"unknown"}]}}]})
    engine.annotation["material"]["source"]["files"][0]["content"] = """function f(obj: {ok?: boolean}) {
    return JSON.stringify(obj, null, 2);
}"""
    index = SerializationIndex(engine)
    item, = index.members("send", 0, "text1")
    goal = dict(property="truth", path=["ok"])
    assert item["presence"] == "unknown" and item["optional"]
    assert index.value_basis(item,goal) == "boolean"
    assert index.value_basis(dict(item, operation_id="other"),goal) is None
    assert index.value_basis(dict(item, optional=False),goal) is None


def test_raw_boolean_or_undefined_is_not_a_boolean_even_when_the_key_exists():
    engine = bundle({"form":"known_parts", "parts_complete":True,
                     "parts":[{"path":["ok"],"data":"unknown"}]})
    index = SerializationIndex(engine)
    index.booleans["a"] = index.optionals["a"] = {("ok",)}
    item = dict(data_id="a", path=["ok"], presence="present")
    assert index.value_basis(item, dict(property="truth", path=["ok"])) is None


def bundle(content, *, line=2):
    arg_count = {2:3, 3:2, 7:1, 10:1}[line]
    producer = {"position": {"instruction_id": "convert"}, "spec": {"op": "compute",
        "inputs": [{"kind": "input", "index": i} for i in range(arg_count)]},
        "record": {"inputs": [["a","b"]], "outputs": [["text1","text2"]],
                   "alternatives": [{"inputs": [[i]], "outputs": [[o]]}
                                    for i, o in (("a","text1"),("b","text2"))]}}
    source = {"files": [{"path":"sample.ts", "content":SOURCE}]}
    data = {"a": content, "b": literal({"other": 2}), "unknown": {"form":"opaque"},
            "undef": {"form":"selection", "base":"empty", "path":["missing"]},
            "empty": literal({})}
    span = {"file": "skill/sample.ts", "start_line": line, "end_line": line}
    instruction = {"inputs":[{"semantic_name":"obj"}], "metadata":{"source_span":span}}
    return SimpleNamespace(annotation={"material": {"source":source}},
        ops={"json": producer, "send":{"spec":{"op":"write"},"record":{"inputs":[["text1","text2"]]}}},
        index=SimpleNamespace(instructions={"convert":instruction}, data={k:{"content":v} for k,v in data.items()}))


def test_json_members_follow_actual_output_version_and_omit_undefined_properties():
    engine = bundle({"form":"known_parts", "parts_complete":True, "parts":[
        {"path":["id"],"data":"unknown"}, {"path":["note"],"data":"unknown"},
        {"path":["removed"],"data":"undef"}, {"path":["list",0],"data":"undef"}]})
    index = SerializationIndex(engine)
    fields = index.members("send",0,"text1")
    assert {tuple(r["path"]):r["presence"] for r in fields} == {
        ("id",):"present", ("note",):"unknown", ("list",0):"present"}
    assert all(r["data_id"]=="a" and r["operation_id"]=="json" and r["input_index"]==0 for r in fields)
    assert [r["path"] for r in index.members("send",0,"text2")] == [["other"]]
    assert not index.members("send",0,"unrelated")


def test_json_conditional_member_not_claimed_always_present():
    item = {"form":"loop_summary","variants":[{"content":literal(v)} for v in
        ({"id":1, "note":"text", "list":[None,False]}, {"id":1, "list":[None,False]})]}
    rows = SerializationIndex(bundle(item)).members("send",0,"text1")
    assert {tuple(x["path"]):x["presence"] for x in rows} == {
        ("id",):"present", ("list",0):"present", ("list",1):"present", ("note",):"unknown"}


def test_conditional_spread_type_applies_only_to_a_recorded_member_of_that_build():
    source = """export function encode(label?: string) {
    const obj: {info:{label?:string}} = {info:{...(label && {label})}};
    const text = JSON.stringify(obj, null, 2);
}"""
    built = {"form": "known_parts", "parts_complete": True,
             "parts": [{"path": ["info", "label"], "data": "unknown"}]}
    engine = bundle(built)
    engine.annotation["material"]["source"]["files"][0]["content"] = source
    engine.index.instructions["convert"]["metadata"]["source_span"].update(start_line=3, end_line=3)
    engine.index.instructions["create"] = {"metadata": {"source_span": {
        "file":"skill/sample.ts", "start_line":2, "end_line":2}}}
    engine.compiled = {"ir_semantics":{"create":{"output_bindings":[{"value":{"kind":"local","name":"root"}}]}}}
    engine.ops["build"] = {"position":{"instruction_id":"create"}, "spec":{"op":"build","output":"root"},
                           "record":{"outputs":[["a"]]}}
    engine.ops["nested"] = {"position":{"instruction_id":"create"}, "spec":{"op":"build","output":"child"},
                            "record":{"outputs":[["b"]]}}
    engine.index.data["b"]["content"] = built
    index = SerializationIndex(engine)
    assert index.members("send", 0, "text1")[0]["presence"] == "present"
    assert index.members("send", 0, "text2")[0]["presence"] == "unknown"
    engine.index.data["a"]["content"] = {"form":"loop_summary","variants":[
        {"content":built}, {"content":literal({"info":{}})}]}
    assert SerializationIndex(engine).members("send",0,"text1")[0]["presence"] == "unknown"
    engine.index.data["a"]["content"] = literal({"info":{}})
    assert [r["path"] for r in SerializationIndex(engine).members("send",0,"text1")] == [["info"]]


def test_required_member_type_does_not_prove_an_opaque_object_contains_that_member():
    engine = bundle({"form": "loop_summary", "variants": [
        {"content": literal({"id": "a"})}, {"content": {"form": "opaque"}}]})
    assert SerializationIndex(engine).members("send",0,"text1")[0]["presence"] == "unknown"


def test_json_update_and_append_follow_only_the_current_member_version():
    from skillflow.doe.boundaries.serialized_fields import _paths

    engine = bundle({"form": "known_parts", "parts_complete": True, "parts": [
        {"path":["id"],"data":"unknown"}, {"path":["label"],"data":"unknown"}]})
    data = engine.index.data
    data.update(base={"content":literal([])}, updated={"content":{"form":"field_updates","base":"a",
        "updates":[{"path":["label"],"data":"unknown"}]}}, joined={"content":{
            "form":"accumulated_collection","mode":"item","base":"base","added":"updated"}})
    members = list(_paths(data, "joined", {"scalars":[], "custom":[]}, {"a": {("id",),("label",)}}))
    assert {tuple(r["path"]):r["presence"] for r in members} == {
        (0,"id"):"present", (0,"label"):"unknown"}


def test_first_loop_item_preserves_only_common_encoded_fields_of_nonempty_append_chains():
    def append(base, item):
        return {"form":"accumulated_collection", "mode":"item", "base":base, "added":item}
    def variant(base, item):
        return {"content":append(base, item)}

    values = [variant("base", "good"), variant("base", "bad"), variant("a", "good")]
    engine = bundle({"form":"loop_summary", "variants":values})
    engine.annotation["material"]["source"]["files"][0]["content"] = """function f(
    list: unknown[], good: {id: string, answer: number}, bad: {id: string, error: string}) {
    list.push(good);
    list.push(bad);
    return JSON.stringify(list, null, 2);
}"""
    engine.index.instructions["convert"]["metadata"]["source_span"].update(start_line=5,end_line=5)
    engine.index.data["base"] = {"content":literal([])}
    for key, field, line in (("good","answer",3), ("bad","error",4)):
        engine.index.data[key] = {"content":{"form":"known_parts", "parts_complete":True,
            "parts":[{"path":[p],"data":"unknown"} for p in ("id", field)]}}
        engine.index.instructions[key] = {"metadata":{"source_span":{
            "file":"skill/sample.ts", "start_line":line, "end_line":line}}}
        engine.ops[key] = {"position":{"instruction_id":key}, "spec":{"op":"append","mode":"item"},
                           "record":{"inputs":[["base"],[key]], "outputs":[["a"]]}}
    def read():
        rows = SerializationIndex(engine).members("send", 0, "text1")
        return {tuple(r["path"]):r["presence"] for r in rows}

    assert read() == {(0,"id"):"present", (0,"answer"):"conditional", (0,"error"):"conditional"}
    rows = SerializationIndex(engine).members("send", 0, "text1")
    assert {tuple(r["path"]): r["member_evidence"] for r in rows} == {
        (0, "id"): {"present": ["bad", "good"]},
        (0, "answer"): {"present": ["good"], "absent": ["bad"]},
        (0, "error"): {"present": ["bad"], "absent": ["good"]}}
    values.append({"content":literal([])})
    assert read()[(0,"id")] == "conditional"
    assert all(r["member_evidence"]["missing_index"] == ["a"]
               for r in SerializationIndex(engine).members("send", 0, "text1"))
    values[-1] = variant("unknown", "good")
    assert read()[(0,"id")] == "unknown"


def test_append_versions_follow_feasible_prefix_lengths_and_respect_repeated_items():
    from skillflow.propagation.facts.members import member_versions

    def link(base, item):
        return {"form":"accumulated_collection", "mode":"item", "base":base, "added":item}
    data = {k: {"content": v} for k, v in {
        "empty": literal([]), "seed": link("empty", "first"),
        "loop": {"form": "loop_summary", "variants": [{"content": v} for v in (
            link("seed", "middle"), link("loop", "later"))]},
        "end": link("loop", "last"),
        "alias": {"form": "selection", "base": "end", "path": []},
        "opaque": {"form": "opaque"}, "unknown": link("opaque", "last"),
        "unrooted": link("unrooted", "last")}.items()}
    assert member_versions(data, "alias", 0) == ({"first"}, False)
    assert member_versions(data, "alias", 1) == ({"middle"}, False)
    assert member_versions(data, "alias", 2) == ({"last", "later"}, False)
    assert member_versions(data, "alias", 3) == ({"last", "later"}, True)
    assert member_versions(data, "seed", 1) == (set(), True)
    for unsupported in ("unknown", "unrooted"):
        assert member_versions(data, unsupported, 0) is None


def test_conditional_field_and_unresolved_member_version_do_not_merge():
    from skillflow.doe.boundaries.serialized_fields import _paths

    engine = bundle({"form":"known_parts", "parts_complete": True,
                     "parts":[{"path":["items"], "data":"list"}]})
    data = engine.index.data
    data.update(base={"content":literal([])}, yes={"content":literal({"a":1})},
                no={"content":literal({})}, maybe={"content":{"form":"known_parts",
                    "parts_complete":True, "parts":[{"path":["a"],"data":"unknown"}]}})
    data["list"] = {"content":{"form":"loop_summary", "variants":[{"content":{
        "form":"accumulated_collection","mode":"item","base":"base","added":key}}
        for key in ("yes", "no", "maybe")]}}
    row, = _paths(data, "a", {"scalars":[], "custom":[]})
    assert row["path"] == ["items", 0, "a"] and row["presence"] == "unknown"
    assert row["member_evidence"] == {"present":["yes"], "absent":["no"], "unknown":["maybe"]}


def test_json_array_tail_missing_in_a_shorter_variant_is_conditional():
    item = {"form": "loop_summary", "variants": [
        {"content": literal({"list": [None]})}, {"content": literal({"list": [None, False]})}]}
    rows = SerializationIndex(bundle(item)).members("send", 0, "text1")
    assert {tuple(x["path"]): x["presence"] for x in rows} == {
        ("list", 0): "present", ("list", 1): "unknown"}


def test_json_customization_and_missing_source_keep_only_text():
    for line in (3,7,10):
        assert SerializationIndex(bundle(literal({"id":1}),line=line)).members("send",0,"text1")==[]
    partial = bundle(literal({"id":1}))
    del partial.annotation
    assert SerializationIndex(partial).members("send",0,"text1")==[]
    failed = bundle(literal({"id":1}))
    failed.ops["json"]["case"] = {"disposition":"throw"}
    assert SerializationIndex(failed).members("send",0,"text1")==[]


def test_delivery_uses_encoder_operand_evidence_only_for_its_actual_version_and_purpose():
    from skillflow.doe.necessity.compare import NecessityIndex

    engine = bundle(literal({"id": "x", "note": "internal"}))
    engine.index.data["text1"] = {"content": literal('{"id":"x","note":"internal"}')}
    engine.index.data["text2"] = {"content": literal('{"other":2}')}
    engine.ops["send"]["record"]["op"] = "deliver"
    required = dict(status="required", property="value", path=["id"], excluded_paths=[], demand_refs=["d"])
    operand = dict(id="port", node_kind="ir_input", instruction_id="convert", input_index=0,
                   data_ids=["a", "b"], ranges=[required])
    demand = dict(derivations={"d": dict(node={"data_ids": ["a"]}, rules=["task_operand"], requirement_id="r")},
                  input_assessments=[operand, *[dict(id=k, node_kind="op_input", operation_id=k,
                                                     input_index=0, ranges=[]) for k in ("json", "send")]])

    def views(purpose):
        sink = dict(actual_payload=[dict(operation_id="send")], related_requirements=[purpose])
        return [v for v in NecessityIndex(engine, demand).ranges(sink, [], {}) if v["view"] == "json"]

    rows = views("r")
    assert [(v["path"], v.get("source_assessment_id")) for v in rows if v["status"] == "Required"] == [
        (["id"], "port")]
    assert all(v["status"] == "Unresolved" for v in views("unrelated"))
    demand["derivations"]["d"]["node"]["data_ids"] = ["b"]
    assert all(v["status"] == "Unresolved" for v in views("r"))


def test_direct_encoder_and_write_can_have_different_requirements_for_one_recipient():
    from skillflow.doe.necessity.compare import NecessityIndex

    engine = bundle(literal({"id": "x", "note": "internal"}))
    engine.index.data["text1"] = {"content": literal('{"id":"x","note":"internal"}')}
    engine.index.data["text2"] = {"content": literal('{"other":2}')}
    engine.task = SimpleNamespace(requirements=[SimpleNamespace(observation="Store the identifier.")])
    review = dict(path=["id"], remainder="independent")
    engine.realizations = {"save": dict(bindings=[]), "identifier": dict(bindings=[], reviewed=[review])}
    engine.ops["send"]["position"] = dict(instruction_id="send")
    engine.ops["send"]["record"]["op"] = "write"
    engine.purpose_ranges = {("convert", 0): [review]}
    row = dict(status="required", property="value", path=["id"], excluded_paths=[], demand_refs=["id"])
    operand = dict(id="port", node_kind="ir_input", instruction_id="convert", input_index=0,
                   data_ids=["a", "b"], ranges=[row])
    sink = dict(actual_payload=[dict(operation_id="send")], demanded_information=["act"])
    demand = dict(derivations={
        "id": dict(node={"operation_id": None, "data_ids": ["a"]}, rules=["task_operand"], requirement_id="identifier"),
        "act": dict(node={"operation_id": "send"}, rules=["task_action"], requirement_id="save")},
        sinks=[sink], input_assessments=[operand, *[dict(id=k, node_kind="op_input", operation_id=k,
                                                       input_index=0, ranges=[]) for k in ("json", "send")]])

    def necessary():
        return [r["path"] for r in NecessityIndex(engine, demand).ranges(sink, [], {})
                if r["view"] == "json" and r["status"] == "Required"]

    assert necessary() == [["id"]]
    review["path"] = ["note"]
    assert not necessary()
    review["path"] = ["id"]
    engine.ops["preview"] = engine.ops["send"]
    demand["sinks"].append(dict(actual_payload=[dict(operation_id="preview")], demanded_information=[]))
    assert not necessary()


def test_serialized_sensitivity_uses_the_actual_source_version_and_member():
    from skillflow.doe.necessity.compare import NecessityIndex

    engine = bundle(literal({"id": "x", "note": "internal"}))
    engine.index.data["text1"] = {"content": literal('{"id":"x","note":"internal"}')}
    engine.index.data["text2"] = {"content": literal('{"other":2}')}
    engine.ops["send"]["record"]["op"] = "deliver"
    index = NecessityIndex(engine, dict(derivations={}, input_assessments=[
        dict(id="s", node_kind="op_input", operation_id="send", input_index=0, ranges=[])]))
    sink = dict(actual_payload=[dict(operation_id="send")], related_requirements=[])
    reviews = [dict(id="r", operation_id="send", input_index=0, derivation_id="encoded")]
    signals = {"encoded": dict(data_id="text1", path=[], excluded_paths=[], parents=["source", "another"]),
               "source": dict(data_id="a", path=["note"], excluded_paths=[]),
               "another": dict(data_id="b", path=["id"], excluded_paths=[])}
    rows = list(index.ranges(sink, reviews, signals))
    assert [(r["data_id"], r["path"]) for r in rows if r["sensitivity_refs"] and r["view"] == "json"] == [
        ("text1", ["note"])]

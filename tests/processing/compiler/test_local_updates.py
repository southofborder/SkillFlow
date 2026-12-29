"""Local result versions are separate from effects and observable method returns."""
from copy import deepcopy

import pytest

from skillflow.cfg.construction.local_updates import infer_updates
from skillflow.processing.compiler.updates import update_transfer
from skillflow.cfg.construction.local_versions import bind_versions

FILE = "skill/sample.ts"
FILES = {FILE: """const shared: string[] = [];
function edit(input: string[], value: string, days: number) {
  const items: string[] = [];
  items.push(value);
  const count = items.push(value);
  const box: Record<string,string> = {};
  box.note = value;
  const when = new Date();
  when.setDate(when.getDate() - days);
  const stamp = when.setDate(7);
  const same = items;
  items.push(value);
  same.push(value);
  shared.push(value);
  input.push(value);
  const custom = {push(x: string) {}};
  custom.push(value);
  const local: string[] = [];
  const capture = () => { local.push(value); };
  return input.map(x => {
    return x.trim();
  });
}
function share() {
  const entries: string[] = [];
  const box = { entries };
  entries.push("x");
  return box;
}"""}


def span(first, last=None):
    return dict(file=FILE, start_line=first, end_line=last or first)


def blocks(decl, at, *args, output=None, raised=False):
    seed = dict(ref="made", opcode="value", source=span(decl), inputs=[{"literal": []}],
                outputs=["obj"], metadata={})
    meta = dict(protected_action=True, throw_output="error") if raised else {}
    update = dict(ref="edit", opcode="other", source=span(at), inputs=[{"result":"obj"}, *args],
                  outputs=([output] if output else []) + (["error"] if raised else []), metadata=meta)
    return [dict(ref="start", operations=[seed, update],
                 exit=dict(kind="return", source=span(at), values=[{"result":"obj"}]))]


@pytest.mark.parametrize("decl,line,args,operation", [
    (3, 4, [{"result":"value"}], "append"),
    (6, 7, [{"literal":"note"}, {"result":"value"}], "update_fields"),
    (6, 7, [{"result":"value"}], "update_fields"),
    (8, 9, [{"result":"days"}], "relate"),
])
def test_existing_local_value_is_reused_and_transferred(decl, line, args, operation):
    graph = blocks(decl, line, *args, output="new")
    row = graph[0]["operations"][-1]
    found = infer_updates(graph, FILES)
    assert found == {id(row): "obj"}
    bind_versions(graph, found)
    assert row["outputs"] == ["new"]
    assert graph[0]["exit"]["values"] == [{"result": "new"}]
    transfer = update_transfer(row)
    op, = transfer["segments"][0]["ops"]
    assert op["op"] == operation
    if operation == "update_fields":
        assert op["updates"] == [{"path": ["note"], "value": {"kind": "input", "index": len(args)}}]
    elif operation == "relate":
        assert [d["input_index"] for d in op["fields"][0]["depends"]] == [0,1]
    else:
        assert op["mode"] == "item"


@pytest.mark.parametrize("decl,line", [(3,5), (8,10), (3,12), (11,13), (1,14), (2,15), (16,17), (18,19), (25,27)])
def test_other_results_aliases_and_nonlocal_state_are_not_rebound(decl,line):
    graph = blocks(decl, line, {"result":"value"})
    original = deepcopy(graph)
    assert not infer_updates(graph, FILES)
    assert graph == original


def test_member_must_match_assignment_and_explicit_chain_stays_intact():
    assert not infer_updates(blocks(6,7,{"literal":"other"},{"result":"value"}), FILES)
    complete = blocks(6, 7, {"result":"value"}, output="new")
    complete[0]["exit"]["values"] = [{"result":"new"}]
    assert not infer_updates(complete, FILES)


@pytest.mark.parametrize("decl,line", [(8, 9), (6, 7), (3, 4)])
def test_computing_an_argument_does_not_replace_its_receiver(decl, line):
    graph = blocks(decl, line, {"result":"param"})
    ops = graph[0]["operations"]
    edit = ops[-1]
    argument = deepcopy(edit)
    argument.update(ref="rhs", outputs=["param"], inputs=[{"result":"obj"}, {"result":"amount"}])
    ops.insert(-1, argument)
    updates = infer_updates(graph, FILES)
    assert updates == {id(edit): "obj"}
    bind_versions(graph, updates)
    assert edit["inputs"] == [{"result":"obj"}, {"result":"param"}]
    assert graph[0]["exit"]["values"] == [{"result":edit["outputs"][0]}]
    assert "local_update" not in argument["metadata"]
    if line == 9:
        op, = update_transfer(argument)["segments"][0]["ops"]
        assert op["op"] == "relate"


def test_returned_count_is_not_the_value_committed_on_success():
    graph = blocks(3,4,{"result":"value"},raised=True)
    bind_versions(graph, infer_updates(graph, FILES))
    row = graph[0]["operations"][-1]
    row["outputs"] = [dict(semantic_name=k) for k in row["outputs"]]
    group, = update_transfer(row)["segments"]
    assert group["outcome"] == {"return_index":0, "exception_index":1}
    success, failure = group["cases"]
    assert success["segments"][0]["ops"][0]["op"] == "append"
    assert "yield" in success and "yield" not in failure and not failure.get("segments")


def test_map_collector_needs_an_explicit_iteration_of_the_typed_map():
    graph = blocks(20,20,{"result":"trimmed"})
    row = graph[0]["operations"][-1]
    row["source"] = span(20,22)
    assert not infer_updates(graph, FILES)
    graph.append(dict(ref="head",operations=[],exit=dict(kind="branch",source=span(20))))
    assert infer_updates(graph, FILES) == {id(row): "obj"}
    assert row["metadata"]["local_update"] == {"op":"append"}

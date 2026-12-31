"""A faster lookup must preserve coordinates, control evidence and field scope."""
from collections import deque
from types import SimpleNamespace

import pytest

from skillflow.propagation.backward.solver import DemandEngine, need
from skillflow.propagation.backward.assessments import _input_limits
from skillflow.propagation.backward.contracts import field_limit
from skillflow.propagation.facts.index import _Index
from skillflow.propagation.backward.unavailable_actions import UnavailableDependencies


def test_node_coordinates_separate_slots_and_operations_and_keep_first_match():
    engine = DemandEngine.__new__(DemandEngine)
    engine.nodes, engine._node_at = {}, {}
    example = engine.node("ir_input", ir="use", slot=0)
    operand = engine.node("op_input", ir="use", op="call", slot=0)
    result = engine.node("op_output", ir="use", op="call")
    first = engine.node("element", ir="use", event=0)
    engine.node("element", ir="use", event=1)
    assert engine.node_at("ir_input", "use", slot=0) == example
    assert engine.node_at("op_input", "use", "call", 0) == operand
    assert engine.node_at("op_output", "use", "call") == result
    assert engine.node_at("element", "use") == first
    assert engine.node_at("ir_input", "use", slot=1) is None
    assert engine.node_at("op_input", "use", "second_call", 0) is None


def test_controls_follow_reachable_successors_once_across_join_and_back_edge():
    engine = DemandEngine.__new__(DemandEngine)
    successors = {"start": ["left", "right"], "left": ["join"], "right": ["join"],
                  "join": ["left", "end"], "end": [], "other": []}
    engine.index = SimpleNamespace(
        successors=successors, coverage={},
        cfg={"blocks": {b: {"instructions": [{"id": b}]} for b in successors}},
        reachable={"left": {"left", "join", "end"}, "right": {"right", "join", "left", "end"},
                   "join": {"join", "left", "end"}, "end": {"end"}},
    )
    expression = {"op": "ref", "value": {"kind": "input", "index": 0}}
    engine.expressions = {("start", ("condition",)): expression, ("start", ("events", 0)): {"op": "literal"}}
    branch = {"position": {"instruction_id": "join"}, "spec": {"op": "branch"}}
    engine.ops = {"branch": branch}
    sources = engine._index_controls()
    for target in successors:
        expected = [block for block, children in successors.items() if len(children) > 1
                    and any(target in engine.index.reachable[child] for child in children)]
        assert [control["id"] for control, _, _ in sources.get(target, ())] == expected
    assert sources["end"][0][1] == [expression]
    assert sources["end"][1][2] == [branch]


def test_control_index_reuses_only_the_same_component_and_seed_and_keeps_all_parents():
    engine = DemandEngine.__new__(DemandEngine)
    engine.nodes, engine._node_at, engine.queue, engine.path_budget = {}, {}, deque(), 1
    engine._control_demands = {}
    engine.unavailable_actions = {"one": True}
    loop = frozenset(("body", "next", "other"))
    engine.index = SimpleNamespace(ir_block={"x": "body", "y": "next", "z": "other"},
                                   reachable={"body": loop, "next": loop, "other": frozenset(("other",))})
    engine.derivations = {key: {"seed_goal_id": seed, "conservative": retained}
                          for key, seed, retained in [('a','one',False), ('b','one',False),
                                                       ('c','one',True), ('d','two',False)]}
    visits = []
    def emit(block, req, parent, conservative):
        visits.append((block, parent))
        engine.emit(engine.node("ir_input", ir=block, slot=0), need(), req,
                    "typed_control_operand", parent, conservative)
    engine._emit_controls = emit
    for ir, parent in [('x','a'), ('y','b'), ('y','b'), ('x','c'), ('x','d'), ('z','a')]:
        engine._controls(ir, "req", parent)
    engine._link_controls()
    assert visits == [('body','a'), ('body','c'), ('body','d'), ('other','a')]
    assert [engine.derivations[k]["parents"] for k, *_ in engine.queue] == [
        ['a','b'], ['c'], ['d'], ['a']]


def test_cyclic_controls_keep_all_evidence_paths_without_repeating_transitive_links():
    engine = DemandEngine.__new__(DemandEngine)
    engine._control_demands, engine.unavailable_actions = {}, {}
    engine.index = SimpleNamespace(ir_block={"x": "x", "y": "y"},
        reachable=dict.fromkeys(("x", "y"), frozenset(("x", "y"))))
    controls = [f"c{i}" for i in range(30)]
    engine.derivations = {k: {"seed_goal_id": None, "conservative": True, "parents": []}
                          for k in ["entry", *controls, "late"]}

    def emit(block, req, parent, conservative):
        engine._collect_controls.update(controls)

    engine._emit_controls = emit
    def link(order):
        for row in engine.derivations.values():
            row["parents"] = []
        for i, key in enumerate(order):
            engine._controls("x" if i % 2 else "y", "r", key)
        engine._link_controls()
        return [row["parents"] for row in engine.derivations.values()]

    assert link(engine.derivations) == link(reversed(engine.derivations))

    from skillflow.propagation.backward.index import seed_projection
    _, paths = seed_projection((k, k, v["parents"]) for k, v in engine.derivations.items())
    assert all(path == {*controls, source} for source, path in paths.items())
    assert sum(len(row["parents"]) for row in engine.derivations.values()) <= 3 * len(controls)


@pytest.mark.parametrize("op", [
    {"op": "exclude_parts", "paths": [["state", "seen"], ["aux"]]},
    {"op": "update_fields", "updates": [{"path": ["state", "seen"]}, {"path": ["aux"]}]},
])
def test_loop_base_range_stops_growing_when_a_field_is_overwritten_again(op):
    engine = DemandEngine.__new__(DemandEngine)
    engine.nodes = {"n": {"kind": "op_output", "operation_id": "u", "instruction_id": "body"}}
    engine.ops = {"u": {"spec": op, "scope": None, "raw_op": (), "segment": 0,
                         "position": {"instruction_id": "body"}}}
    engine.compiled = {"locations": {}}
    engine.expressions, engine.call_signatures = {}, {}
    engine.observers = {("body", None, 0): []}
    engine._controls = lambda *_: None

    def step(wanted):
        slots = {}
        engine.input = lambda _, slot, n, *args: slots.setdefault(slot, n)
        engine.step("root", "n", wanted, "r", False, None)
        return slots

    first = step(need())
    assert set(first) == ({0} if op["op"] == "exclude_parts" else {0, 1, 2})
    remainder = need(excluded=[["state", "seen"], ["aux"]])
    assert first[0] == remainder
    assert step(remainder) == {0: remainder}
    assert step(need(path=["state", "other"])) == {0: need(path=["state", "other"])}


def test_multiple_control_paths_record_unique_sorted_parents_without_requeue():
    engine = DemandEngine.__new__(DemandEngine)
    engine.unavailable_actions = {}
    engine.nodes, engine._node_at, engine.queue, engine.path_budget = {}, {}, deque(), 1
    node = engine.node("ir_input", ir="use", slot=0)
    engine.derivations = {p: {"seed_goal_id": "goal"} for p in ("a", "b", "c")}
    for parent, rule in (("c", "z"), ("a", "x"), ("b", "z"), ("c", "z")):
        engine.emit(node, need(), "preserve", rule, parent)
    assert len(engine.queue) == 1
    row = engine.derivations[engine.queue[0][0]]
    assert row["parents"] == ["a", "b", "c"]
    assert row["rules"] == ["x", "z"]


@pytest.mark.parametrize("review", [None, {"review_status": "compiled_fields"}])
def test_singleton_input_scopes_match_diagnostic_policy(review):
    examples = [{}, {"operation_id": "missing"}, {"instruction_id": "a"},
                {"instruction_id": "a", "affected_instruction_ids": ["b", "c"]},
                {"instruction_id": "a", "affected_instruction_ids": []},
                {"affected_instruction_ids": ["a", "a"]}, {"blocking": False},
                {"code": "input_contract_unavailable", "instruction_id": "b"}]
    diagnostics = {i: {"id": i, "blocking": True, "code": "gap", **d}
                   for i, d in enumerate(examples)}
    engine = SimpleNamespace(diagnostics=diagnostics, contracts=SimpleNamespace(receipt=review))
    by_ir, shared = _input_limits(engine)
    for ir in ("a", "b", "c", "d"):
        expected = {k for k, d in diagnostics.items() if d["blocking"]
                    and not d["code"].startswith("input_contract_") and field_limit(review, d, {ir})}
        assert by_ir[ir] | shared == expected


def test_unavailable_writer_candidates_include_loop_body_and_ignore_deletes():
    write = {"op": "write", "mode": "replace"}
    events = {"regular": {"atomic_ops": [write]}, "delete": {"atomic_ops": [{**write, "mode": "delete"}]},
              "loop": {"body": [{"atomic_ops": [{"op": "select_part"}]}, {"atomic_ops": [write]}]}}
    engine = SimpleNamespace(index=SimpleNamespace(instructions=[*events, "unmodeled"], diagnostics=[]),
                             annotation={"mapping": {"events": []}},
                             compiled={"ir_semantics": {ir: {"events": [e]} for ir, e in events.items()}})
    assert UnavailableDependencies(engine)._writers == ["regular", "loop"]


def test_projection_revisits_no_shared_ancestor_and_accepts_new_evidence():
    from skillflow.doe.boundaries.comparison import SensitivityEngine
    class Rows(dict):
        visits = 0
        def __getitem__(self, key):
            self.visits += 1
            return super().__getitem__(key)
    rows = Rows(root=dict(data_id="family", rules=[], parents=["other", 23]),
                other=dict(data_id="sibling", rules=["explicit_declaration"], parents=[]))
    for i in range(24):
        start = 2 * (i // 2 - 1)
        rows[i] = dict(data_id=i, rules=[], parents=[start, start+1] if i >= 2 else ["root"])
    engine = SensitivityEngine.__new__(SensitivityEngine)
    engine.rows, engine.family_sources = rows, {"family": {"sibling", "requested"}}
    assert not engine._projection_supported("family", "root")
    assert rows.visits <= 3 * len(rows)
    # The contributing sibling already owns the signal. Only an independent
    # ancestor can justify projecting the merged value back into the family.
    rows[0]["rules"].append("explicit_declaration")
    assert engine._projection_supported("family", "root")

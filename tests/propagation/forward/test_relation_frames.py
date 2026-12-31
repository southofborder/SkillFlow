"""Equivalence checks for incremental propagation over cyclic edges."""


import pytest

from skillflow.propagation.facts.models import FlowLocation
from skillflow.propagation.forward.solver import _loses_support, _row_key, _Snapshots
from tests.propagation.forward.test_projected_states import ir, spec, ref as input_ref


def _guard_fixture():
    """An iterator guard with two feasible continuations after refinement."""
    guard = dict(ir("ir_guard", ["items"]), opcode="dispatch")
    cfg = {"blocks": {"head": {"instructions": [guard]}}}
    plan = spec([dict(op="branch", input=input_ref(), predicate="has_member",
                      true_target="body", false_target="exit")])
    return cfg, {"locations": {}, "ir_semantics": {"ir_guard": plan.model_dump(mode="json")}}


def test_shared_state_atoms_still_distinguish_assignments():
    a, b = [FlowLocation(kind="result", name=k) for k in ("a", "b")]
    first = {a: frozenset(["x"]), b: frozenset(["left"])}
    second = {a: first[a], b: frozenset(["right"])}
    materialize = _Snapshots()
    x, y = materialize(first), materialize(second)
    assert x is materialize(dict(reversed(list(first.items()))))
    assert x is not y
    assert x.bindings[0] is y.bindings[0]


def test_control_rebuild_needs_a_single_witness_for_both_columns():
    def states(*pairs):
        result = {}
        for a, b in pairs:
            row = {FlowLocation(kind="result", name=k): frozenset(v) for k, v in zip(("a", "b"), (a, b))}
            result[_row_key(row)] = row
        return result

    old = states(("a", "1"))
    assert not _loses_support(old, old.keys(), states(("ab", "12")))
    assert _loses_support(old, old.keys(), states(("a", "2"), ("b", "1")))


def test_carried_control_uses_latest_choice_and_preserves_enclosing_coordinate():
    from skillflow.propagation.data import DataRegistry, Origin, OpaqueContent
    from skillflow.propagation.forward.loop_domain import LoopFactRegistry

    registry = LoopFactRegistry(DataRegistry("predecessors"), {})
    registry.region_blocks["head"] = {"head", "inner"}
    binding = {"predecessor:outer": "caller", "predecessor:inner": "b", "incoming:predecessor:inner": "a"}
    identity = registry.family("loop", ["step"], [], OpaqueContent(), Origin(at="step"), bindings=binding).id
    rebased = registry.carried_bindings(identity, region="head")
    assert rebased == {"predecessor:outer": "caller", "incoming:predecessor:inner": "b"}
    assert registry.carried_bindings(identity)["incoming:predecessor:inner"] == "b"
    assert registry.bindings(identity) == binding


def test_transfer_reuse_observes_indirect_refinements():
    from skillflow.propagation.data import DataRegistry, LiteralContent, Origin, SelectionContent
    from skillflow.propagation.forward.loop_domain import LoopFactRegistry
    from skillflow.propagation.forward.transfers import Transfers
    from skillflow.propagation.forward.interpreter import TransferInterpreter

    cfg, spec = _guard_fixture()
    branch = spec["ir_semantics"]["ir_guard"]["events"][0]["atomic_ops"][0]
    branch.update(
        predicate="selector",
        selector={"tests": [{"kind": "equals", "value": True}], "path": [], "outcome": 0},
    )
    registry = LoopFactRegistry(DataRegistry("observe-contents"), {}).enable_computation()

    def add(value):
        return registry.family_id("iterator", ["test"], [], LiteralContent(value=value), Origin(at="test"))

    base = add(False)
    alias = registry.family_id(
        "iterator",
        ["alias"],
        [base],
        SelectionContent(base=base, path=[]),
        Origin(at="alias", inputs=[base]),
    )
    interpreter = TransferInterpreter(cfg, spec, registry)
    interpreter.current_block = "head"
    transfer = Transfers(interpreter)
    row = {FlowLocation(kind="result", name="items"): frozenset([alias])}
    ir = cfg["blocks"]["head"]["instructions"][-1]

    def run():
        with registry.observe_reads() as observed:
            record, *_ = transfer.evaluate(ir, interpreter.specs[ir["id"]], _Snapshots(), row, set(row))
        assert ("data", base) in observed
        return set(record.events[0].atomic_ops[0].branch_targets)

    assert run() == run() == {"exit"}
    assert add(True) == base
    assert run() == {"exit", "body"}
    assert (transfer.misses, transfer.hits) == (2, 1)


@pytest.mark.parametrize("early", [True, False])
def test_expression_estimates_are_independent_of_arrival_order(early):
    from skillflow.propagation.data import (
        DataRegistry, DataPart, KnownPartsContent, Origin, OpaqueContent, SelectionContent,
    )
    from skillflow.propagation.forward.expressions import evaluate_compute
    from skillflow.propagation.forward.interpreter import TransferInterpreter
    from skillflow.propagation.forward.loop_domain import LoopFactRegistry

    reg = LoopFactRegistry(DataRegistry("refinement"), {}).enable_computation()
    engine = TransferInterpreter(*_guard_fixture(), reg)
    scalar = reg.family_id("loop", ["v"], [], OpaqueContent(), Origin(at="v"))

    def shape(site, field):
        obj = KnownPartsContent(parts=[DataPart(path=[field], data=scalar)], parts_complete=True)
        return reg.family_id("loop", [site], [scalar], obj, Origin(at=site, inputs=[scalar]))

    base = shape("mixed", "x")
    fixed = shape("fixed", "x")
    alias = reg.family_id("loop", ["alias"], [base], SelectionContent(base=base, path=[]),
                          Origin(at="alias", inputs=[base]))
    expr = {"op": "present", "arg": {"op": "field", "arg": {"op": "ref", "value": input_ref()}, "path": ["x"]}}

    def compute(arg):
        content = evaluate_compute(expr, reg, [input_ref()], [arg])
        return engine._result(["test", 0, 0], [arg], content, expression=True)

    result = compute(fixed)
    if early:
        assert compute(alias) == result
        assert all(v.content.value is True for v in reg.get(result).content.variants)
    assert shape("mixed", "y") == base
    if early:
        reg.max_facts = reg._fact_count
        with pytest.raises(RuntimeError), reg._transaction():
            assert compute(alias) == result
            raise RuntimeError("rollback")
        assert all(v.content.value is True for v in reg.get(result).content.variants)
    assert compute(alias) == result
    revision = reg.fact_revision
    assert compute(alias) == result and revision == reg.fact_revision
    variants = reg.get(result).content.variants
    assert len(variants) == 2
    assert {(tuple(v.inputs), v.content.form) for v in variants} == {((alias,), "opaque"), ((fixed,), "literal")}


@pytest.mark.parametrize("field", ["payload", "other"])
def test_member_presence_observes_version_changes_without_requiring_its_value(field):
    from skillflow.propagation.data import (
        DataRegistry,
        DataPart,
        KnownPartsContent,
        Origin,
        OpaqueContent,
        SelectionContent,
    )
    from skillflow.propagation.forward.loop_domain import LoopFactRegistry
    from skillflow.propagation.forward.expressions import evaluate_compute
    from skillflow.propagation.forward.selectors import selector_outcomes

    reg = LoopFactRegistry(DataRegistry("presence"), {}).enable_computation()
    value = reg.family_id("loop", ["v"], [], OpaqueContent(), Origin(at="value"))

    def assign(name):
        obj = KnownPartsContent(parts=[DataPart(path=[name], data=value)], parts_complete=True)
        return reg.family_id("loop", ["m"], [value], obj, Origin(at="member", inputs=[value]))

    merged = assign("payload")
    alias = reg.family_id(
        "loop",
        ["copy"],
        [merged],
        SelectionContent(base=merged, path=[]),
        Origin(at="copy", inputs=[merged]),
    )
    selector = {"path": [field], "tests": [{"kind": "missing"}]}
    expr = {
        "op": "present",
        "arg": {"op": "field", "arg": {"op": "ref", "value": input_ref()}, "path": [field]},
    }
    with reg.observe_reads() as observed:
        assert evaluate_compute(expr, reg, [input_ref()], [alias]).value is (field == "payload")
        assert selector_outcomes(reg, alias, selector) == {int(field == "payload")}
    assert ("data", merged) in observed
    assert assign("other") == merged
    assert not reg.reuse_reads(observed)
    assert evaluate_compute(expr, reg, [input_ref()], [alias]).form == "opaque"
    assert selector_outcomes(reg, alias, selector) == {0, 1}


@pytest.mark.parametrize("store", [False, True])
def test_accumulated_history_outlives_an_items_branch_but_not_the_enclosing_owner(store):
    from skillflow.propagation.data import DataRegistry, OpaqueContent, Origin
    from skillflow.propagation.forward.loop_domain import LoopFactRegistry
    from skillflow.propagation.forward.interpreter import TransferInterpreter

    cfg, spec = _guard_fixture()
    registry = LoopFactRegistry(DataRegistry("across-items"), {}).enable_computation()
    registry.regions["ir_guard"] = "head"
    registry.region_blocks["head"] = {"head", "inner"}
    engine = TransferInterpreter(cfg, spec, registry)
    engine.current_block = "head"

    def member(owner, choice):
        return registry.family_id(
            "loop",
            [owner, choice],
            [],
            OpaqueContent(),
            Origin(at="item"),
            bindings={"predecessor:owner": owner, "predecessor:inner": choice},
        )

    first = member("file-a", "one")
    second = member("file-a", "two")
    other = member("file-b", "one")
    root = registry.family_id("loop", ["empty"], [], OpaqueContent(), Origin(at="empty"))
    target = FlowLocation(kind="storage", name="file") if store else None
    history = engine._append_result(["ir_guard", 0, 0], [root, first], OpaqueContent(), target=target)
    assert registry.bindings(history) == {"predecessor:owner": "file-a"}
    assert registry.bindings(first)["predecessor:inner"] == "one"
    assert set(map(tuple, engine._tuples([[history], [second, other]]))) == {(history, second)}
    assert not list(engine._tuples([[first], [second]]))

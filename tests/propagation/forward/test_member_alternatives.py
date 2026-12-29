from skillflow.propagation.data import DataRegistry
from skillflow.propagation.forward.interpreter import TransferInterpreter


def local(n):
    return dict(kind="local", name=n)


def variants(first, second, value):
    class Bound(DataRegistry):
        def bindings(self, n):
            return correlations[n]

    reg = Bound("object-test")
    engine = TransferInterpreter(
        {"blocks": {}}, {"ir_semantics": {}, "locations": {}, "expressions": []}, reg
    )
    correlations = {}
    names = {}
    for name, vs in [("condition", first), ("second", second), ("value", value)]:
        ids = []
        for ix, (branch, item) in enumerate(vs):
            identity = engine.literal(item, [name, ix])
            correlations[identity] = {"choice": branch} if branch else {}
            ids.append(identity)
        names[name] = frozenset(ids)
    parts = [dict(path=["a"], when=local("condition"), value=local("value"))]
    if second:
        parts.append(dict(path=["b"], when=local("second"), value=dict(kind="literal", value=7)))
    op = dict(op="build", container="object", parts=parts)
    seen = engine._build_candidates({"id": "example"}, op, {}, names, ["example", 0, 0])[-1]
    return sorted(
        (tuple(p[0] for p in shape), tuple(reg.get(n).content.value for n in ids)) for ids, _, shape in seen
    )


def test_selection_carries_its_predecessor():
    assert variants([("left", True), ("right", False)], [], [("left", 2), ("right", 4)]) == [
        ((), (False,)),
        (("a",), (True, 2)),
    ]


def test_condition_not_applied_to_independent_member():
    assert len(variants([("left", True), ("right", False)], [], [(None, 2), (None, 4)])) == 3


def test_omitted_fields_still_have_correlated_guards():
    assert variants([("left", False)], [("right", False)], []) == []


def test_each_collects_alternatives_without_choosing_both():
    from types import SimpleNamespace
    from skillflow.propagation.data import LiteralContent, Origin
    from skillflow.propagation.forward.loop_domain import LoopFactRegistry

    raw = DataRegistry("mapped-choices")
    seq = raw.register_source("rows", acquired_from="fixture", content=LiteralContent(value=["one"])).id
    reg = LoopFactRegistry(raw, {})
    engine = TransferInterpreter(
        {"blocks": {}}, {"locations": {}, "ir_semantics": {}, "expressions": []}, reg
    )

    def candidate(side):
        return reg.family_id(
            "test", ["pick"], [], LiteralContent(value=side), Origin(at="pick"), bindings={"choice": side}
        )

    ys = frozenset([candidate("yes"), candidate("no")])
    event = SimpleNamespace(
        collection=local("source"),
        item="x",
        output="result",
        yield_value=local("y"),
        body=[],
        completion_groups=[],
        requires_completion=[],
    )
    engine._arrangements = lambda i, b, s, l, **kw: [(s, dict(l, y=ys), {}, [], None)]
    values = {"source": frozenset([seq])}
    record, _ = engine._for_each({"id": "map"}, 0, event, {}, values, uncertain=False)
    (output,) = record.outputs
    (member,) = reg.get(output).content.variants[0].content.members
    assert set(member.values) == ys
    assert reg.bindings(output) == reg.bindings(seq)
    assert len({reg.bindings(y)["choice"] for y in member.values}) == 2

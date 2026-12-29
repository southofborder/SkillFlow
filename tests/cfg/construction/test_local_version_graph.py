"""Version joins are ordinary predecessor transfers, even on error paths."""
from skillflow.cfg.construction.local_versions import bind_versions


def action(name, *inputs, outputs=(), error=None):
    return dict(ref=name, opcode="other", inputs=[dict(result=v) for v in inputs],
                outputs=list(outputs), metadata={"throw_output": error} if error else {}, source={})


def block(label, actions=(), targets=(), **end):
    if targets:
        end = dict(kind="branch", arms=[{"target": s} for s in targets])
    return dict(ref=label, operations=list(actions), exit=dict(source={}, **end))


def test_only_the_failed_update_is_discarded_and_merge_uses_the_given_predecessor():
    init = action("init", outputs=["base"])
    good = action("good", "base")
    may = action("maybe", "base", outputs=["problem"], error="problem")
    merge = action("pick", "base", "base", outputs=["answer"])
    merge["metadata"]["transfer_predecessors"] = ["catch", "ok"]
    graph = [
        block("start", [init, good, may], kind="outcome_dispatch", producer="maybe",
              on_return="ok", on_throw="catch"),
        block("ok", kind="jump", target="done"),
        block("catch", kind="jump", target="done"),
        block("done", [merge], kind="return", values=[dict(result="answer")]),
    ]
    bind_versions(graph, {id(good):"base", id(may):"base"})
    assert may["inputs"] == [dict(result=good["outputs"][0])]
    assert merge["inputs"] == [dict(result=x["outputs"][0]) for x in (good, may)]
    assert may["outputs"][1] == "problem"
    assert graph[-1]["operations"] == [merge]


def test_diamond_inside_unchanged_loop_does_not_introduce_a_value():
    init = action("init", outputs=["base"])
    edit = action("edit", "base")
    read = action("read", "base")
    graph = [
        block("start", [init, edit], kind="jump", target="loop"),
        block("join", [read], kind="jump", target="loop"),
        block("loop", targets=["split", "done"]),
        block("split", targets=["left", "right"]),
        block("left", kind="jump", target="join"),
        block("right", kind="jump", target="join"),
        block("done", kind="return", values=[dict(result="base")]),
    ]
    bind_versions(graph, {id(edit): "base"})
    assert read["inputs"] == graph[-1]["exit"]["values"] == [dict(result=edit["outputs"][0])]
    assert sum(len(b["operations"]) for b in graph) == 3

"""A shared catch must bind each error to its producer after straight-line actions split."""
import pytest

from skillflow.cfg.construction.exceptions import complete_failure_routes
from skillflow.processing.compiler.controls import program_processing_controls
from skillflow.cfg.construction.facts import assemble_graph_facts


@pytest.mark.parametrize("order", [("open", "decode", "publish"), ("decode", "open", "publish")])
def test_catch_slots_follow_producer_in_any_input_order(order):
    path = "skill/steps.md"
    files = {path: "Open, decode and publish the document. Return the result or the error of the failed step."}
    actions = [
        {"label": "work"},
        {"ref": "open", "inputs": [{"literal": "document"}], "outputs": ["raw"]},
        {"ref": "decode", "inputs": ["raw"], "outputs": ["text"]},
        {"ref": "publish", "inputs": ["text"], "outputs": ["receipt"]},
        {"return": ["receipt"]},
        {"label": "failed"},
        {"ref": "caught", "outputs": ["problem"],
         "inputs": [{"from": "work", "result": step + "Error"} for step in order]},
        {"return": ["problem"]},
    ]
    for row in actions[1:4]:
        row.update(on_throw="failed", error=row["ref"] + "Error")
    facts = dict(entry="work", instructions=[dict(row, source=[path, 1]) for row in actions])
    assembly = assemble_graph_facts(facts, files=files, require_local_definitions=True, defer_calls=True)
    assert assembly.cfg, assembly.gaps
    blocks = assembly.cfg["blocks"]
    owners = {port["identifier"]: b for b, block in blocks.items()
              for op in block["instructions"] for port in op["outputs"]}
    merge, = [op for block in blocks.values() for op in block["instructions"]
              if op["metadata"].get("transfer_predecessors")]
    controls = program_processing_controls(assembly.cfg, files)
    incoming = controls[merge["id"]]["segments"][0]["ops"][0]["incoming"]
    assert len(incoming) == 3
    for item in incoming:
        slot = item["value"]["index"]
        assert item["predecessor"] == owners[merge["inputs"][slot]["identifier"]]


def test_existing_dispatch_moves_only_its_own_error_and_normal_continuation():
    source = {"file": "skill/steps.md", "start_line": 1, "end_line": 1}
    def action(name, **metadata):
        return dict(ref=name, opcode="value", inputs=[], outputs=[name, name + "Error"],
                    source=source, metadata=dict(throw_output=name + "Error", **metadata))

    def join(name, values):
        return dict(ref=name, operations=[dict(ref="pick", inputs=[{"result": v} for v in values],
                    outputs=["selected"], opcode="value", source=source,
                    metadata=dict(transfer_predecessors=["work"] * len(values)))],
                    exit=dict(kind="return", values=[], source=source))

    work = dict(ref="work", operations=[action("load", on_throw="failed"), action("parse")],
                exit=dict(kind="outcome_dispatch", producer="parse", on_return="ok", on_throw="failed", source=source))
    failed = join("failed", ["loadError", "parseError"])
    ok = join("ok", ["load"])  # This earlier value is inherited along the normal edge.
    facts = dict(entry="work", blocks=[work, failed, ok])
    complete_failure_routes(facts, {"skill/steps.md": "Load, then parse. Keep the original on success."})
    tail = work["exit"]["on_return"]
    assert tail != "work"
    assert failed["operations"][0]["metadata"]["transfer_predecessors"] == ["work", tail]
    assert ok["operations"][0]["metadata"]["transfer_predecessors"] == [tail]

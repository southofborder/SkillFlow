"""Input edits are occurrence-specific, simultaneous and confined to the effective CFG."""
from copy import deepcopy

import pytest

from skillflow.cfg.input_removal import remove_inputs
from skillflow.cfg.validation import checked_cfg


def result(name):
    return {"type": "result", "identifier": name}


def literal(value):
    return {"type": "literal", "literal_value": value}


def operation(name, opcode, inputs, outputs=(), **metadata):
    return {"id": name, "opcode": opcode, "inputs": inputs, "outputs": [result(x) for x in outputs],
            "metadata": metadata, "draft_instruction_id": "/ops/" + name}


def graph(*ops):
    return {"entry_block_id": "entry", "edges": [], "blocks": {
        "entry": {"block_id": "entry", "block_name": "entry", "instructions": [
            *ops, operation("ir_return", "return", [result("answer")])]}}}


def instructions(cfg):
    return {op["id"]: op for block in cfg["blocks"].values() for op in block["instructions"]}


def test_append_write_and_default_omissions_preserve_output_and_other_call_coordinates():
    source = {"file": "index.ts", "start_line": 309, "end_line": 309}
    action = {"ref": "push", "source": source, "kind": "value", "role": "value"}
    initial = operation("ir_seed", "value", [], ["array", "url", "notification", "path", "text", "range"])
    push = operation("ir_232", "value", [result("array"), result("url"), result("notification")],
                     ["normal", "error", "appended"], collection_operation="append", accumulator_index=2,
                     source_actions=[action], script_content="results.push({url, ...result});")
    write = operation("ir_310", "write", [result("path"), result("text"), literal("utf-8")])
    call = operation("ir_452", "call", [literal("query"), literal(["query"]), result("range"), literal(100)],
                     ["answer"])
    pages = operation("ir_456", "call", [literal("query"), literal(["page"]), result("range"), literal(100)],
                      ["pages"], activation_source="/ops/ir_452")
    countries = operation("ir_464", "call", [literal("query"), literal(["country"]), result("range"), literal(50)],
                          ["countries"], activation_source="/ops/ir_452")
    cfg = graph(initial, push, write, call, pages, countries)
    before = deepcopy(cfg)
    effective = remove_inputs(cfg, {("ir_232", 1), ("ir_310", 2), ("ir_452", 1)})
    assert checked_cfg(effective) == effective and cfg == before
    ops = instructions(effective)
    assert ops["ir_232"] == {**push, "inputs": [result("array"), result("notification")]}
    assert ops["ir_310"] == {**write, "inputs": [result("path"), result("text")]}
    assert ops["ir_452"] == {**call, "inputs": [literal("query"), result("range"), literal(100)]}
    for untouched in [pages, countries]:
        assert ops[untouched["id"]] == {**untouched, "metadata": {}}
    assert ops["ir_return"] == instructions(cfg)["ir_return"]


def test_matching_template_edits_use_original_positions_even_when_values_repeat():
    values = [literal(False), literal(0), literal(None), literal(False), literal(0)]
    cfg = graph(operation("ir_a", "call", values, ["answer"]),
                operation("ir_b", "call", values, ["b"], activation_source="/ops/ir_a"),
                operation("ir_c", "call", values, ["c"], activation_source="/ops/ir_a"))
    changed = instructions(remove_inputs(cfg, {("ir_a", 0), ("ir_a", 4), ("ir_b", 0), ("ir_b", 4),
                                               ("ir_c", 1), ("ir_c", 4)}))
    assert [x["literal_value"] for x in changed["ir_a"]["inputs"]] == [0, None, False]
    assert type(changed["ir_a"]["inputs"][0]["literal_value"]) is int
    assert changed["ir_c"]["inputs"][0]["literal_value"] is False
    assert changed["ir_b"]["metadata"]["activation_source"] == "/ops/ir_a"
    assert "activation_source" not in changed["ir_c"]["metadata"]


def test_context_metadata_retains_original_output_indices_and_compacts_surviving_inputs():
    ports = [{"type": "context_key", "identifier": k} for k in ("first", "middle", "last")]
    read = operation("ir_read", "receive", ports, ["unused", "middle", "answer"], optional_context_inputs=[1, 2],
                     python_argument_defaults=[{"input_index": 2, "output_index": 2, "value": False}],
                     python_argument_snapshot={"input_index": 1, "output_index": 1, "parameter": "middle"})
    cfg = graph(read)
    cfg["blocks"]["entry"]["data_source_kind"] = "context"
    cfg["declared_context_keys"] = ["first", "middle", "last"]
    meta = instructions(remove_inputs(cfg, {("ir_read", 0)}))["ir_read"]["metadata"]
    assert meta["optional_context_inputs"] == [0, 1]
    assert meta["python_argument_defaults"] == [{"input_index": 1, "output_index": 2, "value": False}]
    assert meta["python_argument_snapshot"] == {"input_index": 0, "output_index": 1, "parameter": "middle"}
    with pytest.raises(ValueError, match="python_argument_snapshot"):
        remove_inputs(cfg, {("ir_read", 1)})


def test_an_ordinary_call_can_lose_its_only_argument_but_a_projection_needs_its_source():
    cfg = graph(operation("ir_a", "call", [literal(1)], ["answer"]))
    assert instructions(remove_inputs(cfg, {("ir_a", 0)}))["ir_a"]["inputs"] == []
    projection = operation("ir_project", "value", [result("tuple")], ["answer"],
                           source_actions=[{"kind": "call_result_projection"}])
    cfg = graph(operation("ir_fetch", "call", [], ["tuple"]), projection)
    with pytest.raises(ValueError, match="projected call result"):
        remove_inputs(cfg, {("ir_project", 0)})


def test_noop_returns_a_checked_independent_copy_and_omission_cannot_hide_a_bad_reference():
    cfg = graph(operation("ir_a", "value", [literal({"nested": True})], ["answer"]))
    untouched = remove_inputs(cfg, set())
    assert untouched == cfg
    instructions(untouched)["ir_a"]["inputs"][0]["literal_value"]["nested"] = False
    assert instructions(cfg)["ir_a"]["inputs"][0]["literal_value"]["nested"] is True
    instructions(cfg)["ir_a"]["inputs"] = [result("missing")]
    with pytest.raises(ValueError, match="missing"):
        remove_inputs(cfg, {("ir_a", 0)})


@pytest.mark.parametrize("bad", [("ir_absent", 0), ("ir_a", -1), ("ir_a", 2), ("ir_a", True),
                                 ("ir_a", "0"), ("ir_a",), ("ir_return", 0)])
def test_invalid_coordinate_fails_without_partial_edits(bad):
    cfg = graph(operation("ir_a", "call", [literal(1), literal(2)], ["answer"]))
    before = deepcopy(cfg)
    with pytest.raises(ValueError):
        remove_inputs(cfg, [("ir_a", 1), bad])
    assert cfg == before


@pytest.mark.parametrize("opcode,meta,index", [
    ("local_arguments", {}, 1), ("local_return", {}, 0), ("collection_merge", {}, 1),
    ("value", {"collection_operation": "append"}, 0),
    ("value", {"collection_operation": "append"}, 1),
    ("value", {"collection_operation": "member"}, 0),
    ("call", {"ordered_argument_bindings": [{"actual": "x", "formal": "y"}]}, 1),
    ("value", {"predecessor_bindings": {"p": {"out": "x"}}}, 0),
])
def test_required_control_and_transfer_ports_are_rejected(opcode, meta, index):
    cfg = graph(operation("ir_a", opcode, [literal(1), literal(2)], ["answer"], **meta))
    with pytest.raises(ValueError, match="ir_a"):
        remove_inputs(cfg, {("ir_a", index)})


def test_cannot_drop_a_dispatch_dependency_even_when_another_condition_remains():
    cfg = graph(operation("ir_a", "value", [], ["answer"]))
    term = cfg["blocks"]["entry"]["instructions"].pop()
    cfg["blocks"]["entry"]["instructions"].append(operation("ir_route", "dispatch", [literal(0), literal(1)]))
    cfg["blocks"]["exit"] = {"block_id": "exit", "block_name": "exit", "instructions": [term]}
    cfg["edges"] = [{"source_block_id": "entry", "target_block_id": "exit", "condition_text": "available"}]
    with pytest.raises(ValueError, match="ir_route"):
        remove_inputs(cfg, {("ir_route", 0)})


def test_edited_cfg_must_still_have_an_external_acquisition_source():
    resource = {"type": "external_resource", "identifier": "origin"}
    cfg = graph(operation("ir_read", "read", [resource, literal(1)], ["answer"]))
    cfg["blocks"]["entry"]["data_source_kind"] = "external"
    with pytest.raises(ValueError, match="external source acquisition"):
        remove_inputs(cfg, {("ir_read", 0)})

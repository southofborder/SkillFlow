"""A source occurrence has one meaning despite program-owned control cuts."""
from copy import deepcopy

import pytest

from skillflow.cfg.construction.facts import assemble_graph_facts
from skillflow.cfg.construction.ordered import ordered_facts, source_errors
from skillflow.cfg.ir.entries import entry_roots
from skillflow.cfg.ir.references import cfg_instructions
from skillflow.common.validation import StructuralValidationError
from skillflow.processing.compiler.controls import program_processing_controls


FILE = "skill/workflow.md"
FILES = {FILE: "Start.\nRead.\nTest.\nCollect.\nContinue.\nRetry.\nFinish."}


def op(name, inputs, *outputs, line=2, **attrs):
    return dict(ref=name, source=[FILE, line], inputs=inputs, outputs=list(outputs), **attrs)


def stop(*outputs):
    return {"return": list(outputs), "source": [FILE, 7]}


def compile_rows(rows, *, defer=True, error=None):
    value = {"entry": rows[0]["label"], "instructions": deepcopy(rows)}
    result = assemble_graph_facts(value, files=FILES, require_local_definitions=True, defer_calls=defer)
    assert value["instructions"] == rows
    if error:
        assert not result.cfg
        assert error in {row["code"] for row in source_errors(value, result)}
    else:
        assert result.cfg, result.gaps
    return result


@pytest.mark.parametrize("defer", [True, False])
def test_mix_context_and_existing_values_at_consumer(defer):
    rows = [dict(label="entry"), op("value", [{"literal": True}], "flag"),
            {"branch": "flag", "then": "apply", "else": "skip", "source": [FILE, 3]},
            dict(label="apply"),
            op("make", ["flag", {"context_key": "x"}, {"literal": 3}, {"context_key": "y"}], "a"),
            op("join", ["a", {"context_key": "x"}], "b"), stop("b"), dict(label="skip"), stop()]
    result = compile_rows(rows, defer=defer)
    instructions = list(cfg_instructions(result.cfg).values())
    first, second = [op for op in instructions if op["opcode"] == "receive"]
    assert [p["identifier"] for p in first["inputs"]] == ["x", "y"]
    assert second["inputs"][0]["identifier"] == "x"
    assert first["outputs"] != second["outputs"]
    assert all("/apply" in op["draft_instruction_id"] for op in (first, second))
    make, join = [op for op in instructions if op["draft_instruction_id"].endswith(("/make", "/join"))]
    assert [p["type"] for p in make["inputs"]] == ["result", "result", "literal", "result"]
    assert [p["identifier"] for p in make["inputs"][1::2]] == [p["identifier"] for p in first["outputs"]]
    assert join["inputs"][1]["identifier"] == second["outputs"][0]["identifier"]
    controls = program_processing_controls(result.cfg, FILES)
    assert [b["value"]["index"] for b in controls[first["id"]]["output_bindings"]] == [0, 1]


def test_context_tests_and_returns_read_on_their_own_paths():
    rows = [dict(label="entry"), {"branch": {"context_key": "gate"}, "then": "yes",
                                  "else": "no", "source": [FILE, 3]},
            dict(label="yes"), stop({"context_key": "answer"}), dict(label="no"), stop()]
    result = compile_rows(rows)
    reads = [b for b in result.facts["blocks"] if b["source_kind"] == "context"]
    assert [b["ref"] for b in reads] == ["entry", "yes"]
    for b in reads:
        port = b["exit"].get("conditions", b["exit"].get("values"))
        assert port == [{"result": b["operations"][0]["outputs"][0]}]


@pytest.mark.parametrize("params", [[], ["request", "scope", "limit"]])
@pytest.mark.parametrize("defer", [True, False])
def test_backedge_enters_body_but_does_not_rebind_public_parameters(params, defer):
    rows = [dict(label="main"), stop(), dict(label="job", function=dict(public=True, params=params),
                                            source=[FILE, 1]),
            op("probe", params or [{"literal": 1}], "ready"),
            {"branch": "ready", "then": "end", "else": "again", "source": [FILE, 3]},
            dict(label="again"), op("wait", [], line=6), dict(jump="job"), dict(label="end"), stop("ready")]
    result = compile_rows(rows, defer=defer)
    assert len(entry_roots(result.cfg)) == 2
    blocks = {b["ref"]: b for b in result.facts["blocks"]}
    entry = blocks["job"]
    assert [o["outputs"] for o in entry["operations"]] == ([params] if params else [])
    body = entry["exit"]["target"]
    assert body != "job" and blocks["again"]["exit"]["target"] == body
    assert blocks[body]["operations"][0]["ref"] == "probe"


@pytest.mark.parametrize("delayed", [False, True])
def test_retry_on_an_exception_enters_the_body_after_the_formals(delayed):
    rows = [dict(label="main"), stop(), dict(label="job", function=dict(public=True, params=["key"]),
                                            source=[FILE, 1]),
            op("probe", ["key"], "answer", on_throw="retry" if delayed else "job"), stop("answer")]
    if delayed:
        rows.extend([dict(label="retry"), op("wait", [], line=6), dict(jump="job")])
    result = compile_rows(rows, defer=False)
    assert len(entry_roots(result.cfg)) == 2
    blocks = {b["ref"]: b for b in result.facts["blocks"]}
    body = blocks["job"]["exit"]["target"]
    handler = blocks[body]["exit"]["on_throw"]
    assert (blocks[handler]["exit"]["target"] if delayed else handler) == body


def page_loop():
    return [dict(label="start"), op("seed", [{"literal": []}], "initial"), dict(jump="head"),
            dict(label="head"), op("select", [{"from": "start", "result": "initial"},
                                                {"from": "again", "result": "next"}], "items"),
            op("append", ["items"], "next", line=4),
            {"branch": "next", "then": "again", "else": "done", "source": [FILE, 5]},
            dict(label="again"), dict(jump="head", source=[FILE, 6]), dict(label="done"), stop("next")]


def test_transfer_the_existing_result_not_an_extra_update():
    result = compile_rows(page_loop())
    blocks = {b["ref"]: b for b in result.facts["blocks"]}
    carried, = blocks["again"]["operations"]
    assert carried["inputs"] == [{"result": "next"}]
    assert blocks["head"]["operations"][0]["inputs"][1]["result"] == carried["outputs"][0]
    generated = program_processing_controls(result.cfg, FILES)
    assert sum(op["draft_instruction_id"].endswith("/append") for op in cfg_instructions(result.cfg).values()) == 1
    selected = next(row for row in generated.values() if "segments" in row and
                    row["segments"][0]["ops"][0]["op"] == "merge")
    assert [p["value"]["index"] for p in selected["segments"][0]["ops"][0]["incoming"]] == [0, 1]


def test_direct_backedge_uses_a_single_passthrough():
    rows = page_loop()
    rows[4]["inputs"][1]["from"] = rows[6]["then"] = "head"
    del rows[7:9]
    result = compile_rows(rows, defer=False)
    body = next(b for b in result.facts["blocks"] if b["ref"] == "head")
    tail = next(b for b in result.facts["blocks"] if b["ref"] == body["exit"]["arms"][0]["target"])
    assert tail["exit"]["target"] == "head"
    copy, = tail["operations"]
    assert copy["inputs"] == [{"result": "next"}]


def test_error_retry_cannot_read_the_failed_producers_normal_output():
    rows = page_loop()
    rows[5]["on_throw"] = "again"
    rows[6] = dict(jump="done")
    compile_rows(rows, error="result_read_before_definition")


@pytest.mark.parametrize("cause", ["unseeded", "ordinary", "entry_bypasses_header"])
def test_no_synthetic_version_if_first_use_precedes_the_producer(cause):
    rows = page_loop()
    if cause == "ordinary":
        rows[4]["inputs"] = ["initial", "next"]
    elif cause == "unseeded":
        rows[4]["inputs"][0]["result"] = "next"
    else:
        rows[2] = {"branch": "initial", "then": "head", "else": "again", "source": [FILE, 3]}
    compile_rows(rows, error="result_read_before_definition")


def load_rows(bridge):
    handler = "catch" if bridge else "empty"
    return [dict(label="main"), op("size", [], "n", on_throw=handler),
            {"branch": "n", "then": "empty", "else": "read", "source": [FILE, 3]},
            dict(label="read"), op("read", [], "data", line=4, on_throw=handler), stop("data"),
            *bridge, dict(label="empty"), op("default", [{"literal": ""}], "fallback", line=6),
            stop("fallback")]


@pytest.mark.parametrize("bridge", [[dict(label="catch")], [dict(label="catch"), dict(jump="empty")]])
def test_pure_exception_bridge_is_equivalent_to_direct_edges(bridge):
    direct = compile_rows(load_rows([]))
    result = compile_rows(load_rows(bridge))
    assert result.cfg == direct.cfg
    routes = [b["exit"] for b in result.facts["blocks"] if b["exit"]["kind"] == "outcome_dispatch"]
    assert [r["on_throw"] for r in routes] == ["empty", "empty"]
    assert all(r["on_return"] != "empty" for r in routes)


def test_missing_source_on_a_real_action_is_not_a_bridge():
    rows = load_rows([dict(label="catch"), dict(ref="report", inputs=[], outputs=[]), dict(jump="empty")])
    with pytest.raises(StructuralValidationError, match="source"):
        ordered_facts({"entry": "main", "instructions": rows}, FILES)


def test_declining_a_workflow_cannot_fabricate_a_result_or_a_throw():
    rows = [dict(label="entry"), op("call", [], "answer", local_entry="helper"), stop("answer"),
            dict(label="helper", function=dict(public=False, params=[]), source=[FILE, 2]),
            op("ask", [], "ok"), {"branch": "ok", "then": "yes", "else": "decline", "source": [FILE, 3]},
            dict(label="yes"), stop("ok"), dict(label="decline"), stop()]
    a = compile_rows(rows, error="local_call_binding")
    assert any("guard the continuation" in gap["message"] for gap in a.gaps)

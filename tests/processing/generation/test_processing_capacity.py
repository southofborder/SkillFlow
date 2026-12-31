"""Oversized processing requests keep the same operands, evidence and editable IDs."""
from copy import deepcopy

import pytest

from skillflow.common.llm import cli
from skillflow.common.llm.encoding import SUFFIX_MARKER
from skillflow.common.llm.prompt_format import compact_json
from skillflow.processing.generation.material import (
    _parts, compact_processing_correction, fit_processing_prompt, render_processing_material,
)


def material():
    rows = []
    for n in range(25):
        p = dict(type="result", identifier=f"result_{n:03}", semantic_name=f"value_{n}")
        span = dict(file="skill/guide.md", start_line=n + 1, end_line=n + 1)
        action = dict(ref=f"op_{n}", source=span, kind="value", role="value")
        meta = dict(origin_ref=f"/blocks/start/operations/op_{n}", source_span=span,
                    source_instruction=f"/blocks/start/operations/op_{n}", source_actions=[action])
        rows.append(dict(id=f"ir_{n:03}", opcode="value", metadata=meta, constraints=[],
                         inputs=[] if n == 0 else [deepcopy(rows[-1]["outputs"][0])], outputs=[p]))
    return dict(cfg=dict(blocks={"b": dict(instructions=rows)}, edges=[], entry_block_id="b"),
                documents={"flow": "Read values in order."}, runtime_contract={"level": 1})


def request(data):
    return ("STEP RESPONSIBILITY\nCompute.\n\nPREVIOUS WORK\n" + render_processing_material(data)
            + SUFFIX_MARKER + "Preserve evidence.\n\nRELATED SOURCE\n1: 中文输入\n2: $rows\n"
            "\n\nOUTPUT REQUIREMENTS\nCOMPLETE PROCESSING COVERAGE\nREQUIRED_IR_IDS\n"
            + compact_json([i["id"] for i in data["cfg"]["blocks"]["b"]["instructions"]])
            + "\nFRAGMENT FORMAT\nRecords.")


def test_compact_only_above_the_wire_limit(monkeypatch):
    base = request(material())
    limit = len(cli.ENVELOPE + base)
    monkeypatch.setattr(cli, "MAX_INPUT_CHARS", limit)
    assert fit_processing_prompt(base) == base
    monkeypatch.setattr(cli, "MAX_INPUT_CHARS", limit - 1)
    compact = fit_processing_prompt(base)
    assert len(cli.ENVELOPE + compact) <= limit - 1
    assert _parts(compact)[2] == _parts(base)[2]
    assert fit_processing_prompt(compact) == compact
    assert fit_processing_prompt("x" * limit) == "x" * limit


def test_processing_builder_keeps_source_and_coverage_without_modifying_the_cfg(monkeypatch):
    from skillflow.processing.assembly.prompts import build_fragment_prompt

    data = material()
    cfg = data["cfg"]
    cfg.update(declared_context_keys=[], constraints=[])
    cfg["blocks"]["b"].update(block_name="b", block_id="b", constraints=[], data_source_kind=None)
    original = deepcopy(cfg)
    args = dict(data, files={"skill/guide.md": "Read inputs.\n" * 25}, global_requirements="Keep all.")
    full = build_fragment_prompt("processing", **args)
    monkeypatch.setattr(cli, "MAX_INPUT_CHARS", len(cli.ENVELOPE + full) - 1)
    small = build_fragment_prompt("processing", **args)
    assert cli.Client(".").preflight(small)["status"] == "within_limit"
    assert _parts(full)[2] == _parts(small)[2]
    assert _parts(small)[1]["cfg"]["blocks"]["b"]["instructions"][12]["inputs"] == ["result_011"]
    assert cfg == original


def test_repeated_ports_only_and_actions_with_distinct_evidence(monkeypatch):
    data = material()
    rows = data["cfg"]["blocks"]["b"]["instructions"]
    consumer = rows[1]
    shared = consumer["inputs"][0]
    extras = [dict(shared, semantic_name="alias"), dict(type="literal", literal_value=shared),
              dict(type="external_resource", identifier="storage"), dict(shared, identifier="outside")]
    consumer["inputs"] += extras
    distinct = dict(ref="send", kind="deliver", role="call",
                    source=dict(file="skill/main.ts", start_line=4, end_line=8))
    consumer["metadata"]["source_actions"].append(distinct)
    consumer["metadata"]["on_throw"] = "catch"
    consumer["constraints"].append("keep")
    monkeypatch.setattr(cli, "MAX_INPUT_CHARS", 1)
    full = request(data)
    compact = fit_processing_prompt(full)
    before, after = _parts(full)[1], _parts(compact)[1]
    assert before == data
    shown = after["cfg"]["blocks"]["b"]["instructions"]
    assert shown[0]["outputs"] == rows[0]["outputs"]
    assert shown[1]["inputs"] == [shared["identifier"], *extras]
    assert shown[1]["constraints"] == ["keep"]
    meta = shown[1]["metadata"]
    assert meta["on_throw"] == "catch"
    assert meta["source_actions"] == [{"ref": "op_1", "role": "value"}, distinct]
    assert meta["source_span"] == consumer["metadata"]["source_span"]
    assert after["runtime_contract"] == data["runtime_contract"]
    assert fit_processing_prompt(compact) == compact
    assert cli.Client(".").preflight(compact)["status"] == "input_too_large"


@pytest.mark.parametrize("precompact", [True, False])
def test_local_correction_keeps_the_same_repair_and_coordinates(monkeypatch, precompact):
    data = material()
    data["repair_context"] = {"previous_fragment": {}, "source_rechecks": []}
    monkeypatch.setattr(cli, "MAX_INPUT_CHARS", 1)
    base = request(data)
    if precompact:
        base = fit_processing_prompt(base)
    change = dict(candidate_sha256="f" * 64, coverage_slots=["ir_009"],
                  records={}, read_only_records={}, diagnostics=[{"code": "missing"}])
    fallback = base + "\nReplace the following records\n" + compact_json(change)
    small = fit_processing_prompt(compact_processing_correction(base, fallback, change))
    prefix, result, suffix = _parts(small)
    assert result["correction"] == change
    assert "identical port" in prefix
    assert "中文输入" in suffix
    assert result["cfg"]["blocks"]["b"]["instructions"][9]["inputs"] == ["result_008"]

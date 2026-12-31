import json

from skillflow.common.llm import cli
from skillflow.common.llm.instructions import _render
from skillflow.common.llm.sections import render_fragment_material
from skillflow.common.source.packet import source_packet
from skillflow.processing.assembly.material import fragment_prompt_parts
from skillflow.task.correspondence.batches import batches, combine


def prompt(*, correction=None):
    task = {"purpose": {"text": "Compare records"}, "task_sha256": "sealed",
            "requirements": [{"id": k, "text": k * 3000} for k in "ABCD"],
            "issues": [{"requirement_ids": ["A", "C"]}, {"requirement_ids": []}]}
    payload = dict(task=task, cfg={"blocks": {"b": ["x"]}}, documents={"processing": {"x": "same"}})
    if correction:
        payload["correction"] = correction
    previous = render_fragment_material("task-correspondence", payload)
    return _render("purpose", previous, "rules", source_packet({"path": "source"}), "answer")


def test_no_cross_issue_split_or_truncated_delivery():
    base = prompt()
    before = fragment_prompt_parts(base)[1]
    limit = len(base) - 2000
    parts = batches(base, limit)
    assert len(parts) == 2
    all_ids = []
    for part in parts:
        assert len(part) <= limit and "SOURCE path:1-1" in part
        _, data, suffix = fragment_prompt_parts(part)
        assert suffix == fragment_prompt_parts(base)[2]
        assert data["cfg"] == before["cfg"] and data["documents"] == before["documents"]
        task = data["task"]
        assert task["task_sha256"] == "sealed" and task["purpose"] == before["task"]["purpose"]
        ids = {r["id"] for r in task["requirements"]}
        assert ("A" in ids) == ("C" in ids)
        assert [x["requirement_ids"] for x in task["issues"]] == ([["A", "C"], []] if "A" in ids else [[]])
        all_ids.extend(ids)
    assert sorted(all_ids) == list("ABCD")
    assert batches(base, 500) == []
    assert batches("unrecognized material", 1) == []


def test_single_record_arrays_share_columns_without_merging_distinct_occurrences():
    from skillflow.common.llm.prompt_format import compact_json
    from skillflow.common.llm.sections import expand_fragment_material, pack_fragment_material

    semantics = {f"step_{i}": {"evidences": [
        {"file": f"part_{i}.md", "start_line": i + 1, "end_line": i + 2, "reason": f"Support {i}"}],
        "output_bindings": [{"output_index": 0, "value": {"kind": "input", "index": i}}],
        "segments": []} for i in range(100)}
    logical = {"owner": "task-correspondence", "documents": {"processing": {"ir_semantics": semantics}}}
    packed = pack_fragment_material(logical)
    assert ["file", "start_line", "end_line", "reason"] in packed["display"]["record_columns"]
    assert len(compact_json(packed)) < len(compact_json(logical))
    assert compact_json(expand_fragment_material(packed)) == compact_json(logical)


def test_correction_slices_retain_program_owned_slot_pointers():
    records = {f"/realizations/{i}": str(i) * 2000 for i in range(4)}
    base = prompt(correction={"records": records, "diagnostics": [{"path": "/realizations/2"}]})
    parts = batches(base, len(base) - 2500)
    assert len(parts) == 2
    whole = fragment_prompt_parts(base)[1]
    replies = []
    for part in parts:
        payload = fragment_prompt_parts(part)[1]
        scope = payload["correction"]
        assert payload["task"] == whole["task"]
        assert scope["diagnostics"] == whole["correction"]["diagnostics"]
        replies.append({"replacements": [dict(record_id=k, value=v) for k, v in scope["records"].items()]})
    result = json.loads(combine(replies))
    assert [(r["record_id"], r["value"]) for r in result["replacements"]] == list(records.items())


def test_cli_only_sends_fitting_slices_and_reassembles_shared_operations(tmp_path, monkeypatch):
    base = prompt()
    client = cli.Client(tmp_path / "task-correspondence")
    monkeypatch.setattr(cli, "MAX_INPUT_CHARS", len(cli.ENVELOPE + base) - 2000)
    monkeypatch.setattr(client, "_call_key", lambda s: ("key", "one"))
    calls = []
    def submit(part, key, logical):
        assert client.preflight(part)["status"] == "within_limit"
        calls.append((key, logical))
        ids = [row["id"] for row in fragment_prompt_parts(part)[1]["task"]["requirements"]]
        goals = [dict(requirement_id=r) for r in ids]
        return json.dumps(dict(realizations=goals, operation_demands=[
            dict(instruction_id="call", operation_path=[0, "local"], demands=goals)]))
    monkeypatch.setattr(client, "_submit", submit)
    result = json.loads(client.complete(base))
    assert calls == [("key/part-001", "one"), ("key/part-002", "one")]
    op, = result["operation_demands"]
    assert op["demands"] == result["realizations"]
    assert sorted(g["requirement_id"] for g in op["demands"]) == list("ABCD")


def test_restart_reuses_accepted_parts_without_resending_the_whole_request(tmp_path, monkeypatch):
    from tests.common.llm.test_client import client as mock_client, pending
    from skillflow.common.llm.metrics import transport_metrics

    base = prompt()
    monkeypatch.setattr(cli, "MAX_INPUT_CHARS", len(cli.ENVELOPE + base) - 2000)
    expected = batches(base, cli.MAX_INPUT_CHARS - len(cli.ENVELOPE))
    scripts = [{"last": json.dumps({"realizations": [{"requirement_id": req["id"]}
                for req in fragment_prompt_parts(part)[1]["task"]["requirements"]]})} for part in expected]
    client, _, launched = mock_client(tmp_path, scripts)
    client.directory /= "task-correspondence"
    pending(client.owner, base, "calls/a001")
    first = client.complete(base)
    assert client.complete(base) == first
    assert [call["input"].decode() for call in launched] == [cli.ENVELOPE + part for part in expected]
    assert len(launched) == 2
    assert len(json.loads(first)["realizations"]) == 4
    assert len(transport_metrics(tmp_path)["requests"]) == 2

import json

from skillflow.common.llm import cli
from skillflow.common.llm.instructions import _render, fit_correction
from skillflow.common.source.evidence import source_lines
from skillflow.common.source.packet import render_source, shared_source, source_packet


def test_shared_full_files_round_trip_complete_text_and_independent_names():
    common = "  Title\r\n\r\n  \t\nSOURCE []\n\n5:quoted\u2028🚀\nNo final newline"
    files = {'a/"file".md': common, "b/中文.md": common, "empty": "", "lf": common.replace("\r", "")}
    packet = source_packet(files)
    packet["selection_notes"] = ["Evidence only"]
    text = shared_source(packet)
    assert "Selection note: Evidence only" in text and text.count("No final newline") == 2
    restored = {}
    offset = text.index("\nSOURCE ") + 1
    while offset < len(text):
        end = text.index("\n", offset)
        names, count, length = json.loads(text[offset:end].removeprefix("SOURCE "))
        body = text[end+1:end+1+length]
        assert len(source_lines(body)) == count
        value = "".join(row.removeprefix(f"{i}:") for i, row in enumerate(source_lines(body), 1))
        restored.update(dict.fromkeys(names, value))
        offset = end + length + 2
    assert restored == files


def test_partial_source_keeps_exact_selected_line_numbers_and_navigation():
    part = source_packet({"a": "one\ntwo\nthree"}, [{"file": "a", "start_line": 2, "end_line": 2}])
    assert shared_source(part) == render_source(part)


def test_only_oversized_requests_share_text_and_measure_the_adapter(monkeypatch):
    body = "abc\n\n" * 200
    files = {"a": body, "b": body}
    packet = source_packet(files)
    def build():
        return _render("role", "previous", "rules", packet, "reply")
    original = build()
    original_size = len(cli.ENVELOPE + original)
    monkeypatch.setattr(cli, "MAX_INPUT_CHARS", original_size)
    assert build() == original
    assert render_source(packet) in original
    assert fit_correction(original, files) == original
    extra = "\ncorrection records"
    assert shared_source(packet) in fit_correction(original + extra, files)
    monkeypatch.setattr(cli, "MAX_INPUT_CHARS", original_size - 1)
    compact = build()
    assert cli.Client(".").preflight(compact)["status"] == "within_limit"
    assert compact == original.replace(render_source(packet), shared_source(packet))
    assert fit_correction(original + extra, files) == compact + extra

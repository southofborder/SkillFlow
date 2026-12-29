from copy import deepcopy

import pytest

from skillflow.common.source.packet import source_packet
from skillflow.common.source.packet import copy_script_content
from skillflow.common.source.packet import select_document_source, prompt_cfg


def test_exact_source_ranges_merge_overlap_preserve_unicode_and_line_endings():
    files = {"skill/SKILL.md": "Start\r\n\r\n原文\r\nEnd", "code.py": "value = 1\n"}
    spans = [{"file": "skill/SKILL.md", "start_line": 1, "end_line": 2},
             {"file": "skill/SKILL.md", "start_line": 2, "end_line": 3}]
    packet = source_packet(files, spans)
    assert packet["ranges"] == [{"file": "skill/SKILL.md", "start_line": 1, "end_line": 3,
                                  "text": "Start\r\n\r\n原文\r\n"}]
    assert packet["unreferenced_ranges"] == [
        {"file": "skill/SKILL.md", "start_line": 4, "end_line": 4},
        {"file": "code.py", "start_line": 1, "end_line": 1}]
    assert len(source_packet(files)["ranges"]) == 2
    assert source_packet(files, [*spans, {"file": "code.py", "start_line": 1, "end_line": 1}])["ranges"][-1]["text"] == files["code.py"]


@pytest.mark.parametrize("span", [
    {"file": "missing", "start_line": 1, "end_line": 1},
    {"file": "s", "start_line": True, "end_line": 1},
    {"file": "s", "start_line": 0, "end_line": 1},
    {"file": "s", "start_line": 1, "end_line": 2},
])
def test_missing_or_invalid_source_never_guessed(span):
    with pytest.raises(ValueError):
        source_packet({"s": "one"}, [span])


def test_script_copy_uses_exact_selected_range_not_extension_or_similarity():
    candidate = {"blocks": [{"instructions": [{"instruction_ref": "run", "metadata": {}}]}]}
    before = deepcopy(candidate)
    files = {"extensionless": "#!/bin/sh\r\nprintf '原文'\r\n"}
    span = {"file": "extensionless", "start_line": 1, "end_line": 2}
    copied = copy_script_content(candidate, "run", span, files=files)
    assert copied["blocks"][0]["instructions"][0]["metadata"]["script_content"] == files["extensionless"]
    assert candidate == before
    with pytest.raises(ValueError, match="exact existing"):
        copy_script_content(candidate, "similar_run", span, files=files)
    with pytest.raises(ValueError, match="differs"):
        copy_script_content(copied, "run", {**span, "end_line": 1}, files=files)


def test_document_refs_select_exact_ranges_and_keep_global_source():
    files = {"skill/SKILL.md": "Global prohibition.\r\nGlobal ambiguity.\r\n",
             "skill/a.py": "first\nsecond\nthird\n",
             "skill/b.py": "not selected\n"}
    packet = select_document_source(files, {"flow": "Actual call: `skill/a.py:2-2`."})
    assert [(row["file"], row["start_line"], row["end_line"]) for row in packet["ranges"]] == [
        ("skill/SKILL.md", 1, 2), ("skill/a.py", 2, 2)]
    assert packet["ranges"][0]["text"] == files["skill/SKILL.md"]
    assert len(packet["files"]) == 3
    assert packet["unreferenced_ranges"]


def test_document_navigation_fallback_is_visible_and_unknown_files_never_guessed():
    files = {"skill/SKILL.md": "Global.\n", "skill/a.py": "one\ntwo\n"}
    for text in ("See `skill/a.py`.", "See `skill/a.py:200-201`." ):
        packet = select_document_source(files, {"flow": text})
        assert packet["ranges"][-1]["text"] == files["skill/a.py"]
        assert "absent or unusable" in packet["selection_notes"][0]
    packet = select_document_source(files, {"flow": "The task/task correspondence has no source ranges yet."})
    assert not packet["unreferenced_ranges"]
    assert "complete readable source" in packet["selection_notes"][0]
    with pytest.raises(ValueError, match="unknown frozen file"):
        select_document_source(files, {"flow": "See skill/similar_a.py:1-2."})


def test_prompt_cfg_only_omits_identical_code_actually_sent_and_never_changes_input():
    files = {"skill/a.py": "x = 1\n", "skill/b.py": "y = 2\n"}
    cfg = {"blocks": [{"instructions": [
        {"metadata": {"script_content": files["skill/a.py"], "other": "retained"}},
        {"metadata": {"script_content": files["skill/b.py"]}},
        {"metadata": {"script_content": "x=1\n"}},
    ]}]}
    before = deepcopy(cfg)
    packet = source_packet(files, [{"file": "skill/a.py", "start_line": 1, "end_line": 1}])
    displayed = prompt_cfg(cfg, packet=packet)["blocks"][0]["instructions"]
    assert displayed[0]["metadata"] == {"other": "retained"}
    assert displayed[1]["metadata"]["script_content"] == "y = 2\n"
    assert displayed[2]["metadata"]["script_content"] == "x=1\n"
    assert prompt_cfg(cfg) == cfg == before

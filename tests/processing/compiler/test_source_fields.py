from copy import deepcopy

import pytest

from skillflow.processing.compiler.lowering import lower_record


def compile_value(text, names, fields, **extra):
    span = {"file": "example.ts", "start_line": 1, "end_line": 1}
    ir = {"opcode": "value", "metadata": {"script_content": text, "source_span": span},
          "inputs": [{"type": "result", "semantic_name": n} if isinstance(n, str)
                     else {"type": "literal", "literal_value": n} for n in names],
          "outputs": [{"type": "result"}]}
    row = dict(mode="local", outputs=["packet"], relations=[dict(output="packet", **f) for f in fields], **extra)
    original = deepcopy(row)
    result = lower_record(row, ir, {"locations": {"display": {"kind": "user"}}})
    assert row == original
    return result["segments"][0]["ops"]


def broad(*indexes):
    return [{"depends": [{"input_index": i, "property": "value"} for i in indexes]}]


def test_format_uses_actual_port_order_and_only_interpolated_fields():
    ops = compile_value("return `/${cfg.region.code}/${user.id}/${cfg.zone}`;",
                        ["fn.user", "fn.cfg"], broad(0, 1))
    field, = ops[0]["fields"]
    assert [(d["input_index"], d["path"]) for d in field["depends"]] == [
        (1, ["region", "code"]), (0, ["id"]), (1, ["zone"])]
    assert "copy_from" not in field


def test_inline_object_keeps_single_argument_shape():
    ops = compile_value("const [r] = await svc.lookup({route: `/${cfg.key}`,});", ["cfg"], broad(0))
    derive, build = ops
    assert derive["fields"][0]["depends"][0]["path"] == ["key"]
    assert build["op"] == "build" and build["parts"][0]["path"] == ["route"]
    assert build["parts"][0]["value"]["name"] == derive["output"]


@pytest.mark.parametrize("text", [
    "return `${cfg[key]}`;", "return `${cfg.id || other}`;", "return `${other.id}`;",
    "return `${cfg.id}/${f(x)}`;", "return `${cfg.id}` + other;",
])
def test_inexact_or_complex_format_keeps_authored_map(text):
    op, = compile_value(text, ["cfg"], broad(0))
    assert op["fields"][0]["depends"][0]["path"] == []


def test_same_input_is_not_enough_to_replace_an_effectful_unit():
    ops = compile_value("return `${cfg.id}`;", ["cfg"], broad(0),
                        effects=[{"kind": "deliver", "target": "display", "fields": [0]}])
    assert ops[0]["op"] == "deliver"
    assert ops[-1]["fields"][0]["depends"][0]["path"] == []


@pytest.mark.parametrize("values, expected", [
    (["A", "B"], ["tags", {"kind": "each"}, "label"]), (["B", "A"], ["tags"]), (["A"], ["tags"])
])
def test_recover_element_path_only_for_matching_literal_column(values, expected):
    ops = compile_value("const packet = {tags: [{label:'A'}, {label:'B'}]};", [values],
                        [{"path": ["tags"], "copy_from": {"input_index": 0}}])
    if expected == ["tags"]:
        assert ops[-1]["parts"][0]["path"] == expected
    else:
        field, = ops[0]["fields"]
        assert field["path"] == expected
        assert field["copy_from"] == {"input_index": 0, "path": [{"kind": "each"}]}

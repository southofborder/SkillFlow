"""Address keys use real result versions, never function or variable names."""
from copy import deepcopy

from skillflow.processing.compiler.state_addresses import address_keys


def _result(name):
    return dict(type="result", identifier=name, semantic_name="same.path")


def _literal(value):
    return dict(type="literal", literal_value=value)


def _ir(name, opcode, inputs, outputs=(), **meta):
    return dict(id=name, opcode=opcode, inputs=inputs, outputs=list(map(_result, outputs)), metadata=meta)


def _keys(producers, *, files=None, **addresses):
    sites = [_ir(k, "read", [_literal("unused"), v]) for k, v in addresses.items()]
    cfg = dict(blocks={"body": {"instructions": producers + sites}})
    before = deepcopy(cfg)
    result = address_keys(cfg, dict.fromkeys(addresses, 1), files)
    assert cfg == before
    return result


def test_one_unknown_result_is_reused_but_independent_invocations_are_distinct():
    ops = [_ir("first", "call", [], ["x"]), _ir("again", "call", [], ["y"]),
           _ir("alias", "copy", [_result("x")], ["copy"]),
           _ir("other", "value", [_result("x")], ["modified"])]
    keys = _keys(ops, a=_result("x"), b=_result("x"), c=_result("copy"), d=_result("y"), e=_result("modified"))
    assert keys["a"] == keys["b"] == keys["c"]
    assert len(set(keys.values())) == 3


def test_constant_and_formal_bindings_share_only_proved_paths():
    site = dict(file="skill/steps.ts", start_line=1, end_line=1)
    call = dict(entry="task", defaults=[], optional=[])
    ops = [_ir("init", "value", [_literal("a")], ["x"], source_span=site, script_content="const x = 'a';"),
           _ir("derived", "value", [_literal("a")], ["z"], source_span=site, script_content="const z = convert('a');"),
           _ir("bind", "local_arguments", [_literal("b"), _result("x")], ["p", "q"], local_call=call),
           _ir("return", "local_return", [_result("q")], ["answer"]),
           _ir("choice", "local_return", [_result("p"), _result("q")], ["either"])]
    keys = _keys(ops, first=_literal("a"), second=_literal("b"), raw=_result("x"), other=_result("z"),
                 formal=_result("p"), answer=_result("answer"), either=_result("either"))
    assert keys["first"] == keys["raw"] == keys["answer"]
    assert keys["formal"] == keys["second"]
    assert len(set(keys.values())) == 4


def test_default_is_known_for_omission_and_explicit_undefined_only():
    call = dict(entry="task", defaults=[dict(index=0, value="default")], optional=[0])
    ops = [_ir("omit", "local_arguments", [], ["x"], local_call=call),
           _ir("absent", "local_arguments", [_result("undefined")], ["y"], local_call=dict(call, undefined=[0])),
           _ir("unknown", "local_arguments", [_result("supplied")], ["z"], local_call=call),
           _ir("later", "local_arguments", [_result("supplied")], ["raw"], local_call=dict(call, defaults_in_body=[0]))]
    keys = _keys(ops, default=_literal("default"), a=_result("x"), b=_result("y"),
                 c=_result("z"), original=_result("supplied"), raw=_result("raw"))
    assert keys["default"] == keys["a"] == keys["b"]
    assert keys["original"] == keys["raw"]
    assert len(set(keys.values())) == 3


SOURCE = """import {join as combine} from 'node:path'
function config() { return {
    base: combine(process.cwd(), 'root'),
    volatile: freshValue()
}; }
function use(config, part) {
    const stable = combine(config.base, part);
    const other = combine(config.volatile, part);
}"""


def _joined(source):
    def span(line, end=None):
        return dict(source_span=dict(file="skill/store.ts", start_line=line, end_line=end or line))

    ops, addresses = [], {}
    for name, part, line in [("one", "same", 7), ("two", "same", 7), ("three", "different", 7),
                             ("four", "same", 8), ("five", "same", 8)]:
        ops.extend([
            _ir("settings" + name, "value", [], [name + ".obj", name + ".error"], **span(2, 5)),
            _ir("return" + name, "local_return", [_result(name + ".obj")], [name + ".cfg"]),
            _ir("args" + name, "local_arguments", [_literal(part)], [name + ".part"],
                local_call=dict(entry="use", defaults=[], optional=[])),
            _ir("join" + name, "value", [_result(name + ".cfg"), _result(name + ".part")],
                [name + ".path", name + ".failure"], **span(line)),
        ])
        addresses[name] = _result(name + ".path")
    return _keys(ops, files={"skill/store.ts": source}, **addresses)


def test_repeated_standard_join_of_stable_returned_field_and_formal():
    keys = _joined(SOURCE)
    assert keys["one"] == keys["two"]
    assert len(set(keys.values())) == 4


def test_changed_cwd_or_nonstandard_join_does_not_identify_independent_results():
    for source in (SOURCE + "\nprocess.chdir('elsewhere')", SOURCE.replace("node:path", "vendor")):
        assert len(set(_joined(source).values())) == 5

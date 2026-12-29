"""Module evaluation can precede an independent call without inventing a CFG branch."""
from copy import deepcopy

import pytest

from skillflow.cfg.construction.facts import assemble_graph_facts
from skillflow.cfg.ir.entries import entry_roots, initial_state_sources
from skillflow.cfg.input_removal import remove_inputs


def at(file, line):
    return {"file": file, "start_line": line, "end_line": line}


def module(file, ref, target=None, *, line=1):
    where = at(file, line)
    op = dict(ref="init", opcode="write", inputs=[{"literal": None}], outputs=[], source=where)
    end = (dict(kind="jump", target=target, source=where) if target else
           dict(kind="return", source=where, values=[]))
    return dict(ref=ref, source_kind="normal", operations=[op], exit=end)


def entry(file, ref):
    where = at(file, 2)
    return dict(ref=ref, source_kind="normal", operations=[], function=dict(source=where, public=True),
                exit=dict(kind="return", source=where, values=[{"literal": True}]))


def test_only_proved_imports_inherit_the_relevant_prefix_and_direct_execution_is_not_a_prerequisite():
    a, b, c = 'skill/first.ts', 'skill/second.ts', 'skill/lib/user.ts'
    other = 'skill/unrelated.ts'
    files = {
        a: "let x = null;\nexport function first() { return true; }",
        b: "import './first.js';\nlet y = null;\nif (enabled) { y = null; }",
        c: "import '../second.js';\nexport function use() { return true; }",
        other: "import type { Config } from './first.js';\nexport function separate() { return true; }",
    }
    facts = {"entry": "start", "blocks": [
        module(a, "start", "next"), module(b, "next", "direct", line=2), module(b, "direct", line=3),
        entry(a, "read"), entry(c, "use"), entry(other, "unrelated")]}
    compact = assemble_graph_facts(facts, files=files, defer_calls=True)
    execution = assemble_graph_facts(facts, files=files)
    assert compact.cfg and execution.cfg, (compact.gaps, execution.gaps)
    cfg = execution.cfg
    assert cfg["edges"] == compact.cfg["edges"] and not initial_state_sources(compact.cfg)
    assert len(entry_roots(cfg)) == 4
    names = {key: block["block_name"] for key, block in cfg["blocks"].items()}
    assert {names[root]: names[source] for root, source in initial_state_sources(cfg).items()} == {
        "read": "start", "use": "next"}
    action = cfg["blocks"][cfg["entry_block_id"]]["instructions"][0]
    edited = remove_inputs(cfg, {(action["id"], 0)})
    assert entry_roots(edited) == entry_roots(cfg)
    assert initial_state_sources(edited) == initial_state_sources(cfg)


def test_one_block_can_publish_two_module_prefixes_before_a_direct_execution_guard():
    base, app = "skill/base.ts", "skill/app.ts"
    files = {base: "let x = null;\nexport function first() { return true; }",
             app: "import './base.js';\nexport function second() { return true; }\n"
                  "let y = null;\nlet z = null;\nif (direct) { show(); }"}
    start = module(base, "start")
    for name, line in (("y", 3), ("z", 4)):
        action = module(app, name, line=line)["operations"][0]
        start["operations"].append({**action, "ref": name})
    where = at(app, 5)
    start["operations"].append(dict(ref="test", opcode="value", source=where,
                                    inputs=[{"external_resource": "direct"}], outputs=["active"]))
    start["exit"] = dict(kind="branch", source=where, conditions=[{"result": "active"}],
                         arms=[dict(target="help", condition="true"), dict(target="done", condition="false")])
    facts = dict(entry="start", blocks=[start, module(app, "help", "done", line=5),
                 dict(ref="done", source_kind="normal", operations=[], exit=dict(kind="return", values=[], source=where)),
                 entry(base, "first"), entry(app, "second")])
    result = assemble_graph_facts(facts, files=files)
    assert result.cfg, result.gaps
    blocks = result.cfg["blocks"]
    published = {blocks[root]["block_name"]: [
        row["metadata"]["source_instruction"] for row in blocks[provider]["instructions"][:-1]]
        for root, provider in initial_state_sources(result.cfg).items()}
    assert published == {"first": ["/blocks/start/operations/init"],
                         "second": ["/blocks/start/operations/y", "/blocks/start/operations/z"]}
    assert len(entry_roots(result.cfg)) == 3
    assert result.facts == facts


@pytest.mark.parametrize("specifier", ["import type { X } from './init';", "import { type X } from './init';",
                                       "// import './init';", "import './not-in-package';"])
def test_an_unrelated_module_does_not_set_up_an_independent_export(specifier):
    a, b = 'skill/init.ts', 'skill/other.ts'
    files = {a: 'let x = null;', b: specifier + '\nexport function read() { return true; }'}
    facts = {"entry": "init", "blocks": [module(a, 'init'), entry(b, 'query')]}
    result = assemble_graph_facts(facts, files=files)
    assert result.cfg, result.gaps
    assert not initial_state_sources(result.cfg)


def imports():
    bundle, base, derived = "skill/all.ts", "skill/base.ts", "skill/derived.ts"
    files = {
        bundle: "export * from './base.js';\nimport './derived.js';\nimport './base.js';\nif (direct) { print(); }",
        base: "let a = null;\nexport function first() { return true; }",
        derived: "import './base.js';\nexport function second() { return true; }\nlet b = null;",
    }
    prelude = dict(ref="resolve", opcode="other", inputs=[{"external_resource": "loader"}],
                   outputs=["dependencies"], source={**at(bundle, 1), "end_line": 3})
    calls = [dict(ref=f"load{line}", opcode="call", inputs=[], outputs=[],
                  local_entry=target, source=at(bundle, line))
             for line, target in enumerate(("base", "derived", "base"), 1)]
    root = dict(ref="start", source_kind="normal", operations=[prelude, *calls],
                exit=dict(kind="jump", target="direct", source=at(bundle, 4)))
    return {"entry": "start", "blocks": [
        root, module(base, "base"), module(derived, "derived", line=3), module(bundle, "direct", line=4),
        entry(base, "first"), entry(derived, "second")]}, files


@pytest.mark.parametrize("defer_calls", [True, False])
def test_static_imports_run_once_in_declared_order_at_their_original_sites(defer_calls):
    facts, files = imports()
    original = deepcopy(facts)
    result = assemble_graph_facts(facts, files=files, defer_calls=defer_calls)
    assert result.cfg, result.gaps
    assert result.facts == facts == original
    cfg = result.cfg
    names = {key: block["block_name"] for key, block in cfg["blocks"].items()}
    assert [(names[e["source_block_id"]], names[e["target_block_id"]]) for e in cfg["edges"]] == [
        ("start", "base"), ("base", "derived"), ("derived", "direct")]
    operations = [ir for block in cfg["blocks"].values() for ir in block["instructions"][:-1]]
    assert [ir["metadata"]["source_instruction"] for ir in operations] == [
        "/blocks/start/operations/resolve", "/blocks/base/operations/init",
        "/blocks/derived/operations/init", "/blocks/direct/operations/init"]
    assert operations[0]["inputs"][0]["identifier"] == "loader"
    assert operations[0]["outputs"][0]["semantic_name"] == "dependencies"
    if not defer_calls:
        assert {names[root]: names[source] for root, source in initial_state_sources(cfg).items()} == {
            "first": "base", "second": "derived"}


@pytest.mark.parametrize("invalid", [
    "type_only", "dynamic", "wrong_file", "argument", "result", "return_value", "throw", "control", "entry_result",
])
def test_non_module_edges_keep_their_diagnostic(invalid):
    facts, files = imports()
    start, base, *_ = facts["blocks"]
    call = start["operations"][1]
    if invalid in {"type_only", "dynamic", "wrong_file"}:
        text = {"type_only": "import { type Label } from './base.js';",
                "dynamic": "await import('./base.js');", "wrong_file": "import './derived.js';"}[invalid]
        files["skill/all.ts"] = files["skill/all.ts"].replace("export * from './base.js';", text)
    elif invalid == "argument":
        call["inputs"].append({"literal": True})
    elif invalid == "result":
        call["outputs"].append("value")
    elif invalid == "return_value":
        base["exit"]["values"].append({"literal": True})
    elif invalid == "throw":
        base["exit"]["metadata"] = {"completion": "throw"}
    elif invalid == "control":
        base["exit"] = dict(kind="jump", target="direct", source=at("skill/base.ts", 1))
    else:
        start["exit"] = dict(kind="return", values=[{"literal": True}], source=at("skill/all.ts", 4))
    graph = assemble_graph_facts(facts, files=files, defer_calls=True)
    assert graph.cfg is None and any(g["code"] == "local_call_binding" for g in graph.gaps)


@pytest.mark.parametrize("declaration,linked", [
    ("import {open as bind} from 'external';\nimport {token} from './state.js';", True),
    ("import 'updates-state';", False),
    ("import {} from 'updates-state';", False),
    ("import {open} from 'external'; initialize();", False),
    ("import {open} from 'external';\nimport './configure';", False),
])
def test_module_state_source_ignores_only_complete_static_import_bindings(declaration, linked):
    from skillflow.common.source.typescript import source_facts

    loader, state, consumer = "skill/loader.ts", "skill/state.ts", "skill/consumer.ts"
    files = {loader: declaration, state: "initialize();",
             consumer: "import './state.js';\nexport function use() { return true; }"}
    facts_index = source_facts(files)
    if not facts_index["functions"]:
        pytest.skip("Requires the TypeScript compiler")
    assert set(facts_index) == {"functions", "calls", "members", "conditions", "operand_reads"}
    start = module(state, "start")
    start["operations"].insert(0, dict(ref="bindings", opcode="value", inputs=[{"external_resource": "package"}],
        outputs=["binding"], source={**at(loader, 1), "end_line": len(declaration.splitlines())}))
    start["operations"][1]["inputs"] = [{"result": "binding"}]
    facts = dict(entry="start", blocks=[start, entry(consumer, "use")])
    result = assemble_graph_facts(facts, files=files)
    assert result.cfg, result.gaps
    links = initial_state_sources(result.cfg)
    ids = result.id_map["blocks"]
    assert links == ({ids["use"]: ids["start"]} if linked else {})
    actions = result.cfg["blocks"][ids["start"]]["instructions"]
    assert actions[0]["outputs"][0]["identifier"] == actions[1]["inputs"][0]["identifier"]


def test_import_span_keeps_non_typescript_inputs_on_the_existing_path():
    from skillflow.common.source.typescript import import_binding_span, source_facts

    files = {"skill/loader.js": "import handler from 'module';"}
    assert source_facts(files) == {"functions": [], "calls": [], "members": [], "conditions": []}
    assert not import_binding_span(at("skill/loader.js", 1), files)

"""The language adapter feeds the existing compiler-facing declarations and spans."""
import pytest

from skillflow.common.source import typescript as ts
from skillflow.cfg.construction.declarations import declarations
from skillflow.cfg.construction.calls import _signatures


TYPES = "skill/types.ts"
FILE = "skill/client.ts"
FILES = {
    TYPES: """export type Range = {first: string; last: string; note?: string}
export type Mode = {kind: 'email'; address: string} | {kind: 'log'; file: string}
export type Nested = {account?: {id: string}}
export type Unclear = {foo:number} | {bar:number}
export function stable<T extends object>(input: T): T { return input }
""",
    FILE: """import type { Range as Bound, Mode, Nested, Unclear } from "./types.js"
import { stable as run } from "./types.js"
import { readFileSync as load } from "node:fs"
import { vendor } from "outside"
function privateWrap<T>(v:T) { return run({v}) }
const dormant = () => 2
export function request(
  this: unknown, scope: string | Bound | undefined, mode: Mode,
  state: Nested, variant: Unclear, trace = false, items?: string[]
) {
    return privateWrap(scope)
}
export const recover = async (path: string) => {
    const client = new vendor.auth.Client("id")
    try {
        return await client.fetch(JSON.parse(load(path, "utf-8")))
    } catch (error) {
        return String(error)
    } finally { client.close() }
}
export function check(items: readonly string[], config:{length:number}) {
    if (items.length === 0) return false
    if (config.length === 0) return true
    return items.length > 3 || config.length === 2
}
export function masked(run:(x:number)=>number) { return run(2) }
export function update() {
    let op = () => true
    op = () => false
    return op()
}
throw new Error("The input package must never execute")
"""
}


def span(first, last=None):
    return {"file": FILE, "start_line": first, "end_line": last or first}


@pytest.fixture(scope="module")
def facts():
    index = ts.source_facts(FILES)
    if not index["functions"]:
        pytest.skip("Node and TypeScript are optional for reading pre-existing analyses")
    return index


def test_resolved_inventory_references_canonical_symbol_across_import_alias(facts):
    assert facts is ts.source_facts(dict(reversed(list(FILES.items()))))
    indexed = {f["name"]: f for f in facts["functions"]}
    assert ts.calls_at(span(5), FILES)[0]["target"] == indexed["stable"]["id"]
    assert ts.calls_at(span(11), FILES)[0]["target"] == indexed["privateWrap"]["id"]
    assert ts.calls_at(span(26), FILES)[0]["target"] is None  # parameter shadows import
    assert ts.calls_at(span(30), FILES)[0]["target"] is None  # assignment changed binding
    inventory = {site.name: public for site, public in declarations(FILES)}
    assert "dormant" not in inventory and not inventory["privateWrap"] and inventory["recover"]


def test_typed_signature_and_field_presence_follow_real_input_positions(facts):
    fn = ts.function_at(span(7), FILES)
    site = next(s for s in _signatures(FILE, FILES[FILE], FILES) if s.name == "request")
    assert site.source == span(7, 10)
    assert site.parameters == (("scope", False), ("mode", False), ("state", False), ("variant", False),
                               ("trace", True), ("items", True))
    assert fn["params"][4]["default"] is False
    rows = ts.signature_requirements(FILES, span(7))
    roots = {r["index"] for r in rows if not r["path"]}
    assert roots == {0, 1, 2, 3}
    fields = {(r["index"], tuple(r["path"])): r for r in rows if r["path"]}
    assert (0, ("note",)) not in fields
    first = fields[0, ("first",)]
    assert first["source"]["file"] == TYPES
    assert first["when"] == {"input_index": 0, "path": [], "test": "object"}
    assert fields[1, ("kind",)]["type"] == '"email" | "log"'
    assert fields[1, ("address",)]["when"] == {
        "input_index": 1, "path": ["kind"], "test": "equals", "value": "email"}
    assert fields[2, ("account", "id")]["when"] == {"input_index": 2, "path": ["account"], "test": "object"}
    assert (2, ("account",)) not in fields
    assert fields[3, ("foo",)]["uncertain"] and fields[3, ("bar",)]["uncertain"]
    first["path"].clear()
    assert next(r for r in fn["requirements"] if r["path"])["path"] == ["first"]


def test_order_and_exception_scope_of_several_operations_on_one_line(facts):
    ctor, = ts.calls_at(span(14), FILES)
    assert ctor["module"] == "outside" and ctor["construct"] and ctor["direct"] and not ctor["catch"]
    read, parse, request = ts.calls_at(span(16), FILES)
    assert read["callee"] == "load" and read["imported_name"] == "readFileSync" and read["module"] == "node:fs"
    assert read["args"] == ["path", '"utf-8"']
    assert parse["start"] < read["start"] and parse["end"] > read["end"] and not parse["direct"]
    assert request["awaited"] and request["tail"] and request["receiver"] == "client"
    assert all(c["error"] == "error" and c["catch"] == span(17, 19) for c in (read, parse, request))
    assert request["finally"] == span(19)
    assert ts.calls_at(span(18), FILES)[0]["catch"] is None
    assert ts.calls_at(span(19), FILES)[0]["finally"] is None


def test_count_is_only_for_an_actual_array(facts):
    array, ordinary, left, right = facts["conditions"]
    assert array["operand"] == "items" and array["array_length"] and array["predicate"]
    assert ordinary["path"] == ["length"] and not ordinary["array_length"] and ordinary["predicate"]
    assert not left["predicate"] and not right["predicate"]


def test_prose_and_unavailable_node_do_not_require_ts(monkeypatch):
    monkeypatch.setattr(ts.shutil, "which", lambda _: None)
    assert ts.source_facts({"skill/SKILL.md": "Call send() to deliver the result."})["calls"] == []
    assert ts.function_at(span(1), {FILE: "export function unavailable() {}"}) is None

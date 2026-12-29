"""Declared key obligations for the value crossing a standard JSON encoder."""
import pytest

from skillflow.common.source.typescript import source_facts


@pytest.fixture(scope="module")
def encodings():
    inputs = {
        "skill/schema.ts": """
export interface Details { title: string; comment?: string; code: number | undefined }
export type Envelope<T> = { details: Details; content: T }
""",
        "skill/serialize.ts": """
import type { Details, Envelope } from "./schema.js"
export function save<T>(value: T, raw: unknown) {
  const details = {title: "title", code: undefined, extra: true}
  const typed: Envelope<T> = {details, content: value}
  JSON.stringify(typed, null, 2)
  JSON.stringify(details)
  JSON.stringify(raw as Details)
  JSON.stringify(typed, ["content"])
}
type Packet = { labels: {[k: string]: string}; variant: {a: number} | {b: number}; child?: Packet }
export function send(p: Packet) { return JSON.stringify(p) }
declare const token: unique symbol
interface Flags {
  ["enabled"]: boolean
  visible?: boolean
  mode: "auto" | "off"
  status: 1
  mixed: string | number
  nullable: string | null
  other: unknown
  [token]: number
}
export function flags(p: Flags) { return JSON.stringify(p) }
export function build(): Envelope<Details> { throw new Error("never execute") }
export function notify() { return JSON.stringify(build()) }
""",
    }
    facts = source_facts(inputs)
    if not facts["functions"]:
        pytest.skip("Static key extraction requires Node and TypeScript")
    return [x["json_encoding"] for x in facts["calls"] if x.get("json_encoding")]


def test_required_key_is_not_a_proof_of_json_emission(encodings):
    typed = encodings[0]
    assert typed["required_paths"] == [
        ["details"], ["details", "title"], ["details", "code"], ["content"],
    ]
    assert typed["optional_paths"] == [["details", "comment"]]
    assert ["details", "code"] in typed["optional_scalars"]
    assert typed["open_paths"] == [["content"]]
    assert typed["member_types"] == [
        {"path": ["details", "title"], "type": "string"},
        {"path": ["details", "comment"], "type": "string"},
        {"path": ["details", "code"], "type": "number"},
    ]


def test_literal_and_cast_do_not_create_obligations(encodings):
    assert len(encodings) == 6  # A replacing encoder does not preserve this shape.
    for value in encodings[1:3]:
        assert "required_paths" not in value and "optional_paths" not in value
        assert "member_types" not in value
        assert value["open_paths"] == [[]]


def test_dynamic_and_recursive_members_stay_local(encodings):
    packet = encodings[3]
    assert ["labels"] in packet["open_paths"] and ["variant"] in packet["open_paths"]
    assert ["child"] in packet["optional_paths"] and ["child", "child"] in packet["open_paths"]
    assert ["variant", "a"] not in packet["required_paths"]


def test_explicit_function_result_substitutes_a_declared_type(encodings):
    shape = encodings[-1]
    assert ["content", "title"] in shape["required_paths"]
    assert ["content", "comment"] in shape["optional_paths"]
    assert {"path": ["content", "code"], "type": "number"} in shape["member_types"]
    assert "open_paths" not in shape


def test_declared_member_types_keep_literal_nullable_and_mixed_values_local(encodings):
    shape = encodings[4]
    assert shape["member_types"] == [
        {"path": ["enabled"], "type": "boolean"},
        {"path": ["visible"], "type": "boolean"},
    ]
    assert shape["required_paths"] == [
        ["enabled"], ["mode"], ["status"], ["mixed"], ["nullable"], ["other"],
    ]
    assert shape["optional_paths"] == [["visible"]]


def test_non_strict_checker_cannot_prove_a_non_nullable_scalar(encodings):
    facts = source_facts({
        "skill/tsconfig.json": '{"compilerOptions":{"strictNullChecks":false}}',
        "skill/save.ts": """
export function save(value: {name: string | null}) { return JSON.stringify(value) }
""",
    })
    shape = next(c["json_encoding"] for c in facts["calls"] if c.get("json_encoding"))
    assert shape["required_paths"] == [["name"]]
    assert "member_types" not in shape

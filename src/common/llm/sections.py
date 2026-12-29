"""Render lossless source material for a single stage or correction."""
from __future__ import annotations

from skillflow.common.llm.encoding import expand_display_material, pack_display_material
from skillflow.common.llm.prompt_format import compact_json


IDENTITY = "skillflow-fragment-input-display-v1"
INPUT_MARKER = "\nFRAGMENT_INPUT_JSON\n"
_OWNERS = {"processing", "task-correspondence", "sensitivity", "cfg"}


def pack_fragment_material(payload):
    if not isinstance(payload, dict) or payload.get("owner") not in _OWNERS:
        raise ValueError("Fragment display requires an existing semantic owner")
    from skillflow.common.llm.instances import pack_invocations, expand_invocations
    return pack_display_material(payload, identity=IDENTITY, encode=pack_invocations, decode=expand_invocations)


def expand_fragment_material(envelope):
    from skillflow.common.llm.instances import expand_invocations
    payload = expand_display_material(envelope, identity=IDENTITY, decode=expand_invocations)
    if not isinstance(payload, dict) or payload.get("owner") not in _OWNERS:
        raise ValueError("Fragment display requires an existing semantic owner")
    return payload


def fragment_display_instructions():
    return (
        "LOSSLESS FRAGMENT INPUT\n"
        "FRAGMENT_INPUT_JSON is the complete previous-work input for its owner. Its format is "
        "skillflow-fragment-input-display-v1 and logical_sha256 binds the exact expanded payload. "
        "An object containing only $ref names one exact JSON value in display.shared_values, recursively. "
        "An object containing only $rows is an ordered record array: each row begins with a zero-based "
        "display.record_columns index, then gives values in that column order. Distinct columns preserve "
        "missing fields and explicit null. An object containing only $literal_object forms an ordinary "
        "literal object from its ordered [key,value] pairs, including any marker-like keys. "
        "Read the complete expansion before interpreting documents, cfg, task, expression_references, "
        "scope, repair_context or correction when supplied. Shared text preserves independent operations, "
        "versions, inputs, conditions, members, evidence occurrences and receiver pairing. Every target "
        "and JSON pointer refers to the expanded logical objects, never the display tables or indexes. "
        "The separately specified output schema governs your response. The complete RELATED SOURCE "
        "section follows separately.\n"
    )


def render_fragment_material(owner, material):
    if not isinstance(material, dict) or "owner" in material:
        raise ValueError("Fragment material must have one program-owned owner")
    return (fragment_display_instructions() + INPUT_MARKER
            + compact_json(pack_fragment_material({"owner": owner, **material})))

"""Lossless input presentation for complete processing requests and corrections.

Only program-constructed inputs enter this encoder. Model answers retain their
separate strict response codec and validators. Source is never passed through
this module: the prompt's complete related-source suffix remains unchanged."""
from __future__ import annotations

import json

from skillflow.common.llm.encoding import SUFFIX_MARKER, expand_display_material, pack_display_material
from skillflow.common.llm.prompt_format import compact_json
from skillflow.common.llm.structural_correction import correction_base_prompt
from skillflow.common.source.evidence import _json_object


IDENTITY = "skillflow-processing-input-display-v1"
INPUT_MARKER = "\nPROCESSING_INPUT_JSON\n"

COVERAGE_MARKER = "COMPLETE PROCESSING COVERAGE\n"


def pack_processing_material(payload):
    """Pack every logical input and fail closed if exact expansion differs."""
    return pack_display_material(payload, identity=IDENTITY)


def expand_processing_material(envelope):
    return expand_display_material(envelope, identity=IDENTITY)


def processing_display_instructions():
    return (
        "LOSSLESS PROCESSING INPUT\n"
        "PROCESSING_INPUT_JSON contains the complete logical inputs in one exact shared presentation. "
        "Its format is skillflow-processing-input-display-v1; logical_sha256 binds the expanded input. "
        "Within display, payload contains documents, cfg, runtime_contract and any repair_context or correction. "
        "An object containing only $ref names the exact JSON value in display.shared_values, recursively. "
        "An object containing only $rows is an ordered record array: each row starts with a zero-based "
        "display.record_columns index, then one value per field in that exact order. Distinct columns preserve "
        "absent fields versus explicit null. An object containing only $literal_object forms the literal object "
        "from ordered [key,value] pairs; resulting marker-like keys are ordinary data. Every occurrence remains "
        "independent: shared text never merges operations, inputs, conditions, members, contracts or evidence. "
        "Read the fully expanded logical inputs before interpreting semantics. CFG/record/diagnostic pointers "
        "refer to logical cfg or the candidate, never to table indexes, shared definitions or this envelope. "
        "All source text follows separately as RELATED SOURCE, unchanged. The response uses the separately "
        "specified fragment format, not this input envelope.\n"
    )


def render_processing_material(payload):
    return processing_display_instructions() + INPUT_MARKER + compact_json(pack_processing_material(payload))


def _parts(prompt):
    """Parse only the renderer's boundary before the complete source suffix."""
    try:
        start = prompt.index(INPUT_MARKER) + len(INPUT_MARKER)
        prefix = prompt[:start - len(INPUT_MARKER)]
        if "LOSSLESS PROCESSING INPUT\n" not in prefix:
            return None
        _, length = json.JSONDecoder().raw_decode(prompt[start:])
        envelope = _json_object(prompt[start:start + length])
        suffix = prompt[start + length:]
        if not suffix.startswith(SUFFIX_MARKER):
            return None
        payload = expand_processing_material(envelope)
        if (not isinstance(payload, dict) or not {"documents", "cfg", "runtime_contract"} <= payload.keys()
                or not isinstance(payload["documents"], dict) or set(payload["documents"]) != {"flow"}):
            return None
        return prefix, payload, suffix
    except (ValueError, TypeError, RecursionError):
        return None


def fit_processing_prompt(prompt):
    """On oversized requests, refer to an identical producing port once by ID."""
    from skillflow.common.llm.cli import ENVELOPE, MAX_INPUT_CHARS

    if len(ENVELOPE) + len(prompt) <= MAX_INPUT_CHARS:
        return prompt
    parts = _parts(prompt)
    if not parts:
        return prompt
    prefix, payload, suffix = parts
    blocks = payload["cfg"].get("blocks")
    if not isinstance(blocks, dict):
        return prompt
    rows = [ir for block in blocks.values() for ir in block["instructions"]]
    results = {p["identifier"]: p for ir in rows for p in ir.get("outputs", ())
               if isinstance(p, dict) and p.get("type") == "result"}
    for ir in rows:
        for index, port in enumerate(ir.get("inputs", ())):
            if (isinstance(port, dict) and port.get("type") == "result"
                    and results.get(port["identifier"]) == port):
                ir["inputs"][index] = port["identifier"]
        # Binding uses the IR ID and action ref. The internal compiler paths
        # are unnecessary once the action and its source are both present.
        meta = ir.get("metadata", {})
        if meta.get("source_span") and meta.get("source_actions"):
            meta.pop("source_instruction", None)
            meta.pop("origin_ref", None)
            for action in meta["source_actions"]:
                if action.get("source") == meta["source_span"]:
                    del action["source"]
                if action.get("kind") == ir["opcode"]:
                    del action["kind"]
        if ir.get("constraints") == []:
            del ir["constraints"]
    guide = ("A string result operand names its producer's identical port. An action without source "
             "inherits the instruction's source_span. An omitted action kind equals its opcode.\n")
    compact = prefix + guide + INPUT_MARKER + compact_json(pack_processing_material(payload)) + suffix
    return min(prompt, compact, key=len)


def _correction_cfg(cfg, scope):
    """Keep each editable instruction's block and its immediate data and control neighbors."""
    targets = set(scope["coverage_slots"])
    for path, record in {**scope["records"], **scope["read_only_records"]}.items():
        if path.startswith("/expressions/") and isinstance(record, dict):
            targets.add((record.get("target") or {}).get("instruction_id"))
            continue
        if not path.startswith("/ir_semantics/"):
            return None
        targets.add(path.split("/")[2].replace("~1", "/").replace("~0", "~"))
    if not targets or not isinstance(cfg, dict) or not isinstance(cfg.get("blocks"), dict):
        return None
    rows = {ir["id"]: (key, ir) for key, block in cfg["blocks"].items() for ir in block["instructions"]}
    if not targets <= rows.keys():
        return None

    def results(ir, side):
        return {p if isinstance(p, str) else p["identifier"] for p in ir.get(side, ())
                if isinstance(p, str) or p["type"] == "result"}

    owners = {rows[key][0] for key in targets}
    needs, provides = set(), set()
    for key in targets:
        ir = rows[key][1]
        needs.update(results(ir, "inputs"))
        provides.update(results(ir, "outputs"))
    keep = owners | {block for block, ir in rows.values()
                     if needs & results(ir, "outputs") or provides & results(ir, "inputs")}
    for edge in cfg.get("edges", []):
        ends = {edge["source_block_id"], edge["target_block_id"]}
        if ends & owners:
            keep.update(ends)
    return {**cfg, "blocks": {k: b for k, b in cfg["blocks"].items() if k in keep},
            "edges": [e for e in cfg.get("edges", [])
                      if e["source_block_id"] in keep or e["target_block_id"] in keep]}


def _scoped_suffix(suffix):
    """Only edit the generated instructions after the source packet."""
    before, boundary, output = suffix.rpartition("\n\nOUTPUT REQUIREMENTS\n")
    guidance, coverage, rest = output.partition(COVERAGE_MARKER)
    _, marker, schema = rest.partition("FRAGMENT FORMAT\n")
    if not (boundary and coverage and marker):
        return None
    # Older saved prompts placed the owner list announcement just before the list.
    guidance = guidance.removesuffix(" Supply exactly REQUIRED_IR_IDS.\n")
    schema = schema.partition("\nWrite each current IR,")[0]
    schema = schema.partition("\n\nPRE-SUBMIT CHECK\n")[0]
    schema = schema.partition("\n\nPROCESSING CORRECTION RESPONSE GRAMMAR\n")[0]
    return (before + boundary + guidance + "\nFRAGMENT FORMAT (record reference only)\n" + schema
            + "\nReturn only the authorized correction payload. A shared envelope encodes that same payload.\n")


def compact_processing_correction(base_prompt, fallback, context, *, locations=None):
    """Share the complete old input, candidate and errors in the existing call.

    Unrecognized/custom prompts keep the complete caller-provided fallback.
    Slot corrections retain all source, runtime rules, selected records and diagnostics.
    Only their read-only graph context and first-answer coverage instructions change.
    """
    base = correction_base_prompt(base_prompt)
    parts = _parts(base)
    serialized = compact_json(context)
    if (parts is None or not fallback.startswith(base) or not fallback.endswith(serialized)
            or len(fallback) < len(base) + len(serialized)):
        return fallback
    prefix, payload, suffix = parts
    if "correction" in payload:
        return fallback
    instructions = fallback[len(base):len(fallback) - len(serialized)]
    logical = {**payload, "correction": context}
    if "candidate_sha256" in context:
        scoped = _scoped_suffix(suffix)
        cfg = _correction_cfg(payload["cfg"], context) if scoped else None
        if cfg is not None:
            logical.update(cfg=cfg, read_only_locations=locations or {})
            if "repair_context" in payload:
                # Drop the previous repair request, keeping the current display instructions.
                prefix = (prefix.partition("\n\nPREVIOUS WORK\n")[0] + "\n\nPREVIOUS WORK\n"
                          + prefix[prefix.index("LOSSLESS PROCESSING INPUT\n"):])
            instructions = instructions.removesuffix("SCOPED_PROCESSING_CORRECTION_JSON\n")
            notice = ("\nOnly the slots in correction are editable. The complete fragment for this request is the "
                      "correction payload. Use the schema below as a reference for the replacement values. "
                      "The CFG shows the affected instructions and immediate neighbors. Other edge endpoints "
                      "keep their original IDs. Use read_only_locations for existing location names and contracts. "
                      "Keep executable conditions, local sources, inherited members and side effects in the repair. "
                      "A dependency or explanation alone cannot replace a source choice.\n")
            return (prefix + instructions + notice + INPUT_MARKER
                    + compact_json(pack_processing_material(logical)) + scoped)
    notice = (
        "\nJOINT PROCESSING CORRECTION MATERIAL\n"
        "The single PROCESSING_INPUT_JSON retains every original logical input and adds correction, "
        "including the complete candidate or explicitly selected records and every displayed diagnostic. "
        "Original CFG pointers and candidate record paths keep their logical meaning. Apply the correction "
        "response instructions above; source and original output instructions remain below unchanged.\n"
    )
    candidate = (prefix + instructions + notice + INPUT_MARKER
                 + compact_json(pack_processing_material(logical)) + suffix)
    return min((fallback, candidate), key=len)

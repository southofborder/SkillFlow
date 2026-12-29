"""Exact shared inputs for downstream fragments and finite revision scopes."""
from __future__ import annotations

import json

from skillflow.common.llm.encoding import SUFFIX_MARKER
from skillflow.common.llm.prompt_format import compact_json
from skillflow.common.llm.sections import (
    INPUT_MARKER, expand_fragment_material, fragment_display_instructions,
    pack_fragment_material,
)
from skillflow.common.llm.structural_correction import correction_base_prompt
from skillflow.common.source.evidence import _json_object


def fragment_prompt_parts(prompt):
    """Recognize only the renderer's exact boundary before the source suffix."""
    try:
        start = prompt.index(INPUT_MARKER) + len(INPUT_MARKER)
        prefix = prompt[:start - len(INPUT_MARKER)]
        if fragment_display_instructions() not in prefix or SUFFIX_MARKER in prefix:
            return None
        _, length = json.JSONDecoder().raw_decode(prompt[start:])
        envelope = _json_object(prompt[start:start + length])
        suffix = prompt[start + length:]
        if not suffix.startswith(SUFFIX_MARKER):
            return None
        return prefix, expand_fragment_material(envelope), suffix
    except (ValueError, TypeError, RecursionError):
        return None


def compact_fragment_correction(base_prompt, fallback, context):
    """Share the exact base inputs and all finite or whole correction material."""
    base = correction_base_prompt(base_prompt)
    parts = fragment_prompt_parts(base)
    serialized = compact_json(context)
    if (parts is None or not fallback.startswith(base) or not fallback.endswith(serialized)
            or len(fallback) < len(base) + len(serialized)):
        return fallback
    prefix, payload, suffix = parts
    if "correction" in payload:
        return fallback
    instructions = fallback[len(base):len(fallback) - len(serialized)]
    notice = (
        "\nJOINT FRAGMENT CORRECTION MATERIAL\n"
        "The single FRAGMENT_INPUT_JSON retains every original logical input and adds correction. "
        "It includes the entire candidate or all selected records and every displayed diagnostic. "
        "Original record identities and logical pointers retain their meaning. Follow the correction "
        "response instructions above and the original source and output contract below.\n"
    )
    from skillflow.processing.assembly.invocations import correction_view
    scoped = correction_view(payload, context.get("records"), context.get("diagnostics", ()))
    if scoped is not payload:
        notice = ("\nThe graph and processing rules show the selected records' local context. Other "
                  "targets and control neighbors may be outside the view. Preserve their original IDs. "
                  "Only records in correction.records may be replaced. The complete source follows.\n")
    candidate = (prefix + instructions + notice + INPUT_MARKER
                 + compact_json(pack_fragment_material({**scoped, "correction": context})) + suffix)
    return min((fallback, candidate), key=len)

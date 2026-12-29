"""Pack shared display fields and verify exact expansion."""
from __future__ import annotations

import hashlib

from skillflow.common.llm.display import _table_display, expand_review_payload, pack_review_payload
from skillflow.common.llm.prompt_format import compact_json


SUFFIX_MARKER = "\n\nGLOBAL REQUIREMENTS AND LIMITATIONS\n"

_FIELDS = {"format", "logical_sha256", "display"}


def _digest(value):
    return hashlib.sha256(compact_json(value).encode("utf-8")).hexdigest()


def pack_display_material(payload, *, identity, encode=None, decode=None):
    """Pack a logical input with the existing exact shared-value codec."""
    shown = encode(payload) if encode else payload
    display = min((pack_review_payload(shown), _table_display(shown)),
                  key=lambda value: len(compact_json(value)))
    restored = expand_review_payload(display)
    if compact_json(decode(restored) if decode else restored) != compact_json(payload):
        raise ValueError("Shared input display changed its complete logical payload")
    return {"format": identity, "logical_sha256": _digest(payload), "display": display}


def expand_display_material(envelope, *, identity, decode=None):
    if (not isinstance(envelope, dict) or set(envelope) != _FIELDS
            or envelope["format"] != identity):
        raise ValueError("Unsupported shared input display envelope")
    value = expand_review_payload(envelope["display"])
    if decode:
        value = decode(value)
    if envelope["logical_sha256"] != _digest(value):
        raise ValueError("Shared input display logical identity differs")
    return value

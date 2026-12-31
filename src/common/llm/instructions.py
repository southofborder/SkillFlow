"""Shared instructions and section order across source-based requests."""
from __future__ import annotations

from skillflow.common.source.packet import render_source, shared_source


PRE_SUBMIT_CHECK = ("Before submitting, check this response against the supplied source and this stage's contract. "
    "Correct issues in place; retain supported facts and specific unresolved relationships. "
    "Submit only the requested result, without self-check notes, pass tables or hidden reasoning.")


_ROLES = {
    "flow": "Describe actual entry points, behavior, conditions, cross-file producers and consumers, actual parameters, distinct returned versions, order, shared state, and unresolved relationships in one short document. Preserve independent capabilities and selected import sources. Include executable natural-language workflows, even without a script. Distinguish required steps from examples. Connect producers and consumers only with source evidence. Keep missing file associations explicit.",
    "processing": "Describe actual acquisition and processing ranges, observation, delivery, storage, and distinct data versions. Include source-supported per-element acquisition and yield/collection output, normal completion versus caught errors, and actual representational obstacles. A saved-result continuation does not establish file provenance. Reading a whole value does not make every field a task requirement.",
    "task-correspondence": "Map each fixed Task promise to the least information its recipient must receive, and to any independently required behavior. Use the real output or action for this invocation. The program derives internal dependencies.",
    "sensitivity": "Identify sensitive information ranges, their actual source versions and supporting context. Do not change processing or task demands; missing declarations do not establish non-sensitivity.",
}

_OWNER_CHECKS = {
    "flow": "Recheck entry points, independent capabilities, conditions, recipients, state changes and producer/consumer links. Keep unsupported connections as explicit gaps.",
    "cfg": "Recheck actual entry/exit, explicit connections and operands, unique producers, returned versions and source-supported branch inputs. Keep acquisition, initialization and later uses distinct where the source distinguishes them.",
    "processing": "Recheck current-IR coverage. Every required owner needs executable semantics. Match CFG actions, real request and response pairs, member selection, state changes, output ports and local returns. Keep any remaining uncertainty on the specific affected fields.",
    "task-correspondence": "Separate action necessity from payload necessity. Check each recipient and mode. For every promised save, account for its action and its specific content goals or a local gap. Verify the evidence for whole values and definition-wide scope. Remove internal goals that only explain how another result is produced. Recheck failures and jointly sufficient alternatives.",
    "sensitivity": "Recheck sensitive sources, ranges, versions and existing member/case references. Distinguish plaintext inclusion from possible or derived influence; use source evidence without inferring Task necessity.",
}


def _pre_submit(output, owner, enabled):
    if type(enabled) is not bool:
        raise ValueError("self_check must be Boolean")
    if not enabled:
        return output
    return output + "\n\nPRE-SUBMIT CHECK\n" + PRE_SUBMIT_CHECK + "\n" + _OWNER_CHECKS[owner]


def _render(role, previous, global_requirements, packet, output):
    from skillflow.common.llm.cli import ENVELOPE, MAX_INPUT_CHARS

    prefix = "\n\n".join(("STEP RESPONSIBILITY\n" + role,
                           "PREVIOUS WORK\n" + previous,
                           "GLOBAL REQUIREMENTS AND LIMITATIONS\n" + global_requirements,
                           "RELATED SOURCE\n"))
    suffix = "\n\nOUTPUT REQUIREMENTS\n" + output
    source = render_source(packet)
    if len(ENVELOPE) + len(prefix) + len(source) + len(suffix) > MAX_INPUT_CHARS:
        source = min(source, shared_source(packet), key=len)
    return prefix + source + suffix


def fit_correction(prompt, files):
    """A correction can cross the limit even if the initial prompt fitted."""
    from skillflow.common.llm.cli import ENVELOPE, MAX_INPUT_CHARS
    from skillflow.common.source.packet import source_packet

    if not files or len(ENVELOPE) + len(prompt) <= MAX_INPUT_CHARS:
        return prompt
    packet = source_packet(files)
    full = render_source(packet)
    source = min(full, shared_source(packet), key=len)
    return prompt.replace("\n\nRELATED SOURCE\n" + full, "\n\nRELATED SOURCE\n" + source, 1)


def _working_documents(documents, required):
    if set(documents) != set(required):
        raise ValueError("Expected exactly these working documents: " + ", ".join(required))
    if any(type(text) is not str or not text.strip() for text in documents.values()):
        raise ValueError("Working documents must be nonempty Markdown text")
    return "\n\n".join("DOCUMENT " + name + "\n" + documents[name] for name in required)

"""Describe sensitivity at actual input and access coordinates."""
from skillflow.common.llm.instructions import _render
from skillflow.common.llm.revision_slots import slot_wire_instructions
from skillflow.common.source.packet import source_packet
from skillflow.processing.assembly.prompts import _fragment_format


def build_sensitivity_revision_prompt(*, files, scope, global_requirements):
    from skillflow.common.llm.sections import render_fragment_material
    return _render("Recheck sensitivity declarations only at the authorized instructions.",
        render_fragment_material("sensitivity", {"scope": scope}), global_requirements, source_packet(files),
        'Return {"slots":[{"instruction_id":"...","declarations":[...],"entry_gaps":[]}]}. Every listed instruction '
        "requires one slot, with [] when it has no source-supported declaration. The program retains "
        "all unrelated declarations. For each slot use only the entries with accesses at that instruction. "
        "Each slot supplies prior_entry_labels and prior_entry_gaps in submission format. Recheck them against "
        "the current catalogue and source. Prior gaps remain until resolved. To resolve one, include "
        "resolved_entry_gaps:[{gap_sha256:<prior_gap_id>,entry_id:<current entry at this instruction>,reason:<specific binding>}]. "
        "Copy supported records, correct changed bindings, and supply every "
        "required field. The declarations array uses entry_id, origin, applicability, label and evidences.\n"
        + _fragment_format("sensitivity") + "\n" + slot_wire_instructions("slots", "instruction_id"))

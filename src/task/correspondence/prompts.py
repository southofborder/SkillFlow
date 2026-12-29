"""Bind each declared requirement to its recipient and execution coordinates."""
from skillflow.common.llm.instructions import _render
from skillflow.common.llm.revision_slots import slot_wire_instructions
from skillflow.common.source.packet import prompt_cfg, source_packet
from skillflow.processing.assembly.prompts import _fragment_format


def build_correspondence_revision_prompt(*, files, scope, cfg, processing, global_requirements):
    from skillflow.processing.generation.response import expression_reference_view
    from skillflow.common.llm.sections import render_fragment_material
    from skillflow.task.correspondence.inheritance import output_sites
    from skillflow.processing.assembly.fragments import split_processing_notes
    from skillflow.cfg.instantiation.templates import template_instances
    packet = source_packet(files)
    processing, observations = split_processing_notes(processing)
    previous = render_fragment_material("task-correspondence",
        {"scope": scope, "cfg": prompt_cfg(cfg, packet=packet), "processing": processing,
         "output_sites": output_sites(cfg, processing, template_instances(cfg)),
         **({"task_observations": observations} if observations else {}),
         "expression_references": expression_reference_view(processing)})
    return _render("Recheck only the listed sealed requirements against the current targets.",
        previous, global_requirements, packet,
        'Return {"slots":[{"requirement_id":"...","realization":{...},"demands":[...],"operation_demands":[...]}]}. '
        "Only a slot marked keepable may use keep:true instead. Preserve each requirement's full constraints "
        "and actual receiver, field, and operation identities. A permitted requirement can use any supported "
        "current target. The program retains every other requirement and validates the merged fragment.\n"
        + _fragment_format("task-correspondence") + "\n" + slot_wire_instructions("slots", "requirement_id"))

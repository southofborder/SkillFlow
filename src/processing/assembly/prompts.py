"""Build the shared envelope for a single semantic stage."""
from skillflow.common.llm.instructions import _ROLES, _pre_submit, _render
from skillflow.common.llm.prompt_format import compact_json, render_prompt_format
from skillflow.common.source.abstraction import BOUNDARY_GRANULARITY, NECESSITY_EXAMPLE
from skillflow.common.source.packet import prompt_cfg, source_packet
from skillflow.processing.generation.examples import phase_examples


def _invocation_view(display_cfg, copies, *, definitions_only):
    """Display each definition once, with the actual ports and CFG edges at every invocation."""
    def ports(items):
        return [v["identifier"] if v["type"] == "result" else v for v in items]

    blocks = display_cfg["blocks"]
    for block_id, block in list(blocks.items()):
        if definitions_only:
            # A compact straight line may contain both an owner and a copy.
            block["instructions"] = [ir for ir in block["instructions"] if ir["id"] not in copies]
            if all(ir["metadata"].get("local_bridge") or ir["opcode"] == "local_return"
                   for ir in block["instructions"]):
                del blocks[block_id]
                continue
        block.pop("block_name", None)
        block.pop("block_id")
        if not block.get("constraints"):
            block.pop("constraints", None)
        if not block.get("data_source_kind"):
            block.pop("data_source_kind", None)
        for ir in block["instructions"]:
            ir.pop("draft_instruction_id", None)
            meta = ir["metadata"]
            key = ir["id"]
            if key in copies and meta.get("source_instruction"):
                ins, outs = ports(ir["inputs"]), ports(ir["outputs"])
                ir.clear()
                ir.update(id=key, same_as=copies[key], inputs=ins, outputs=outs)
                if "outcome_dispatch" in meta:
                    ir["metadata"] = {"outcome_dispatch": meta["outcome_dispatch"]}
            elif meta.get("local_bridge") or ir["opcode"] == "local_return":
                if ir["opcode"] == "local_return":
                    ir.update(inputs=ports(ir["inputs"]), outputs=ports(ir["outputs"]))
                else:
                    ir.pop("inputs")
                    ir.pop("outputs")
                ir.pop("metadata")
                ir.pop("constraints", None)
    if definitions_only:
        # A branch or merge in the owner still names its actual adjacent block IDs.
        display_cfg["edges"] = [e for e in display_cfg["edges"]
                                if e["source_block_id"] in blocks or e["target_block_id"] in blocks]


def build_fragment_prompt(step, *, files, documents, cfg, global_requirements,
                          task=None, runtime_contract=None, repair_context=None, self_check=False):
    """One semantic owner submits records; Python performs annotation assembly."""
    if step not in {"processing", "task-correspondence", "sensitivity"}:
        raise ValueError("Unknown semantic fragment")
    expected = {"flow"} if step == "processing" else {"processing"}
    if set(documents) != expected or ((task is not None) != (step == "task-correspondence")):
        raise ValueError("Fragment dependency isolation differs")
    if (runtime_contract is not None) != (step == "processing"):
        raise ValueError("Only processing receives the runtime contract")
    # Earlier documents are fallible semantic inputs, never a source visibility
    # filter. The same complete package is used for initial and repair requests.
    packet = source_packet(files)
    display_cfg = prompt_cfg(cfg, packet=packet)
    from skillflow.cfg.instantiation.templates import template_instances
    copies = template_instances(cfg)
    definitions = any(ir.get("metadata", {}).get("source_instruction")
                      for b in cfg["blocks"].values() for ir in b["instructions"])
    invocation_view = (definitions and step != "processing" and isinstance(documents.get("processing"), dict)
                       and "ir_semantics" in documents["processing"])
    if definitions and not invocation_view:
        _invocation_view(display_cfg, copies, definitions_only=step == "processing")
    if step == "processing":
        from skillflow.processing.generation.material import (
            COVERAGE_MARKER, fit_processing_prompt, render_processing_material,
        )
        texts = {key: value if isinstance(value, str) else compact_json(value)
                 for key, value in documents.items()}
        material = {"documents": texts, "cfg": display_cfg, "runtime_contract": runtime_contract}
        notice = ""
        if repair_context is not None:
            material["repair_context"] = repair_context
            notice = ("Return one COMPLETE replacement fragment for the CURRENT CFG and Task version. "
                "repair_context.source_rechecks identifies where to recheck, not the permitted output subset. "
                "Preserve every still-supported record. repair_context.previous_fragment is reference material, "
                "not an implicit merge or a source of current coordinates. Only an explicitly requested "
                "structural correction uses the replacements envelope.\n")
        previous = [notice + render_processing_material(material)]
    else:
        from skillflow.common.llm.sections import render_fragment_material
        material = {"documents": documents, "cfg": display_cfg}
        if isinstance(documents["processing"], dict):
            from skillflow.processing.assembly.fragments import split_processing_notes
            facts, observations = split_processing_notes(documents["processing"])
            material["documents"] = {"processing": facts}
            if task is not None and observations:
                material["task_observations"] = observations
        if step == "sensitivity" and isinstance(documents["processing"], dict):
            from skillflow.processing.sensitivity.entries import entry_catalogue
            material["entry_catalogue"] = entry_catalogue(cfg, documents["processing"])
        if task is not None:
            material["task"] = task
        if step == "task-correspondence" and isinstance(documents["processing"], dict):
            from skillflow.processing.generation.response import expression_reference_view
            from skillflow.task.correspondence.inheritance import output_sites
            material["expression_references"] = expression_reference_view(documents["processing"])
            material["output_sites"] = output_sites(cfg, facts, copies)
        notice = ""
        if invocation_view:
            from skillflow.processing.assembly.invocations import GUIDE, invocation_material
            material["cfg"], material["documents"]["processing"] = invocation_material(
                display_cfg, facts, copies, entries=material.get("entry_catalogue"))
            notice = GUIDE
            if step == "sensitivity":
                notice += ("The ingress view shows reads, calls, entries and their contexts only. "
                           "No CFG successors shown. Use actual entry_catalogue IDs and access IDs.\n")
        if repair_context is not None:
            material["repair_context"] = repair_context
            notice += ("Return one COMPLETE replacement fragment for the current stage inputs. "
                "Review targets identify where to recheck, not the permitted output subset. Preserve every still-supported record. "
                "The old fragment is reference material, not an implicit merge or a source of current coordinates. "
                "Only an explicitly requested structural correction uses the replacements envelope.\n")
        previous = [notice + render_fragment_material(step, material)]
    common = ("Return only the requested compact JSON semantic fragment. There is no whole-analysis failure outcome. "
        "Submit supported declarations and specific source-located unresolved relationships. "
        "The program assembles annotation; never repeat another owner's fields, Task text, code, internal IDs or pass ledgers. "
        "Use existing CFG IDs and explicit processing coordinates; do not match calls by adjacency or arguments. "
        "Interpretations and reasons use English; source and quotes retain their original language. "
        "Source evidence is a citation, not proof of semantic completeness.\n" + BOUNDARY_GRANULARITY)
    necessity = NECESSITY_EXAMPLE if step == "task-correspondence" else ""
    if step == "task-correspondence":
        necessity += ("\nFor a constraint condition or success, choose a source-supported Boolean expression from the supplied "
            'expression_references and copy its target exactly. Inline expressions belong to slot={"kind":"self"}, '
            "even when the operation produces a Boolean output. The output slot and a path ending in "
            "expression/expression do not reference that expression. Do not invent a missing predicate or choose an unrelated one.\n"
            "Receiver restrictions belong in realization constraints. A task-scope forbid_information may reference an "
            'existing acquired collection local with path=[{"kind":"each"},"access_token"]; it does not require a lexical for_each. '
            "A sensitivity label alone does not encode a receiver prohibition. Use actual field names and source support.\n")
    coverage = ""
    if definitions and not invocation_view:
        common += ("Each CFG same_as uses the referenced definition with the listed ports. Follow this block's "
                   "own edges for its invocation path and control targets. Block keys are block IDs. "
                   "For copies and generated transfers a port string is a result identifier. "
                   "In processing documents same_as repeats the referenced rule. Use each instance's own ID, "
                   "ports, path and control edges. Treat local_summary_gap as a call to summarize here. "
                   "Preserve the known dependencies and effects and scope missing evidence to that call.\n")
    if step == "processing":
        from skillflow.processing.compiler.controls import program_processing_controls
        from skillflow.processing.binding import deferred_ports
        generated = program_processing_controls(cfg, files)
        bound = deferred_ports(cfg)
        if bound:
            generated = set(generated) | bound
            common += ("A definition_call binds only the ordered arguments and returns of the named local function. "
                       "The program connects it and private definition_formals on each invocation. "
                       "Give the body rules once. Keep actual effects, failures and state changes inside that body.\n")
        if any(ir["metadata"].get("origin_ref") for b in cfg["blocks"].values() for ir in b["instructions"]):
            common += ("Use the cited source and ordered operands for each rule. A generic value or other "
                       "instruction can perform a real read, external call or write. Its placeholder opcode "
                       "does not classify its semantics. Express the actual effects. For protected_action "
                       "supply the successful Unit and ordinary result only. The program generates failure "
                       "cases and binds the error result. Use the same rules for code and prose.\n")
            from skillflow.cfg.construction.instructions import ACTIONS
            common += ACTIONS + "\n"
        ids = [ir["id"] for block in cfg["blocks"].values() for ir in block["instructions"]]
        if definitions:
            ids = [key for key in ids if key not in generated and key not in copies]
            common += ("The CFG view shows source definitions with their adjacent edges. Blocks made entirely "
                       "of generated transfers or repeat invocations are omitted. Named edge endpoints are valid "
                       "control targets even when their blocks are omitted.\n")
            generated = {ir["id"] for block in display_cfg["blocks"].values()
                         for ir in block["instructions"] if ir["id"] in generated}
        coverage = (COVERAGE_MARKER + "Supply one executable Unit or UnitSequence in ir_semantics for every current "
            "CFG instruction, including dispatch and return, except the program-filled IDs and instantiated copies listed below. "
            "Write each template once. Include terminators even without outputs. A missing record is a correction error. "
            "Repetition, a complex formula or unknown library internals never excuse skipping an owner.\n"
            "REQUIRED_IR_IDS\n" + compact_json(ids) + "\n")
        if copies and not definitions:
            coverage += ("These local invocation IDs reuse their source units. Omit the keys. Supply the "
                         "template IDs (values) once unless already program-filled. Use the input indexes "
                         "of each invocation, never copy a first call's constant arguments to later calls. "
                         "Represent the real cache hit/miss, state, exception and return "
                         "paths. Each call executes independently.\nPROGRAM_INSTANTIATED_IR_IDS\n"
                         + compact_json(copies) + "\n")
        if generated:
            coverage += ("The program fills the control records listed below. Omit these IDs from your ir_semantics and gaps. "
                         "Supply every remaining owner in full. "
                         "For a protected operation with several source actions, bind each supported prefix action and its "
                         "actual intermediate value in source order. Assign the final protected group to the action it executes. "
                         "Localize earlier failure timing or unavailable versions when the output interface cannot represent them.\n"
                         "PROGRAM_FILLED_IR_IDS\n" + compact_json(sorted(generated)) + "\n")
    output = common + necessity + coverage + "FRAGMENT FORMAT\n" + _fragment_format(step)
    if repair_context is not None:
        output += ("\nWrite each current IR, declaration and requirement record on its own physical line, "
                   "using the existing table and owner keys. Keep each shared_values definition on its own line.")
    prompt = _render(_ROLES[step], "\n\n".join(previous), global_requirements, packet, _pre_submit(output, step, self_check))
    return fit_processing_prompt(prompt) if step == "processing" else prompt


def _fragment_format(step):
    from skillflow.processing.assembly.records import fragment_adapter
    from skillflow.processing.assembly.fragments import fragment_contract_rules
    if step == "sensitivity":
        from skillflow.processing.sensitivity.entries import EntryLabels, instructions
        return render_prompt_format(EntryLabels.model_json_schema()) + "\n" + instructions()
    if step == "processing":
        from skillflow.processing.generation.prompts import processing_format
        return processing_format()
    return (render_prompt_format(fragment_adapter(step).json_schema()) + "\n"
            + fragment_contract_rules(step) + "\n" + phase_examples(step))

"""Generate the flow, the ordered instruction graph and local corrections."""
from skillflow.common.llm.instructions import _ROLES, _pre_submit, _render, _working_documents
from skillflow.common.llm.prompt_format import render_prompt_format
from skillflow.common.llm.revision_slots import slot_wire_instructions
from skillflow.common.source.abstraction import BOUNDARY_GRANULARITY
from skillflow.common.source.packet import source_packet


def build_flow_prompt(*, files, global_requirements, self_check=False):
    """The new entry retains a short flow, without a whole-run failure branch."""
    from skillflow.cfg.construction.instructions import ACTIONS
    output = ("Return a short English Markdown flow document with exact frozen file/line references. "
              "For each independent entry use: Given (inputs and assumptions), Steps (ordered actions, "
              "recipients and failure exits), Results (values and state versions), Unknowns (specific missing links). "
              "Identify shared definitions once. Do not copy code or give hidden reasoning.\n" + ACTIONS
              + "\n" + BOUNDARY_GRANULARITY)
    return _render(_ROLES["flow"], "None.", global_requirements, source_packet(files), _pre_submit(output, "flow", self_check))


_ACTION_GUIDANCE = (
    "Group consecutive pure calculations with no independently used intermediate or intervening effect "
    "as one source-located value action. Processing will relate its visible output fields to inputs. "
    "Choose a source-action role by its effect, not by the presence of parentheses. "
    "Use call for an actual tool or remote interaction. When source proves a local computation "
    "such as a built-in collection length, use value and retain its actual operands. "
    "Represent a source-proven process exit as a terminating path with its exit value, with no response or "
    "successor. Its actual terminating instruction owns the exit action exactly once; do not also list that "
    "same sys.exit in a preceding print or formatting instruction. Local decoding or status checks retain their actual result, conditions and exceptional routes "
    "without introducing a second receiver for an existing response. "
    "Use deliver once for a visible print, with no response. "
)
SOURCE_OPERATION_ROLE_GUIDANCE = _ACTION_GUIDANCE + (
    "Use call with local_entry for a local function, even for a pure helper. Keep its effects inside "
    "the definition. One value operation can express a whole pure function body. "
    "For one source call with a conditional argument, evaluate the alternatives, merge the argument "
    "by metadata.transfer_predecessors and call once. Preserve evaluation order, receiver, argument count, "
    "omission vs undefined, separate call sites, conditional execution and exception routes. "
    "A protected local call needs a reachable throw in its definition or a nested callee. "
    "Preserve the exact tested value. For format(items) || fallback, derive the scalar and test it "
    "within one value action. If it gates an effect, expose that scalar to the branch. "
    "A collection count cannot stand in for the result. "
    "If failure stops later observable work, route it past that work even without a local catch. "
    "Include blocking steps such as initialization, handle construction, directory access or creation, "
    "ordinary member access on a possibly absent value, and serialization. Keep effects already completed. "
    "Failures before and after a request may share one throw exit when they reach the same handler. "
    "Processing distinguishes which effects occurred. "
    "Share propagation exits only when they carry the right raised value on every path. "
    "Order top-level initialization by actual imports. Connect module bodies by ordinary jumps, "
    "using local_entry only for calls to declared functions. Keep a distinct end for each module before "
    "direct-execution-only work. Keep public functions as separate entries. Initialization state "
    "is connected by the compiler. Preserve choices that control defaults, omitted members, "
    "acquisitions and visible effects in the executable operations or branches. "
    "Keep unknown dependencies or effects explicit and source-located.\n"
)


def build_graph_facts_prompt(*, files, documents, global_requirements, self_check=False):
    from skillflow.cfg.construction.instructions import GUIDE, inventory
    return _render("Describe the ordered control and data flow of the entire frozen Skill.",
        _working_documents(documents, ("flow",)) + inventory(files),
        global_requirements, source_packet(files), _pre_submit(GUIDE, "cfg", self_check))


def build_graph_updates_prompt(*, files, plan, revision_slots=True):
    from skillflow.cfg.construction.correction import GRAPH_UPDATES_SCHEMA
    from skillflow.common.llm.sections import render_fragment_material
    output = "GRAPH UPDATES FORMAT\n" + render_prompt_format(GRAPH_UPDATES_SCHEMA)
    from skillflow.cfg.construction.facts import (
        BLOCK_KIND_RULES, GRAPH_FACTS_SCHEMA, OUTCOME_DISPATCH_RULES,
    )
    output += ("\nFor kind=function_body supply one nonempty Block[] per slot. Use the exact target as "
               "the entry ref. For a missing function include the complete body with its real parameters. "
               "Bind nested calls via existing_entries or the other slots' targets. For an existing "
               "body in old_value return only changed and new blocks by ref. Unchanged blocks are kept. "
               "Add a missing throw at the failing operation with outcome_dispatch and a return exit "
               "with metadata.completion=throw carrying the raised value if used. Keep success separate.\n")
    output += ("\nFor kind=field use the exact value type at slot.path in GraphFacts below. "
        + BLOCK_KIND_RULES + "\nFor kind=action_region return a NONEMPTY ARRAY of Block. "
        "Separate the acquisition from its consumers using sequential jumps, updating the dependent "
        "operands together. Preserve input order, actions, constraints, external result ports and the "
        "original exit on the last block. Cite source for changed operations.\n"
        + (OUTCOME_DISPATCH_RULES + "\nFor kind=outcome_targets give only {on_return:<existing target>, "
           "on_throw:<other existing target>}. Read the physical source to assign both roles. The program retains "
           "the producer, live data operands, constraints and source.\n")
        + render_prompt_format(GRAPH_FACTS_SCHEMA))
    from skillflow.cfg.construction.entries import ENTRY_OCCURRENCE_RULES
    output += ("\n" + ENTRY_OCCURRENCE_RULES + "\nAn occurrence_region accepts one Block[] keyed by ref. "
               "Return only changed and new blocks. The program retains every omitted block. New local refs "
               "use the slot's new_block_prefix. Reconnect the actual argument producers, selector arms and "
               "uses within the supplied boundary.\n")
    from skillflow.cfg.construction.calls import CALL_RULES
    output += ("\n" + CALL_RULES + " For a call_region return only changed Block[] rows at the listed call, "
               "parameter, return and consumer sites. Correct a predecessor binding in the named caller's "
               "parameter row, using its actual argument versions in source order. Keep the existing physical "
               "source and child action spans. Normal and exceptional continuations use CFG edges.\n"
               + SOURCE_OPERATION_ROLE_GUIDANCE)
    if revision_slots:
        output += "\n" + slot_wire_instructions("updates", "slot_id")
    return _render("Supply only the listed corrections to graph facts.",
        render_fragment_material("cfg", {"scope": plan}),
        "Inputs, outputs, conditions and effects at the region boundary are frozen. Check the complete source. "
        "Return updates only for facts supported by the source. Leave unsupported slots unfilled; never rewrite "
        "the graph, change an unlisted slot, or invent an effect.",
        source_packet(files), output)

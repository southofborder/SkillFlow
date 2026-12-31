"""Validate the three isolated annotations and assemble their shared representation."""
from copy import deepcopy

from pydantic import ValidationError

from skillflow.cfg.ir.references import cfg_instructions
from skillflow.common.source.evidence import json_pointer, resolve_pointer
from skillflow.common.validation import StructuralValidationError, schema_error, structural_error
from skillflow.processing.assembly.correction import _records
from skillflow.processing.assembly.records import (
    _base_wire, _checkable_records, _kind, _operation, _parse, _reindex_diagnostics,
    _sensitivity_evidence,
)
from skillflow.processing.compiler.controls import (
    _prefer_source_projections, _processing_probe, assemble_outcome_dispatches,
    program_processing_controls,
)
from skillflow.processing.generation import response as flat
from skillflow.processing.sensitivity.response import ScopedSensitivity
from skillflow.task.bindings import bound_return_values, realization_coverage
from skillflow.task.correspondence.inheritance import _definition_goals, _purpose_slots, output_sites


FRAGMENT_RULES = {
    "processing": {
        **flat.PROCESSING_RULES,
        "typed_dispatch": "For a CFG terminator with metadata.outcome_dispatch, its producer owns the cases. "
            "Use the producer's actual output indexes. For a two-port read returning value or exception, "
            "put the read and yield in the return case, and raise the actual exception in the throw case. "
            "For a request, describe the supported send, response and pre/post-send alternatives in their own cases. "
            "An unknown exception message does not erase a known request. The dispatch row itself can be omitted. "
            "The program derives it from the CFG without an additional branch operation. Where the graph provides "
            "python_argument_defaults, direct argument snapshots already apply the stated default on omission. "
            "A generated python_handler_merge and its admission dispatch use the source handler class and the actual "
            "incoming exception. The program supplies their processing rows when omitted.",
        "source_action_bindings": "Use ordered metadata.source_actions. For a single action the program binds its operations and outputs. A composite IR supplies action_bindings:{ref:[path,...]} partitioning every IR-relative operation, case guard/condition, throw disposition, yield, raise, outcome, loop collection, returns, output_bindings and [terminator] for dispatch/return. One protected outcome group and all of its cases belong to the same source action. Example paths: [segments,0,ops,1], [segments,1,outcome], [segments,1,cases,0,yield]. A legacy CFG may supply its source-located inventory. Own sys.exit at its actual terminating instruction, not also the preceding print/format; use [terminator] there and do not invent a response or public output. Preserve supported facts and localize missing value/effect precision.",
        "processing_coverage": "No Task demands or sensitivity fields belong in processing. A gap cannot replace a rule. Reserve processing_gaps for specific precision limits on an existing record. Name affected output indexes, locations or control. Keep documentation conflicts, missing promised actions and policy questions for Task correspondence. A dynamic address is still a known computation. Follow the path operands and preserve completed effects before a failure. Distinguish external reads from explicit call arguments. If the algorithm is opaque, model its field dependencies and actual effects. Mark only unsupported detail uncertain. Never invent constants, dummy results or effects to fill a slot. Use shared_values for repetition.",
        "entry_acquisition": "Bind each caller argument to the matching output of its own source occurrence. A direct context input snapshot can implement receive. For optional_context_inputs, bind the snapshot before testing its immutable result for omission, null or an empty value. Use a real packet read and its actual projections when the source supplies one object. Preserve known reads and sibling outputs with their existing operations; record all known input influences even when the acquired value is unknown. Cite module initialization at its own execution site.",
    },
    "task-correspondence": {
        "observation": (
            "For each sealed promise in prose or code, fix its recipient, condition and outcome. "
            "Locate the actual Deliver or Mutate in this invocation. Bind content at the recipient's return, "
            "consumed input or promised state. An internal helper return reaches the caller. Keep the helper's "
            "own public obligations separate. A copied member proves carriage only. Justify each batch field "
            "from the batch promise itself."),
        "receiver_facts": (
            "For each name in this promise's facts, put fact=<that exact name> on its field goal(s) "
            "at this recipient under this condition. A single unrelated leaf cannot discharge a missing "
            "fact. Bind decisions to truth or the actual deciding value. Presence distinguishes only "
            "absent from present. Do not add content to a count-only or presence-only promise. "
            "Only for facts already recoverable by this recipient, cite reviewed.known={name: "
            "{file,start_line,end_line,reason}} on this input. Other readers need their own evidence. "
            "When a component at reviewed.path must convey exactly another promise's result, you may "
            "use inherit=<that requirement ID> and justify the same purpose. The program can reuse its "
            "definition-scoped return fields only through unchanged values. output_sites.components lists "
            "[path, definition return IR, source path] aliases, including nested ones. A shared origin "
            "alone is insufficient. For a subset give this reader's fields directly."),
        "select_fields": (
            "Use these cues together, including for observations written in plain language.\n"
            "  Value: select the actual business value at its path. Value(`profile`) names the value itself. "
            "Presence plus a child verdict cannot stand for a record. Bind its value when intact content is "
            "promised. For selected fields use their own paths. For an unclear scope keep supported goals and "
            "set remainder=unresolved only at that subtree, even if its siblings are independent. "
            "Check two records with equal verdicts but different details. Apply the same distinction to a "
            "saved copy of this result. Do not invent a replacement or a coarser value to justify cutting a field.\n"
            "  Decision: select the smallest result properties distinguishing all promised outcomes. "
            "A Boolean flag can use truth. A multi-way code may need value. The presence of an error key can "
            "distinguish failure even with empty text if success lacks that key. Require error text only when promised.\n"
            "  Collection: select the necessary members with each, count with cardinality. Account separately "
            "for identity, pairing, order, repetitions and empty input where promised. Count cannot encode order.\n"
            "  Record: bind each promised component's contents, including the values in its rows. "
            "Use presence for a required container or key and shape only for a required set of keys. "
            "Two reports with identical keys and different business values must remain distinguishable. "
            "A missing distinction is a local gap."),
        "sufficiency": (
            "Could two results look identical to this recipient yet require different decisions? Bind the missing "
            "distinction or state the gap. Test each proposed goal by what the recipient would lose without it. "
            "Use prior knowledge only with evidence this recipient can recover the fact for this occurrence. "
            "Explain the recovery in reason. A separate reader may lack the caller's inputs. A hidden branch "
            "does not inform the recipient. Keep one jointly sufficient representation where alternatives exist."),
        "selection": (
            "For positional columns in rows put reviewed at the table path, separately for each requirement "
            "and component. For [section,rows,each,values,0] the table path is [section]. "
            "Add selection={basis,identity,aligned}. In basis explain which business differences require these "
            "measurements and why omitted measurements add none. In identity identify the bound labels, "
            "the guaranteed mapping to known positions, or why positions themselves are promised. "
            "A requested order alone cannot establish the response order. Try swapping labels, then varying "
            "one omitted column. Select neither column zero nor every column just because of the layout. "
            "Set aligned=true only if this reader can associate the selected values with their subjects. "
            "A promised list of names needs its own fact. For a label used only to locate a value, "
            "use identifies=<that fact> instead of fact, at the same port. With aligned=true this asserts "
            "the same slot in both projections. Cite the guarantee in identity. Otherwise preserve both "
            "candidate labels and values with each, aligned=false and upper_bound=true. "
            "A bound does not certify necessity. "
            "For saved results check what this reader can recover independently of the caller."),
        "seed_boundary": (
            "The program follows data, signature and control dependencies. Ordinary internal computations "
            "belong in bindings as evidence if useful. Never seed their operands, intermediate results or "
            "responses just to reproduce an output. For an independently required action, state, prohibition "
            "or procedure, bind its own goal or constraint and cite that separate obligation in reason. "
            "Keep these obligations even if the returned data would be unchanged."),
        "complete_content": (
            "A value goal includes every descendant. For an entire object, collection, original text or bytes, "
            "identify the applicable complete_basis in this requirement. Apply it only to the precise information "
            "and recipient it covers. All items need not mean all their attributes. Without that commitment bind "
            "the observed members and necessary structure. A scalar member needs no complete_basis. "
            "A general save helper encodes what its caller supplies. Judge what the caller must supply from "
            "that invocation's purpose, separately from a direct intact archive request."),
        "realization_coverage": (
            "One realization per Task requirement_id with bindings, supported constraints and local gaps. "
            "If two duties share a value, give each its own supported goal at the same exact port and path. "
            "Matching active observations share a proof. State any remaining gap. Preserving a path value "
            "cannot prove that its components follow a required naming format. "
            "Preserve the conditions on each duty. Keep every independently supported action and payload field demand even when another part is unresolved. "
            "A gap names the missing binding and consequence. "
            "task_observations are processing notes. Resolve conflicts against the sealed Task. "
            "Bind the normal return input port (side=input, index) only to locate the result. "
            "Other bindings and gaps alone do not seed demands. Put content goals in demands on normal return "
            "inputs or structured arguments, or in operation_demands for the actual receiving operation."),
        "bound_port": (
            "When a realization has exactly one binding and it selects a CFG input, you may omit target from "
            "that requirement's instance-level field demands. The program fills that input before validation. "
            "Use explicit targets for multiple bindings, actions, expected references and definition scope. "
            "Always specify the target in reviewed and operation_demands."),
        "purpose_coverage": (
            "Use output_sites to check recipients and returns. Each via pair is [local argument IR, delivery IR] "
            "for an actual invocation of the helper. Check its condition and payload source in the CFG. "
            "An invocation alone establishes neither execution nor a purpose. "
            "For each return or delivered payload, check ALL applicable requirements together. "
            "Record the joint remainder once per range in a relevant realization.reviewed. When separate "
            "requirements select columns here, give each its own selection evidence. Use the same input as the goals "
            "(return, structured argument before encoding, or operation slot={kind:input,index:N}). "
            "Use path=[] for the entire reviewed input or the enclosing subtree path for a partial review. "
            "Review the range containing the siblings, not just the selected leaves. "
            "Use remainder=independent when the listed observations jointly suffice for this receiver, mode and outcome. "
            "Explain why the rest serves no additional Task purpose. An independent complement without content "
            "goals stays open. Only when the whole range has an evidenced absence of use, set content=none "
            "on that review and explain why even an empty payload suffices. "
            "Use remainder=unresolved for the precise range where a purpose or its binding is unclear. "
            "An omitted review leaves that range open. Silence alone proves nothing. "
            "The program separately checks signatures, dependencies and effects. An independent remainder "
            "supplies no positive goal."),
        "operation_reference": "An operation target names an existing instruction_id and complete operation_path using string keys and integer indexes. Use one operation_demands record per operation. input(index) in an operation demand selects that operation's consumed slot; output selects its output; action/self selects the action. On call, output means response and input/self means request. Constraint phase may be request or response only on call and defaults to request.",
        "delivery_purpose": (
            "Bind each required delivery with self/action. Keep content separate from routing and naming. "
            "Bind the minimum business fields ONCE on the actual return input, including per-member fields "
            "of a batch. Use the return even when the values are constructed internally. "
            "Each same_value pair on a return is [local argument IR, input index] receiving that exact value. "
            "When this invocation must save that result, put content=result on reviewed for that argument "
            "and explain the shared promise. The program copies its return observations into this recipient. "
            "If every invocation archives this same report, set scope=definition on that review at the "
            "representative argument. Each copy must match its own local return. "
            "List only additional duties here. Different audiences or subsets need their own field goals. "
            "For a save without a matched return, give its minimum fields directly. "
            "Keep optional facts conditional. A return goal alone cannot protect the file. "
            "Review business data and storage wrapper separately. Justify each wrapper value for this reader. "
            "A missing context field cannot be supplied by unrelated diagnostics. Localize that gap. "
            "A generic helper writing supplied data intact does not require all fields on automatic saves. "
            "When only a particular collection or variant is promised intact, bind that exact path "
            "under its recipient and mode. Keep sibling and wrapper fields separate. "
            "Check the actual argument for each via pair, including composite results. "
            "Give each promised field once at its recipient input or on the structured value before encoding. "
            "For a helper forwarding an argument to a unique delivery, use the actual caller input and field path. "
            "The program follows copies, projections and wrapping. Do not repeat these goals at intermediate ports. "
            "If several recipients share that value, bind each content requirement to its own actual delivery. "
            "Bind conditional fields in the applicable case only. If the field or outcome cannot be located, "
            "record that specific gap. Require exact text only when promised."),
        "scope": (
            "Map each mode named in condition to its actual output_sites, including standalone entries and "
            "nested calls. Check other_definitions at the same recipient independently. The first site lists "
            "the peers once. Explain applicability "
            "in bindings.reason and give a goal at each applicable site or a local gap. A filter can select "
            "the input records without grouping their results. "
            "demands, individual operation goals and reviewed each default to scope=instance independently. "
            "Use scope=definition only with a reason establishing the same obligation or remainder for EVERY "
            "invocation at that port or operation and case. Make each universal goal explicit just once. "
            "Caller-specific goals and CFG goals with expected references require instance scope. "
            "Compare the selected entry, business mode and outcome before reusing a definition. "
            "A full export and a summary can share one helper. Use the distinct actual argument sites "
            "for their different content goals and reviews, even if the write action is universal. "
            "output_sites lists representative definitions. Use the actual instruction_id for a specific call."),
        "target_forms": (
            'Use CFG coordinates in bindings: {"instruction_id":"ir_id","path":[]} for the instruction '
            'or {"instruction_id":"ir_id","side":"input","index":0} for its actual CFG port. '
            "A block uses block_id and path, the graph uses path alone. Keep operation_path and slot "
            "in operation demands or recipient reviews. An operation input index need not be a CFG port index. "
            "Action/constraint events must select a real instruction or atomic operation, not a block or prose constraint."),
        "constraint_expression": "A constraint condition/success references one existing normalized Boolean expression from processing, not arbitrary IR text, an operation without expression, or prose. Do not invent an expression or implicit truth conversion. Element-scoped references remain in that exact existing member scope.",
        "constraint_selectors": "Constraint event lists are distinct and cannot contain both an instruction and its child operations. Instruction events use path=[]; operation events use slot=self. Receiver location IDs are distinct and exist. at_most supplies success exactly when unit=success; unit=attempt omits it. Element scope names its existing for_each and cannot refer to another member scope.",
        "demand_paths": "value, presence, cardinality, shape, truth and action preserve different properties. Cardinality does not require all member contents; whole acquisition does not imply whole necessity. Field/index prefixes and each select actual nested members (rows -> each -> keys); repeated each selects corresponding nested collection levels, never a literal '*' field. Preserve scope and recipient. Do not move a selector, add processing or widen to whole content to bypass an unsupported relation.",
        "demand_evidence": "Use actual source evidence for requirements/gaps. expected names a supported original-value relation, not a transformation, conditional computation or substitute for a real operation. Different receivers need their own supported demands; a shared requirement ID does not copy necessity across sinks.",
    },
    "sensitivity": {
        "sensitivity_scope": "instruction_id must name modeled processing. scope_path is [] or [segments,index] selecting its existing for_each. case_path, when present, selects an exact existing [segments,index,cases,index] or [segments,index,body,index,cases,index] and stays in scope_path. Use that candidate's authored local name; private compiled names are generated.",
        "sensitivity_value": "Use existing input/local values with valid indexes and lexical scope. Do not refer to an unmodeled IR, another occurrence or a missing case local. Duplicate declarations in the same scope are invalid. Sensitive field/member ranges label the actual selected value, not every dependency or recipient.",
        "evidence_inheritance": flat.PROCESSING_RULES["evidence_inheritance"],
        "sensitivity_ownership": "Declare only sensitivity and its source support. Do not change processing, Task or demands. Possible/derived influence is not evidence of plaintext containment; no declaration does not prove nonsensitivity.",
    },
}


def fragment_contract_rules(kind):
    """Render only this owner phase's cross-field rules, alongside its real schema."""
    return "APPLICATION RULES (not response fields)\n" + "\n".join(
        f"- {name}: {description}" for name, description in FRAGMENT_RULES[_kind(kind)].items())


def _fragment_error(kind, value, diagnostics):
    """Attach stable owner/record/current-value context without rewriting input."""
    from skillflow.common.llm.recording import canonical_sha256
    records, seen, rows = _records(kind, value), set(), []
    for diagnostic in diagnostics:
        row = deepcopy(diagnostic)
        context = row.setdefault("context", {})
        context.setdefault("fragment", kind)
        for pointer in sorted(records, key=len, reverse=True):
            if row["path"] == pointer or row["path"].startswith(pointer + "/"):
                context.setdefault("record_id", pointer)
                break
        if "current" not in context and row["path"]:
            try:
                current = resolve_pointer(value, row["path"])
            except (KeyError, IndexError, TypeError, ValueError):
                context.setdefault("present", False)
            else:
                context.setdefault("present", True)
                if current is None or isinstance(current, (bool, int, float)) or isinstance(current, str) and len(current) <= 200:
                    context["current"] = current
                else:
                    context.setdefault("current_type", type(current).__name__)
                    if isinstance(current, (dict, list, str)):
                        context.setdefault("current_length", len(current))
        identity = canonical_sha256(row)
        if identity not in seen:
            rows.append(row)
            seen.add(identity)
    return StructuralValidationError(rows)


def split_processing_notes(processing):
    """Only notes with an execution footprint can limit propagation.

    Keep the complete original step. Unscoped observations travel to Task
    correspondence, where the source and requirements can be compared.
    """
    scoped, observations = [], []
    for note in processing.get("processing_gaps", []):
        if (note.get("unmodeled") or note.get("outputs") or note.get("locations")
                or note.get("control") or note.get("origin") == "validation"):
            scoped.append(note)
        else:
            observations.append(note)
    return ({**processing, "processing_gaps": scoped} if observations else processing), observations


def _wire(processing, correspondence, sensitivity, cfg, *, task=None):
    wire = _base_wire(processing)
    wire["realizations"] = deepcopy(correspondence.get("realizations", []))
    wire["demands"] = deepcopy(correspondence.get("demands", []))
    origins = {"/ir_semantics": {"fragment": "processing", "path": "/ir_semantics"},
               "/locations": {"fragment": "processing", "path": "/locations"},
               "/processing_gaps": {"fragment": "processing", "path": "/processing_gaps"},
               "/expressions": {"fragment": "processing", "path": "/expressions"},
               "/realizations": {"fragment": "task-correspondence", "path": "/realizations"},
               "/demands": {"fragment": "task-correspondence", "path": "/demands"}}
    observations = {r["id"] for r in (task or {}).get("requirements", ()) if r.get("observation")}
    if not observations:
        for r, b, goal in bound_return_values(cfg, wire["realizations"], wire["demands"]):
            origins[json_pointer("demands", len(wire["demands"]))] = {
                "fragment": "task-correspondence", "path": json_pointer("realizations", r, "bindings", b)}
            wire["demands"].append(goal)
    # Empty program-owned containers locate omitted declarations for review;
    # they are neither model-written pass records nor nonsensitivity claims.
    for ir, spec in wire["ir_semantics"].items():
        scopes = [(spec, [])] + [(segment, ["segments", i])
            for i, segment in enumerate(spec.get("segments", [])) if segment.get("kind") == "for_each"]
        for scope, path in scopes:
            scope.setdefault("sensitivity", [])
            origins[json_pointer("ir_semantics", ir, *path, "sensitivity")] = {
                "fragment": "sensitivity", "path": "/declarations"}
    seen, universal = set(), []
    legacy = []
    for i, goal in enumerate(wire["demands"]):
        scope = goal.pop("scope", None)
        if scope == "definition":
            universal.append((goal["target"], goal, json_pointer("demands", i)))
        elif scope is None and goal["requirement_id"] not in observations:
            legacy.append((i, goal))
    for i, record in enumerate(correspondence.get("operation_demands", [])):
        key = record["instruction_id"], tuple(record["operation_path"])
        if key in seen:
            raise structural_error("operation_demands_duplicate", f"/operation_demands/{i}", "use one demand record per existing operation")
        seen.add(key)
        try:
            operation = _operation(wire, record["instruction_id"], record["operation_path"])
        except StructuralValidationError as error:
            raise StructuralValidationError([{**row, "path": f"/operation_demands/{i}/operation_path"} for row in error.diagnostics]) from error
        operation["demands"] = deepcopy(record["demands"])
        for j, goal in enumerate(operation["demands"]):
            if goal.pop("scope", "instance") == "definition":
                universal.append((record, goal, json_pointer("operation_demands", i, "demands", j)))
        pointer = json_pointer("ir_semantics", record["instruction_id"], *record["operation_path"], "demands")
        origins[pointer] = {"fragment": "task-correspondence", "path": f"/operation_demands/{i}/demands"}
    reviews = []
    for r, row in enumerate(wire["realizations"]):
        for i, review in enumerate(row.get("reviewed") or ()):
            target = review["target"]
            source = json_pointer("realizations", r, "reviewed", i)
            if "operation_path" not in target:
                from skillflow.cfg.ir.references import resolve_cfg_target
                try:
                    resolve_cfg_target(target, cfg)
                except ValueError as error:
                    raise structural_error("purpose_target", source + "/target", str(error)) from error
            else:
                op = _operation(wire, target["instruction_id"], target["operation_path"])
                if target["slot"]["index"] >= _purpose_slots(op):
                    raise structural_error("purpose_target", source + "/target", "Select an actual payload or encoder input.")
            if review.get("scope") == "definition":
                reviews.append((r, review, source))
    if universal or reviews:
        _definition_goals(wire, cfg, universal, origins, reviews, legacy)
    from skillflow.task.correspondence.observations import bind_results, retain_shared_bindings
    if observations:
        from skillflow.task.correspondence.validation import (
            bind_components, column_bounds, retain_identifiers,
        )
        requirements = {r["id"]: r for r in task["requirements"]}
        selections = retain_identifiers(wire, requirements)
        bind_components(wire, cfg, universal, origins, requirements, selections)
    bind_results(wire, cfg, origins)
    if observations:
        column_bounds(wire, requirements)
        retain_shared_bindings(wire, task, correspondence.get("operation_demands", ()))
    for i, record in enumerate(sensitivity.get("declarations", [])):
        pointer = json_pointer("ir_semantics", record["instruction_id"], *record.get("scope_path", []))
        try:
            scope = resolve_pointer(wire, pointer)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise structural_error("sensitivity_scope", f"/declarations/{i}/scope_path", "scope is absent from the supplied processing") from error
        if record.get("scope_path") and scope.get("kind") != "for_each":
            raise structural_error("sensitivity_scope", f"/declarations/{i}/scope_path", "member sensitivity requires an existing for_each")
        values = scope.setdefault("sensitivity", [])
        origins[pointer + f"/sensitivity/{len(values)}"] = {"fragment": "sensitivity", "path": f"/declarations/{i}"}
        values.append({**{key: deepcopy(value) for key, value in record.items() if key not in {"instruction_id", "scope_path"}},
                       "evidences": _sensitivity_evidence(record, processing, i)})
    return wire, origins


def _project_errors(error, origins, kind=None):
    rows = []
    for diagnostic in error.diagnostics:
        row = deepcopy(diagnostic)
        for prefix in sorted(origins, key=len, reverse=True):
            if row["path"] == prefix or row["path"].startswith(prefix + "/"):
                origin = origins[prefix]
                row["path"] = origin["path"] + row["path"][len(prefix):]
                row.setdefault("context", {})["fragment"] = origin["fragment"]
                break
        if kind is None or row.get("context", {}).get("fragment", kind) == kind:
            rows.append(row)
    return StructuralValidationError(rows or error.diagnostics)


def validate_fragment(kind, raw, material, processing=None, *, validation_gaps=(), check_observations=False):
    """Return the submitted fragment; all normalization remains program owned."""
    return _validate_fragment(kind, raw, material, processing, validation_gaps=validation_gaps,
                              check_observations=check_observations)[0]


def _validate_fragment(kind, raw, material, processing=None, *, validation_gaps=(), processing_expansion=None,
                       check_observations=False):
    origins = {}
    try:
        return _validate_lowered(kind, raw, material, processing, validation_gaps=validation_gaps,
                                 processing_expansion=processing_expansion, origins=origins,
                                 check_observations=check_observations)
    except StructuralValidationError as error:
        if not origins:
            raise
        for row in error.diagnostics:
            if row["code"] == "expression_target_capability":
                continue  # Already addressed to the submitted expression.
            prefix = "/".join(row["path"].split("/")[:3])
            if prefix in origins:
                row["path"] = origins[prefix] + row["path"][len(prefix):]
                row.setdefault("context", {})["record_id"] = origins[prefix]
        raise


def _validate_lowered(kind, raw, material, processing=None, *, validation_gaps=(), processing_expansion=None, origins,
                      check_observations=False):
    """Share checked processing only within this validation/assembly operation."""
    from skillflow.common.source.files import task_source_files
    kind, diagnostics = _kind(kind), []
    files = task_source_files(material["source"]) if kind == "processing" else None
    explicit = material.get("explicit_task_outputs")
    if explicit:
        material = {k: v for k, v in material.items() if k != "explicit_task_outputs"}
    value = _parse(kind, raw, processing, diagnostics=diagnostics, cfg=material["cfg"],
                   unit_cache=material.get("unit_cache"), files=files, origins=origins)
    if kind == "processing":
        from skillflow.processing.contracts.limitations import unmodeled_ids
        from skillflow.processing.generation.correction import coverage_diagnostics
        from skillflow.processing.compiler.entries import (
            assemble_entry_transfers, bind_entry_snapshots, scope_entry_gaps,
        )
        expected = set(cfg_instructions(material["cfg"]))
        fixed = unmodeled_ids({"processing_gaps": validation_gaps})
        require_records = material.get("require_processing_records", False)
        claimed = set()
        # Omitted program transfers have no model record to correct. Include
        # their real rows before reporting unrelated schema/coverage failures.
        records = value.get("ir_semantics")
        gaps = value.get("processing_gaps", [])
        if isinstance(records, dict) and isinstance(gaps, list):
            from skillflow.processing.compiler.collections import ordered_traversals
            traversals = ordered_traversals(material["cfg"], files, records)
            generated = program_processing_controls(material["cfg"], files, traversals, owner=value)
            # Keep previous wire coordinates, including answers that put the
            # branch on the private value instead of the block terminator.
            for key in traversals.keys() & records.keys():
                records[key] = traversals[key]
            aliases = {k for k, row in traversals.items() if "segments" not in row}
            if aliases:
                gaps = [g for g in gaps if not (isinstance(g, dict) and g.get("instruction_id") in aliases
                        and g.get("control") and g.get("outputs") == [0]
                        and set(g) <= {"instruction_id", "reason", "evidences", "outputs", "control"})]
                value["processing_gaps"] = gaps
            if not diagnostics:
                _prefer_source_projections(records, generated)
            claimed = {g["instruction_id"] for g in gaps if isinstance(g, dict) and g.get("unmodeled")
                       and isinstance(g.get("instruction_id"), str)}
            missing = generated.keys() - records.keys() - claimed - fixed
            if missing:
                value = {**value, "ir_semantics": {**records, **{ir: generated[ir] for ir in sorted(missing)}}}
            if not diagnostics:
                from skillflow.processing.compiler.calls import instantiate_transfers
                value = instantiate_transfers(value, material["cfg"], fixed=fixed)
        if material.get("execution_bindings"):
            # These rows were already lowered and corrected in definition coordinates.
            # Only the assembled candidate can establish cross-invocation bindings.
            diagnostics.extend(coverage_diagnostics(value, expected, fixed_unmodeled=fixed, require_records=True))
            if diagnostics:
                raise _fragment_error(kind, value, diagnostics)
            return value, flat._processing_expansion(_base_wire(value), material, validation_gaps=validation_gaps)
        bind_entry_snapshots(value, material)
        entry_errors = []
        if not diagnostics:
            assembled = deepcopy(value)
            diagnostics.extend(scope_entry_gaps(assembled, material))
            assemble_entry_transfers(assembled, material, fixed=fixed)
            assemble_outcome_dispatches(assembled, material, fixed=fixed)
            from skillflow.processing.compiler.handlers import assemble_handler_transfers
            assemble_handler_transfers(assembled, material, fixed=fixed)
            if not diagnostics and assembled != value:
                invalid = coverage_diagnostics(assembled, expected, fixed_unmodeled=fixed, require_records=require_records)
                if not invalid:
                    try:
                        expansion = flat._processing_expansion(_base_wire(assembled), material, validation_gaps=validation_gaps)
                    except StructuralValidationError as error:
                        invalid = error.diagnostics
                    else:
                        return assembled, expansion
                # Report against submitted owners; relocated gap indexes
                # belong to the constructed candidate, not the reply.
                cfg_rows = cfg_instructions(material["cfg"])
                for i, gap in enumerate(value.get("processing_gaps", [])):
                    if gap not in assembled.get("processing_gaps", []):
                        ir = cfg_rows.get(gap["instruction_id"], {})
                        routed = ir.get("metadata", {}).get("outcome_dispatch") is not None
                        code = "outcome_dispatch_required" if routed else "entry_acquisition_required"
                        transfer = "outcome dispatch" if routed else "local entry transfer"
                        entry_errors.extend(structural_error(code, json_pointer("processing_gaps", i),
                            f"The source supports a {transfer}. Recheck the affected current record at "
                            + invalid[0]["path"] + ": " + invalid[0]["message"]).diagnostics)
        coverage = coverage_diagnostics(value, expected, fixed_unmodeled=fixed, require_records=require_records)
        if coverage and (diagnostics or require_records):
            # Request missing templates once. Copies are compiler-owned unless
            # the response itself supplied a claim for that specific copy.
            from skillflow.cfg.instantiation.templates import template_instances
            instances = template_instances(material["cfg"])
            coverage = [row for row in coverage if not (
                (slot := row.get("context", {}).get("coverage_slot", {})).get("problem") == "missing"
                and slot["instruction_id"] in instances and slot["instruction_id"] not in claimed)]
        if coverage:
            source_reads = {block["instructions"][0]["id"] for block in material["cfg"]["blocks"].values()
                            if block.get("data_source_kind") in {"context", "external"} and block.get("instructions")}
            for row in coverage:
                slot = row.get("context", {}).get("coverage_slot", {})
                if slot.get("instruction_id") in source_reads and slot.get("problem") == "conflict":
                    slot["retain_acquisition"] = True
                    row["message"] += " Preserve validated acquisition operations and localize the unknown value or effect."
        diagnostics.extend(coverage)
        if not diagnostics:
            try:
                processing_expansion = flat._processing_expansion(_base_wire(value), material,
                                                                 validation_gaps=validation_gaps)
            except StructuralValidationError as error:
                diagnostics.extend(error.diagnostics)
            else:
                if not entry_errors:
                    return value, processing_expansion
                diagnostics.extend(entry_errors)
        diagnostics = _processing_probe(value, material, diagnostics, validation_gaps, expected)
        raise _fragment_error(kind, value, diagnostics)
    if processing is None:
        raise ValueError(kind + " requires the accepted processing fragment")
    # Never read or create a Task when validating processing or sensitivity.
    if processing_expansion is None:
        processing_expansion = flat._processing_expansion(_base_wire(processing), material,
                                                         validation_gaps=validation_gaps)
    _, backend, _, sensitivity_scopes = processing_expansion
    if kind == "task-correspondence":
        from skillflow.task.correspondence.observations import (
            observation_diagnostics, sequence_observations,
        )
        explicit = explicit or any(r.get("observation") for r in material["task"]["requirements"])
        if explicit and isinstance(value.get("realizations"), list) and value["realizations"]:
            first = value["realizations"][0]
            if isinstance(first, dict) and first.get("reviewed") is None:
                first["reviewed"] = []
        projected, record_origins = _checkable_records(kind, value)
        seen, operations = {}, []
        for index, record in enumerate(projected["operation_demands"]):
            prefix = record_origins[json_pointer("operation_demands", index)]
            try:
                op = _operation(processing, record["instruction_id"], record["operation_path"])
                identity = (record["instruction_id"], tuple(record["operation_path"]))
                if identity in seen:
                    raise structural_error("operation_demand_duplicate", "", "operation demand records must be merged")
                seen[identity] = op
            except StructuralValidationError as error:
                diagnostics.extend({**row, "path": prefix + ("/operation_path" if row["code"] == "operation_reference" else row["path"])}
                    for row in error.diagnostics)
            else:
                record_origins[json_pointer("operation_demands", len(operations))] = prefix
                operations.append(record)
        projected["operation_demands"] = operations
        arrays = sequence_observations(projected, material)
        checks = observation_diagnostics(material["task"], material["cfg"], processing, projected, seen, arrays=arrays)
        diagnostics.extend(_reindex_diagnostics(checks, record_origins))
        try:
            wire, origins = _wire(processing, projected, {}, material["cfg"], task=material["task"])
        except StructuralValidationError as error:
            # A malformed earlier row may have been omitted from this diagnostic
            # projection. Corrections always address the submitted array.
            diagnostics.extend(_reindex_diagnostics(error.diagnostics, record_origins))
            raise _fragment_error(kind, value, diagnostics) from error
        if check_observations:
            from skillflow.task.correspondence.validation import content_checks
            gaps = content_checks(material["task"], material["cfg"], processing, projected, wire)
            diagnostics.extend(_reindex_diagnostics(gaps, record_origins))
        try:
            flat._expand(wire, material, validation_gaps=validation_gaps)
        except StructuralValidationError as error:
            projected_errors = _project_errors(error, origins, kind)
            diagnostics.extend(_reindex_diagnostics(projected_errors.diagnostics, record_origins))
        # A malformed binding is still a submitted realization. Check ownership
        # on the original IDs, not just the subset usable for reference checks.
        submitted = value.get("realizations")
        if isinstance(submitted, list) and len(submitted) != len(projected["realizations"]):
            known = {r["id"] for r in material["task"]["requirements"]}
            ids = [r["requirement_id"] for r in submitted
                   if isinstance(r, dict) and isinstance(r.get("requirement_id"), str)]
            diagnostics = [d for d in diagnostics if d["code"] != "realization_coverage"]
            diagnostics.extend(realization_coverage(known, ids))
    else:
        from skillflow.processing.sensitivity.annotations import (
            _scope_definitions, validate_scope_sensitivity,
        )
        instructions, files = cfg_instructions(material["cfg"]), task_source_files(material["source"])
        identities = set()
        records = value.get("declarations", [])
        if isinstance(records, list) and any(isinstance(row, dict) and "source_entry_id" in row for row in records):
            from skillflow.processing.sensitivity.entries import entry_catalogue, validate_resolved_sites
            diagnostics.extend(validate_resolved_sites(records, entry_catalogue(material["cfg"], processing)))
        for i, record in enumerate(records if isinstance(records, list) else []):
            try:
                ScopedSensitivity.model_validate(record)
            except ValidationError:
                # Already diagnosed by the whole-fragment schema. Check the
                # next independent record at its original coordinate.
                continue
            try:
                identity = (record["instruction_id"], tuple(record.get("scope_path", [])))
                scope = ["events", record["scope_path"][1]] if record.get("scope_path") else []
                if identity[0] not in backend["ir_semantics"]:
                    raise structural_error("sensitivity_scope", "/instruction_id", "sensitivity must refer to an existing modeled processing IR")
                declaration = {key: deepcopy(item) for key, item in record.items() if key not in {"instruction_id", "scope_path"}}
                if declaration.get("case_path") is None:
                    declaration.pop("case_path", None)
                declaration["evidences"] = _sensitivity_evidence(record, processing, i)
                for citation in declaration["evidences"]:
                    if citation.get("reason") is None:
                        citation["reason"] = flat._CITATION_NOTICE
                spec = processing["ir_semantics"][identity[0]]
                has_cases = any(segment.get("kind") == "cases" or any(
                    child.get("kind") == "cases" for child in segment.get("body", []))
                    for segment in spec.get("segments", []))
                if has_cases or record.get("case_path") is not None:
                    scope, declaration = flat._project_expanded_sensitivity(sensitivity_scopes, identity[0],
                        record.get("scope_path", []), declaration)
                definitions = _scope_definitions(backend["ir_semantics"][identity[0]], scope)
                validate_scope_sensitivity([declaration], instructions[identity[0]], definitions, files)
                from skillflow.common.llm.recording import canonical_sha256
                key = (identity, canonical_sha256({k: v for k, v in declaration.items() if k != "evidences"}))
                if key in identities:
                    raise structural_error("sensitivity_duplicate", "", "duplicate sensitivity declaration in the same scope")
                identities.add(key)
            except StructuralValidationError as error:
                original_scope = json_pointer("ir_semantics", record["instruction_id"],
                    *record.get("scope_path", []), "sensitivity", 0)
                rows = _reindex_diagnostics(error.diagnostics, {original_scope: ""})
                diagnostics.extend({**row, "path": row["path"] if row["path"].startswith("/declarations/") else
                    f"/declarations/{i}" + (row["path"][2:] if row["path"].startswith("/0") else row["path"])} for row in rows)
            except ValidationError as error:
                invalid = schema_error(error, candidate=declaration,
                    schema=flat.SensitivityDeclaration.model_json_schema())
                diagnostics.extend({**row, "path": f"/declarations/{i}" + row["path"]}
                                   for row in invalid.diagnostics)
    if diagnostics:
        raise _fragment_error(kind, value, diagnostics)
    return value, processing_expansion


def assemble_fragments(processing, correspondence, sensitivity, material, *, validation_gaps=()):
    """Assemble once; neither downstream fragment can rewrite processing facts."""
    from skillflow.task.correspondence.observations import sequence_observations
    p, expanded = _validate_fragment("processing", processing, material, validation_gaps=validation_gaps)
    m, _ = _validate_fragment("task-correspondence", correspondence, material, processing=p,
                             validation_gaps=validation_gaps, processing_expansion=expanded)
    s, _ = _validate_fragment("sensitivity", sensitivity, material, processing=p,
                             validation_gaps=validation_gaps, processing_expansion=expanded)
    sequence_observations(m, material)
    wire, origins = _wire(p, m, s, material["cfg"], task=material["task"])
    if material.get("explicit_task_outputs"):
        material = {k: v for k, v in material.items() if k != "explicit_task_outputs"}
    wire["_fragment_origins"] = origins
    if s.get("entry_gaps"):
        wire["_sensitivity_entry_gaps"] = deepcopy(s["entry_gaps"])
    if validation_gaps:
        wire["_validation_gaps"] = deepcopy(list(validation_gaps))
    try:
        wire, backend, compiled, mapping = flat.compile_flat_response(wire, material)
    except StructuralValidationError as error:
        raise _project_errors(error, origins) from error
    mapping["fragment_origins"] = {pointer: value["fragment"] for pointer, value in origins.items()}
    mapping["fragment_paths"] = origins
    mapping["processing_gaps"] = deepcopy(backend.get("processing_gaps", []))
    return wire, backend, compiled, mapping


def split_fragments(wire):
    """Mechanical fixture/projection helper; does not invent missing semantics."""
    p = {key: deepcopy(wire[key]) for key in ("ir_semantics", "locations", "expressions", "processing_gaps") if key in wire}
    m = {"realizations": deepcopy(wire["realizations"]), "demands": deepcopy(wire.get("demands", [])), "operation_demands": []}
    s = {"declarations": []}
    for ir, spec in p["ir_semantics"].items():
        def declarations(scope, path):
            for declaration in scope.pop("sensitivity", []):
                evidence = declaration.get("evidences") or [e for e in scope.get("evidences", spec.get("evidences", [])) if "file" in e]
                s["declarations"].append({**deepcopy(declaration), "instruction_id": ir, "scope_path": path, "evidences": deepcopy(evidence)})
        def operations(segment, path):
            if segment.get("kind") == "cases":
                for case_index, case in enumerate(segment["cases"]):
                    for segment_index, child in enumerate(case.get("segments", [])):
                        operations(child, [*path, "cases", case_index, "segments", segment_index])
                return
            for i, op in enumerate(segment.get("ops", [])):
                goals = op.pop("demands", [])
                if goals:
                    m["operation_demands"].append({"instruction_id": ir, "operation_path": [*path, "ops", i], "demands": goals})
        declarations(spec, [])
        for i, segment in enumerate(spec.get("segments", [])):
            if segment.get("kind") == "for_each":
                declarations(segment, ["segments", i])
                for j, child in enumerate(segment["body"]):
                    operations(child, ["segments", i, "body", j])
            else:
                operations(segment, ["segments", i])
    return {"processing": p, "task-correspondence": m, "sensitivity": s}

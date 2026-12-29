"""Merge only the selected processing owners and attachments."""
from collections import defaultdict
from copy import deepcopy

from pydantic import ValidationError

from skillflow.cfg.ir.references import cfg_instructions, resolve_cfg_target
from skillflow.common.llm.prompt_format import compact_json
from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import SourceRef, json_pointer, resolve_pointer, validate_source_ref
from skillflow.common.validation import StructuralValidationError, schema_error, structural_error
from skillflow.processing.contracts.inputs import unspecific_gap_reason
from skillflow.processing.generation.correction import gap_positions, merge_slots


IDENTITY = "skillflow-processing-revision-scope-v5"
JOIN_SCOPE_IDENTITY = "skillflow-processing-revision-scope-v4"
PREVIOUS_IDENTITY = "skillflow-processing-revision-scope-v3"
SENSITIVITY_IDENTITY = "skillflow-sensitivity-revision-scope-v3"
CORRESPONDENCE_IDENTITY = "skillflow-correspondence-revision-scope-v1"


def _block_members(cfg):
    return {ir["id"]: block_id for block_id, block in cfg["blocks"].items()
            for ir in block["instructions"]}


def _neighborhoods(cfg):
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for edge in cfg["edges"]:
        incoming[edge["target_block_id"]].append(edge)
        outgoing[edge["source_block_id"]].append(edge)
    return {block_id: (incoming[block_id], outgoing[block_id], block["data_source_kind"],
                       block.get("constraints", [])) for block_id, block in cfg["blocks"].items()}


def _data_consumers(*graphs):
    consumers = defaultdict(set)
    for graph in graphs:
        instructions = cfg_instructions(graph)
        producer = {operand["identifier"]: ir for ir, row in instructions.items()
                    for operand in row["outputs"] if operand["type"] == "result"}
        for consumer, row in instructions.items():
            for operand in row["inputs"]:
                if operand["type"] == "result" and operand["identifier"] in producer:
                    consumers[producer[operand["identifier"]]].add(consumer)
    return consumers


def _downstream(edges, seeds):
    reached, pending = set(seeds), list(seeds)
    while pending:
        following = set(edges.get(pending.pop(), ())) - reached
        reached.update(following)
        pending.extend(following)
    return reached


def _changed_instructions(old_cfg, new_cfg):
    old, new = cfg_instructions(old_cfg), cfg_instructions(new_cfg)
    old_members, new_members = _block_members(old_cfg), _block_members(new_cfg)
    old_edges, new_edges = _neighborhoods(old_cfg), _neighborhoods(new_cfg)
    changed = {ir for ir in old.keys() | new.keys() if old.get(ir) != new.get(ir)
               or old_members.get(ir) != new_members.get(ir)}
    changed.update(ir for ir, block in new_members.items() if old_edges.get(block) != new_edges[block])
    for block in old_cfg["blocks"].keys() & new_cfg["blocks"].keys():
        before = [item["id"] for item in old_cfg["blocks"][block]["instructions"] if new_members.get(item["id"]) == block]
        after = [item["id"] for item in new_cfg["blocks"][block]["instructions"] if old_members.get(item["id"]) == block]
        if before != after:
            changed.update(left for left, right in zip(before, after) if left != right)
    return changed


def _anchored_owner(target, fragment, validation_gaps=()):
    for prefix in ("annotation:", "fragment:processing:"):
        if target.startswith(prefix):
            pointer = target[len(prefix):]
            break
    else:
        return None
    tokens = pointer.split("/")
    if len(tokens) < 3:
        return None
    if tokens[1] == "_validation_gaps":
        if tokens[2].isdigit() and int(tokens[2]) < len(validation_gaps):
            return validation_gaps[int(tokens[2])]["instruction_id"]
        return None
    if tokens[1] not in {"ir_semantics", "processing_gaps"}:
        return None
    owner = "/".join(tokens[:3])
    try:
        record = resolve_pointer(fragment, owner)
    except ValueError:
        return None
    if tokens[1] == "processing_gaps":
        return record["instruction_id"]
    return tokens[2].replace("~1", "/").replace("~0", "~")


def _same_target(cfg_before, cfg_after, target):
    try:
        before = resolve_cfg_target(target, cfg_before)
        after = resolve_cfg_target(target, cfg_after)
    except (ValidationError, ValueError):
        return False
    return before["kind"] == after["kind"] and before["value"] == after["value"]


def _cfg_evidence(value):
    if isinstance(value, dict):
        if value.get("kind") == "literal" or value.get("op") == "literal":
            return
        for key, child in value.items():
            if key == "evidences":
                yield from (row["target"] for row in child if isinstance(row, dict) and "target" in row)
            else:
                yield from _cfg_evidence(child)
    elif isinstance(value, list):
        for child in value:
            yield from _cfg_evidence(child)


def processing_slot_obligations(ir, record, locations, expressions):
    """List obligations at physical wire coordinates; never descend into literal contents."""
    from skillflow.processing.contracts.inputs import required_contract_kind

    rows = []
    standalone = {tuple(target["operation_path"]) for expression in expressions
                  for target in [expression["target"]] if target.get("instruction_id") == ir
                  and "operation_path" in target and target.get("slot") == {"kind": "self"}}

    def walk(segments, path):
        for index, segment in enumerate(segments if isinstance(segments, list) else ()):
            if not isinstance(segment, dict):
                continue
            prefix = [*path, index]
            if "body" in segment:
                walk(segment["body"], [*prefix, "body"])
            for ci, case in enumerate(segment.get("cases", []) if isinstance(segment.get("cases"), list) else ()):
                if isinstance(case, dict):
                    walk(case.get("segments"), [*prefix, "cases", ci, "segments"])
            for oi, op in enumerate(segment.get("ops", []) if isinstance(segment.get("ops"), list) else ()):
                if not isinstance(op, dict) or not isinstance(op.get("op"), str):
                    continue
                pos = [*prefix, "ops", oi]
                boundary = op.get("location", op.get("target"))
                location = locations.get(boundary, {}) if isinstance(boundary, str) else {}
                # This inventory describes the old shape. A newly added expression must
                # pass exact-target validation before it can discharge the obligation.
                exact = op.get("expression") is not None or tuple(pos) in standalone
                required = required_contract_kind(op["op"], location.get("kind"), exact_expression=exact)
                if op["op"] == "relate":
                    required = ("compute", "fields")
                if required:
                    rows.append({"operation": op["op"], "path": pos, "required_field": required[1],
                                 "attachment_pointer": json_pointer(*pos, required[1]),
                                 "input_count": len(op["inputs"]) if isinstance(op.get("inputs"), list) else None})
    if isinstance(record, dict):
        walk(record.get("segments"), ["segments"])
    return rows


def _current_joins(cfg, slots):
    """Supply the incoming edges and actual input definitions for writable joins.

    Reachability identifies which predecessor a definition can reach in this
    graph. Guards and the source still determine whether that value is used.
    """
    members = _block_members(cfg)
    parents = defaultdict(set)
    edges = defaultdict(list)
    for edge in cfg["edges"]:
        target = edge["target_block_id"]
        parents[target].add(edge["source_block_id"])
        edges[target].append(edge)
    definitions = {value["identifier"]: (block, instruction["id"], index)
                   for block, record in cfg["blocks"].items() for instruction in record["instructions"]
                   for index, value in enumerate(instruction["outputs"]) if value["type"] == "result"}
    upstream = {}
    joins = {}
    for ir, slot in slots.items():
        block = members[ir]
        incoming = parents[block]
        prior = slot["modeled"] or slot["rejected_record"] or {}
        if len(incoming) < 2 and not any(op.get("op") == "merge" for op in _operations(prior)):
            continue
        if block not in joins:
            joins[block] = {"incoming_edges": deepcopy(edges[block]), "input_producers": {}}
            for predecessor in incoming - upstream.keys():
                upstream[predecessor] = _downstream(parents, {predecessor})
        operands = {}
        for index, operand in enumerate(slot["instruction"]["inputs"]):
            if operand["type"] != "result":
                continue
            producer, owner, output = definitions[operand["identifier"]]
            operands[str(index)] = {"result": operand["identifier"], "instruction_id": owner,
                "block_id": producer, "output_index": output,
                "reachable_predecessors": sorted(pred for pred in incoming if producer in upstream[pred])}
        joins[block]["input_producers"][ir] = operands
    return joins


def processing_scope(old_cfg, new_cfg, findings, prior_processing, validation_gaps=(), *, rejected_records=None,
                     current_joins=True, scoped_rechecks=True):
    """Compute edit permissions using executable references and checked finding anchors.

    Shared locations and standalone expression declarations are held immutable.
    A revision cannot reuse a changed address or expression relationship by
    pretending it was an IR-local edit. The caller retains its earlier bundle
    if no coherent new processing material can be proved.
    """
    old, new = cfg_instructions(old_cfg), cfg_instructions(new_cfg)
    changed = _changed_instructions(old_cfg, new_cfg)
    records, gaps = prior_processing["ir_semantics"], prior_processing.get("processing_gaps", [])
    for location in prior_processing.get("locations", {}).values():
        if any(not _same_target(old_cfg, new_cfg, target) for target in [*location.get("operand_refs", []), *_cfg_evidence(location)]):
            return None
    for expression in prior_processing.get("expressions", []):
        if (expression["target"].get("instruction_id") in changed
                or any(not _same_target(old_cfg, new_cfg, target) for target in [expression["target"], *_cfg_evidence(expression)])):
            return None
    changed.update(ir for ir, record in records.items()
                   if any(not _same_target(old_cfg, new_cfg, target) for target in _cfg_evidence(record)))
    affected = _downstream(_data_consumers(old_cfg, new_cfg), changed)
    located, source_rechecks, unresolved = defaultdict(list), defaultdict(list), []
    for finding in findings:
        if finding.get("domain", "annotation") != "annotation" or finding.get("owner", "processing") != "processing":
            continue
        for target in finding["target_ids"]:
            owner = _anchored_owner(target, prior_processing, validation_gaps)
            if owner in new:
                located[owner].append(target)
                check = {"target_id": target, "source_refs": deepcopy(finding.get("source_refs", []))}
                if current_joins and scoped_rechecks and finding.get("input_contract_obligation_id"):
                    # Only a program-authored contract finding has this bound ID.
                    # Hand the disputed obligation back to its semantic owner.
                    check.update(obligation_id=finding["input_contract_obligation_id"],
                                 challenge=finding["explanation"], proposed_change=finding["suggestion"])
                raw_path = target.split(":/", 1)[-1]
                located_op = None
                if "/ops/" in raw_path:
                    try:
                        located_op = resolve_pointer(prior_processing, "/" + raw_path)
                    except (ValueError, TypeError):
                        pass
                if isinstance(located_op, dict) and located_op.get("op") == "placeholder":
                    check["placeholder_operation"] = "/" + raw_path.split("/", 2)[-1]
                if "placeholder_operation" in check or ":/processing_gaps/" in target or ":/_validation_gaps/" in target:
                    check.update(challenge=finding.get("explanation"), proposed_change=finding.get("suggestion"))
                source_rechecks[owner].append(check)
            else:
                unresolved.append(target)
    previous_gaps = gap_positions(prior_processing)
    barriers = defaultdict(list)
    # Earlier producers attached a combined validation pass to each isolated
    # record. Retain its receipt hash but do not present a sibling's concrete
    # pointer as an obligation of this record.
    for gap in validation_gaps:
        ir = gap["instruction_id"]
        if ir in new:
            local = deepcopy(gap)
            pointer = json_pointer("ir_semantics", ir)
            local["validation_errors"] = [diagnostic for diagnostic in local["validation_errors"]
                if not diagnostic["path"].startswith("/ir_semantics/")
                or diagnostic["path"] == pointer or diagnostic["path"].startswith(pointer + "/")]
            barriers[ir].append(local)
    rejected_records = rejected_records or {}
    locations = prior_processing.get("locations", {})
    expressions = prior_processing.get("expressions", [])
    slots = {}
    for ir in sorted((affected | located.keys() | barriers.keys()) & new.keys()):
        slots[ir] = {"instruction": deepcopy(new[ir]), "changed_cfg": ir in changed,
            "finding_targets": sorted(set(located[ir])), "modeled": deepcopy(records.get(ir)),
            "source_rechecks": source_rechecks[ir], "allow_keep": ir not in changed and ir in old and ir not in barriers,
            "validation_gaps": barriers.get(ir, []),
            "rejected_record": deepcopy(rejected_records.get(ir)) if ir in barriers else None,
            "required_attachments": processing_slot_obligations(ir, records.get(ir, rejected_records.get(ir)), locations, expressions),
            "unmodeled_gaps": {json_pointer("processing_gaps", index): deepcopy(gaps[index])
                               for index in previous_gaps[ir]}}
    identity = (IDENTITY if scoped_rechecks else JOIN_SCOPE_IDENTITY) if current_joins else PREVIOUS_IDENTITY
    plan = {"identity": identity, "candidate_sha256": canonical_sha256(prior_processing),
        "old_cfg_sha256": canonical_sha256(old_cfg), "new_cfg_sha256": canonical_sha256(new_cfg),
        "findings_sha256": canonical_sha256(findings), "slots": slots,
        "validation_gaps_sha256": canonical_sha256(list(validation_gaps)),
        "read_only": {"locations": deepcopy(locations), "expressions": deepcopy(expressions)},
        "removed_instruction_ids": sorted(old.keys() - new.keys()),
        "retained_validation_gaps": [deepcopy(gap) for gap in validation_gaps
            if gap["instruction_id"] in new and gap["instruction_id"] not in slots],
        "unresolved_targets": sorted(set(unresolved))}
    if current_joins:
        if scoped_rechecks:
            # IR values and operands are local source facts and carry no Task interpretation.
            disputed = {ir for ir, checks in source_rechecks.items() if any(c.get("obligation_id") for c in checks)}
            consumers = _data_consumers(new_cfg)
            if disputed:
                plan["read_only"]["result_consumers"] = {
                    ir: {child: deepcopy(new[child]["inputs"]) for child in sorted(consumers.get(ir, ()))}
                    for ir in sorted(disputed)}
        for block in new_cfg["blocks"].values():
            if block.get("data_source_kind") in {"context", "external"} and block.get("instructions"):
                ir = block["instructions"][0]["id"]
                if ir in slots and slots[ir]["modeled"] is not None and not slots[ir]["changed_cfg"]:
                    slots[ir]["retain_acquisition"] = True
        joins = _current_joins(new_cfg, slots)
        if joins:
            plan["read_only"]["current_joins"] = joins
    return {**plan, "scope_sha256": canonical_sha256(plan)}


def _new_scoped_declarations(row, slot, owner, path, previous, locations, expressions):
    if "new_locations" in row or "new_expressions" in row:
        if slot is None or not isinstance(row.get("modeled"), dict):
            raise structural_error("processing_declaration_owner", path, "New declarations need an authorized modeled operation.")
        new_locations = row.pop("new_locations", {})
        new_expressions = row.pop("new_expressions", [])
        if not isinstance(new_locations, dict) or not isinstance(new_expressions, list):
            raise structural_error("processing_declaration_shape", path, "Use a new_locations object and a new_expressions array.")
        used = {op.get("location", op.get("target")) for op in _operations(row["modeled"])
                if isinstance(op.get("location", op.get("target")), str)}
        from skillflow.processing.compiler.lowering import location_references
        used.update(location_references(row["modeled"]))
        for name, value in new_locations.items():
            if (name not in used or name in locations or name in previous.get("locations", {})
                    or not isinstance(value, dict) or not isinstance(value.get("evidences"), list)
                    or not any(isinstance(e, dict) and "file" in e for e in value["evidences"])
                    or not isinstance(value.get("operand_refs", []), list)
                    or any(not isinstance(ref, dict) or ref.get("instruction_id") != owner for ref in value.get("operand_refs", []))):
                raise structural_error("processing_declaration_owner", path + "/new_locations",
                    "Introduce only a new, physically sourced location used within this IR, with operand references in this IR.")
            locations[name] = value
        for declaration in new_expressions:
            target = declaration.get("target") if isinstance(declaration, dict) else None
            if (not isinstance(target, dict) or target.get("instruction_id") != owner
                    or any(old.get("target") == target for old in [*previous.get("expressions", []), *expressions])):
                raise structural_error("processing_declaration_owner", path + "/new_expressions",
                    "A new expression must have an unused operation target within this IR.")
            expressions.append(declaration)


def _retention_evidence(row, slot, owner, path, previous, files, retentions):
    if row.get("keep") == "unmodeled" and slot is not None and slot["allow_keep"]:
        retention = row.pop("retention", None)
        prior = list(slot["unmodeled_gaps"].values())
        if not isinstance(retention, dict) or set(retention) != {"reason", "affected", "source_refs"}:
            raise structural_error("processing_gap_retention", path + "/retention",
                "Keeping a whole-IR gap requires a concrete response to the challenge, its affected scope and physical source_refs.")
        affected = retention["affected"]
        if (not isinstance(retention["reason"], str) or not retention["reason"].strip()
                or unspecific_gap_reason(retention["reason"])
                or any(retention["reason"].strip() == g["reason"].strip() for g in prior)
                or not isinstance(affected, dict) or set(affected) != {"outputs", "locations", "control", "effect"}
                or not isinstance(affected["outputs"], list) or not isinstance(affected["locations"], list)
                or not all(type(i) is int and 0 <= i < len(slot["instruction"]["outputs"]) for i in affected["outputs"])
                or not all(isinstance(k, str) and k in previous.get("locations", {}) for k in affected["locations"])
                or not all(type(affected[k]) is bool for k in ("control", "effect")) or not any(affected.values())
                or not isinstance(retention["source_refs"], list) or not retention["source_refs"]):
            raise structural_error("processing_gap_retention", path + "/retention",
                "Identify the remaining relationship and an affected output, known location, control or effect.")
        try:
            for ref in retention["source_refs"]:
                if files is not None:
                    validate_source_ref(ref, files)
                else:
                    SourceRef.model_validate(ref)
        except (ValueError, TypeError) as exc:
            raise structural_error("processing_gap_retention", path + "/retention/source_refs", str(exc)) from exc
        retentions[owner] = retention


def merge_processing_revision(previous, scope, response, *, files=None):
    """Merge exact processing IR updates for a checked semantic revision plan."""
    from skillflow.processing.generation.response import FlatProcessingGap
    from skillflow.processing.generation.encoding import expand_processing_response

    body = {key: value for key, value in scope.items() if key != "scope_sha256"}
    if (scope.get("identity") != IDENTITY or scope.get("scope_sha256") != canonical_sha256(body)
            or scope.get("candidate_sha256") != canonical_sha256(previous)):
        raise ValueError("Processing revision scope does not bind the exact prior fragment")
    try:
        response = expand_processing_response(response)
    except (TypeError, ValueError) as error:
        raise structural_error("processing_revision_json", "", str(error)) from error
    if set(response) != {"coverage_slots"} or not isinstance(response["coverage_slots"], list):
        raise structural_error("processing_revision_envelope", "", "Return the authorized coverage_slots array only.")

    def validate_gap(value, pointer):
        try:
            FlatProcessingGap.model_validate(value)
        except ValidationError as error:
            raise schema_error(error, pointer, candidate=value, schema=FlatProcessingGap.model_json_schema()) from error

    # An attachment-only correction does not require the model to manufacture a
    # second copy of every other operation, evidence row and contract in the IR.
    # Compile the signed typed edits to the same full rows validated below.
    response = deepcopy(response)
    locations, expressions, retentions = {}, [], {}
    for index, row in enumerate(response["coverage_slots"]):
        if isinstance(row, dict):
            owner = row.get("instruction_id")
            slot = scope["slots"].get(owner) if isinstance(owner, str) else None
            path = json_pointer("coverage_slots", index)
            if "operations" in row:
                edits = row.pop("operations")
                if (slot is None or slot["changed_cfg"] or slot["modeled"] is None or "modeled" in row
                        or row.get("keep") or not isinstance(edits, list) or not edits):
                    raise structural_error("processing_operation_edits", path, "Supply edits to exact reviewed placeholder positions within one unchanged instruction.")
                allowed = {check["placeholder_operation"] for check in slot["source_rechecks"] if "placeholder_operation" in check}
                replacement = deepcopy(slot["modeled"])
                for edit in edits:
                    if (not isinstance(edit, dict) or set(edit) != {"path", "value"} or not isinstance(edit["path"], str)
                            or edit["path"] not in allowed or not isinstance(edit["value"], dict)):
                        raise structural_error("processing_operation_edits", path + "/operations",
                            "Replace only a listed placeholder_operation, once, with a complete source-backed operation.")
                    allowed.remove(edit["path"])
                    container, pos = edit["path"].rsplit("/", 1)
                    resolve_pointer(replacement, container)[int(pos)] = deepcopy(edit["value"])
                row["modeled"] = replacement
            _new_scoped_declarations(row, slot, owner, path, previous, locations, expressions)
            _retention_evidence(row, slot, owner, path, previous, files, retentions)
        if isinstance(row, dict) and "attachments" in row:
            pointer = json_pointer("coverage_slots", index)
            ir = row.get("instruction_id")
            slot = scope["slots"].get(ir) if isinstance(ir, str) else None
            if (set(row) != {"instruction_id", "attachments"} or slot is None or slot["changed_cfg"]
                    or not isinstance(row["attachments"], list) or not row["attachments"]):
                raise structural_error("processing_revision_attachments", pointer,
                    "An attachment-only change needs an unchanged CFG owner and a nonempty list of authorized edits.")
            source = slot["modeled"] if slot["modeled"] is not None else slot["rejected_record"]
            updated = deepcopy(source)
            allowed = {ob["attachment_pointer"] for ob in slot["required_attachments"]}
            for ordinal, edit in enumerate(row["attachments"]):
                if (not isinstance(edit, dict) or set(edit) != {"path", "value"}
                        or not isinstance(edit["path"], str) or edit["path"] not in allowed):
                    raise structural_error("processing_revision_attachment_path", pointer + f"/attachments/{ordinal}",
                        "Use the exact IR-relative pointer of a listed required attachment once, with its complete value.")
                path = edit["path"]
                allowed.remove(path)
                owner, field = path.rsplit("/", 1)
                resolve_pointer(updated, owner)[field] = deepcopy(edit["value"])
            response["coverage_slots"][index] = {"instruction_id": ir, "modeled": updated}
        if isinstance(row, dict) and "keep" in row and isinstance(row.get("instruction_id"), str):
            slot = scope["slots"].get(row["instruction_id"])
            if slot is not None and not slot["allow_keep"]:
                raise structural_error("processing_revision_keep", json_pointer("coverage_slots", index, "keep"),
                    "Supply an executable processing record for each changed CFG slot or validation-excluded slot.")
    merged = merge_slots(previous, response, {"candidate_sha256": scope["candidate_sha256"],
        "records": {}, "coverage_slots": scope["slots"], "field_slots": {}}, validate_gap=validate_gap)
    if locations:
        merged.setdefault("locations", {}).update(locations)
    if expressions:
        merged.setdefault("expressions", []).extend(expressions)
    for gap in merged.get("processing_gaps", []):
        retention = retentions.get(gap["instruction_id"])
        if retention and gap.get("unmodeled"):
            gap["reason"] += " Revision evidence: " + retention["reason"] + " Affected scope: " + compact_json(retention["affected"])
            for ref in retention["source_refs"]:
                if ref not in gap["evidences"]:
                    gap["evidences"].append(ref)
    seen = {row["instruction_id"] for row in response["coverage_slots"]}
    missing = scope["slots"].keys() - seen
    if missing:
        raise StructuralValidationError([{"code": "processing_revision_missing", "path": json_pointer("ir_semantics", ir),
            "message": "The revision did not fill this requested processing slot.",
            "context": {"instruction_id": ir}} for ir in sorted(missing)])
    retired = set(scope["removed_instruction_ids"])
    for ir in retired:
        merged["ir_semantics"].pop(ir, None)
    if "processing_gaps" in merged:
        merged["processing_gaps"] = [gap for gap in merged["processing_gaps"] if gap["instruction_id"] not in retired]
    return merged


def _operations(value):
    """Read only the flat operation trees of one already validated IR."""
    if isinstance(value, list):
        for item in value:
            yield from _operations(item)
    elif isinstance(value, dict):
        if "op" in value:
            yield value
            return
        for name in ("segments", "body", "ops", "cases"):
            if name in value:
                yield from _operations(value[name])

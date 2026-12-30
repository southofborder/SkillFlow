"""Rebind and correct only the affected sensitivity declarations."""
from collections import Counter, defaultdict
from copy import deepcopy

from pydantic import ValidationError

from skillflow.cfg.ir.references import cfg_instructions
from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import _json_object, json_pointer, resolve_pointer
from skillflow.common.validation import StructuralValidationError, schema_error, structural_error
from skillflow.processing.assembly.revision import (
    SENSITIVITY_IDENTITY, _changed_instructions, _data_consumers, _downstream, _operations,
)


def _location_uses(processing, cfg):
    """Return the actual modeled location dependencies and state read/write roles."""
    locations = processing.get("locations", {})
    uses, reads, writes = defaultdict(set), defaultdict(list), defaultdict(list)
    anchored = defaultdict(list)
    for name, loc in locations.items():
        for ref in loc.get("operand_refs", []):
            if ref["side"] == "input":
                anchored[ref["instruction_id"], ref["index"]].append((name, loc))
    for ir, spec in processing["ir_semantics"].items():
        for op in _operations(spec):
            ref = op.get("location", op.get("target"))
            if not isinstance(ref, str) or ref not in locations:
                continue
            uses[ir].add(ref)
            if op["op"] == "read":
                reads[ir].append(locations[ref])
            if op["op"] == "write" or (op["op"] == "placeholder" and op.get("may_write") is True):
                writes[ir].append(locations[ref])
    for ir, instruction in cfg_instructions(cfg).items():
        for i, operand in enumerate(instruction["inputs"]):
            if operand["type"] == "context_key":
                if (ir, i) in anchored:
                    for name, loc in anchored[ir, i]:
                        reads[ir].append(loc)
                        uses[ir].add(name)
                else:
                    reads[ir].append({"kind": "runtime_context", "name": operand["identifier"], "address_kind": "identified"})
    return uses, reads, writes


def _sensitivity_owner(target, prior):
    if target.startswith("fragment:sensitivity:/declarations/"):
        pointer = target.removeprefix("fragment:sensitivity:")
        try:
            return resolve_pointer(prior, "/".join(pointer.split("/")[:3]))["instruction_id"]
        except (KeyError, TypeError, ValueError):
            return None
    if target.startswith("annotation:/ir_semantics/"):
        tokens = target.split("/")
        if "sensitivity" in tokens[3:]:
            return tokens[2].replace("~1", "/").replace("~0", "~")
    return None


def sensitivity_scope(old_cfg, new_cfg, old_processing, new_processing, findings, prior_sensitivity):
    """Authorize only changed lexical/data dependencies and directly reviewed declarations."""
    from skillflow.processing.contracts.limitations import instruction_successors
    from skillflow.processing.units.locations import locations_may_alias

    old_specs, new_specs = old_processing["ir_semantics"], new_processing["ir_semantics"]
    old_locations, new_locations = old_processing.get("locations", {}), new_processing.get("locations", {})
    changed_locations = {name for name in old_locations.keys() | new_locations.keys()
                         if old_locations.get(name) != new_locations.get(name)}
    changed = _changed_instructions(old_cfg, new_cfg)
    changed.update(ir for ir in old_specs.keys() | new_specs.keys() if old_specs.get(ir) != new_specs.get(ir))
    edges = _data_consumers(old_cfg, new_cfg)
    for processing, cfg in ((old_processing, old_cfg), (new_processing, new_cfg)):
        uses, reads, writes = _location_uses(processing, cfg)
        changed.update(ir for ir, names in uses.items() if names & changed_locations)
        successors = instruction_successors(cfg)
        for writer, targets in writes.items():
            for reader in _downstream(successors, successors[writer]):
                if any(locations_may_alias(target, source) for target in targets for source in reads[reader]):
                    edges[writer].add(reader)
    affected = _downstream(edges, changed)
    source_rechecks, unresolved, declarations = defaultdict(list), [], defaultdict(list)
    for record in prior_sensitivity.get("declarations", []):
        declarations[record["instruction_id"]].append(record)
    for finding in findings:
        if finding.get("domain", "annotation") != "annotation" or finding.get("owner") != "sensitivity":
            continue
        for target in finding["target_ids"]:
            owner = _sensitivity_owner(target, prior_sensitivity)
            if owner in new_specs:
                source_rechecks[owner].append({"target_id": target, "source_refs": deepcopy(finding.get("source_refs", []))})
            else:
                unresolved.append(target)
    from skillflow.processing.sensitivity.entries import entry_catalogue, prior_entry_labels
    prior_gaps = defaultdict(list)
    for gap in prior_sensitivity.get("entry_gaps", []):
        prior_gaps[gap["instruction_id"]].append(gap)
    new = cfg_instructions(new_cfg)
    slots = {ir: {"instruction": deepcopy(new[ir]), "processing": deepcopy(new_specs[ir]),
                  "prior_entry_labels": prior_entry_labels(declarations[ir]),
                  "prior_entry_gaps": deepcopy(prior_gaps[ir]),
                  "prior_gap_ids": [canonical_sha256(gap) for gap in prior_gaps[ir]],
                  "source_rechecks": source_rechecks[ir]}
             for ir in sorted((affected | source_rechecks.keys()) & new_specs.keys())}
    plan = {"identity": SENSITIVITY_IDENTITY, "candidate_sha256": canonical_sha256(prior_sensitivity),
        "entry_catalogue": entry_catalogue(new_cfg, new_processing, owners=slots),
        "old_cfg_sha256": canonical_sha256(old_cfg), "new_cfg_sha256": canonical_sha256(new_cfg),
        "old_processing_sha256": canonical_sha256(old_processing), "new_processing_sha256": canonical_sha256(new_processing),
        "findings_sha256": canonical_sha256(findings), "slots": slots,
        "removed_instruction_ids": sorted((declarations.keys() | prior_gaps.keys()) - new.keys()),
        "unmodeled_declaration_owners": sorted((declarations.keys() & new.keys()) - new_specs.keys()),
        "unresolved_targets": sorted(set(unresolved))}
    return {**plan, "scope_sha256": canonical_sha256(plan)}


def merge_sensitivity_revision(previous, scope, response, *, files=None):
    """Replace only authorized declaration groups and preserve every other row."""
    from skillflow.processing.sensitivity.response import ScopedSensitivity

    body = {key: value for key, value in scope.items() if key != "scope_sha256"}
    if (scope.get("identity") != SENSITIVITY_IDENTITY or scope.get("scope_sha256") != canonical_sha256(body)
            or scope.get("candidate_sha256") != canonical_sha256(previous)):
        raise ValueError("Sensitivity revision scope does not bind the exact prior fragment")
    try:
        response = _json_object(response)
    except (TypeError, ValueError) as error:
        raise structural_error("sensitivity_revision_json", "", str(error)) from error
    if set(response) != {"slots"} or not isinstance(response["slots"], list):
        raise structural_error("sensitivity_revision_envelope", "", "Return the authorized slots array only.")
    slots, updates, gaps = scope["slots"], {}, []
    for index, row in enumerate(response["slots"]):
        path = json_pointer("slots", index)
        if (not isinstance(row, dict) or set(row) - {"instruction_id", "declarations", "entry_gaps", "resolved_entry_gaps"}
                or not isinstance(row.get("declarations"), list) or "instruction_id" not in row):
            raise structural_error("sensitivity_revision_shape", path, "Each slot requires instruction_id and a declarations array.")
        ir = row["instruction_id"]
        if not isinstance(ir, str) or ir not in slots or ir in updates:
            raise structural_error("sensitivity_revision_identity", path + "/instruction_id", "Use each authorized instruction_id at most once.")
        declarations = row["declarations"]
        prior = slots[ir]["prior_entry_gaps"]
        # One reported gap may now have entries on several outcomes.
        # Validate every binding, then retire the source gap once.
        prior_ids = {canonical_sha256(gap) for gap in prior}
        resolved_ids = set()
        submitted_gaps = row.get("entry_gaps", [])
        if not isinstance(submitted_gaps, list) or not isinstance(row.get("resolved_entry_gaps", []), list):
            raise structural_error("ingress_gap_resolution", path, "Entry gaps and gap resolutions must be arrays.")
        for evidence in row.get("resolved_entry_gaps", []):
            if (not isinstance(evidence, dict) or set(evidence) != {"gap_sha256", "entry_id", "reason"}
                    or not isinstance(evidence["reason"], str) or not evidence["reason"].strip()
                    or not isinstance(evidence["gap_sha256"], str) or not isinstance(evidence["entry_id"], str)
                    or evidence["gap_sha256"] not in prior_ids
                    or not any(site["instruction_id"] == ir for site in
                        scope["entry_catalogue"].get(evidence["entry_id"], {}).get("accesses", []))):
                raise structural_error("ingress_gap_resolution", path + "/resolved_entry_gaps",
                    "Identify the prior gap by its digest, a current data entry at this instruction and the source relationship.")
            resolved_ids.add(evidence["gap_sha256"])
        if resolved_ids & {canonical_sha256(gap) for gap in submitted_gaps}:
            raise structural_error("ingress_gap_resolution", path, "An entry gap cannot be both retained and resolved.")
        gaps.extend(deepcopy(gap) for gap in prior if canonical_sha256(gap) not in resolved_ids and gap not in submitted_gaps)
        if files is not None:
            from skillflow.processing.sensitivity.entries import resolve_labels
            catalogue = {key: {**entry, "accesses": [site for site in entry["accesses"] if site["instruction_id"] == ir]}
                         for key, entry in scope["entry_catalogue"].items()
                         if any(site["instruction_id"] == ir for site in entry["accesses"])}
            try:
                resolved = resolve_labels({k:v for k,v in row.items() if k in {"declarations", "entry_gaps"}}, catalogue, {ir}, files)
            except StructuralValidationError as error:
                raise StructuralValidationError([{**d, "path": path + d["path"]} for d in error.diagnostics]) from error
            declarations = resolved["declarations"]
            gaps.extend(resolved.get("entry_gaps", []))
        else:
            gaps.extend(deepcopy(submitted_gaps))
        for decl_index, declaration in enumerate(declarations):
            pointer = path + f"/declarations/{decl_index}"
            try:
                parsed = ScopedSensitivity.model_validate(declaration)
            except ValidationError as error:
                raise schema_error(error, pointer, candidate=declaration,
                    schema=ScopedSensitivity.model_json_schema()) from error
            if parsed.instruction_id != ir:
                raise structural_error("sensitivity_revision_owner", pointer + "/instruction_id", "The declaration must belong to this exact slot.")
        updates[ir] = declarations
    missing = slots.keys() - updates.keys()
    if missing:
        raise StructuralValidationError([{"code": "sensitivity_revision_missing", "path": "/slots",
            "message": "The revision omitted a requested sensitivity slot.", "context": {"instruction_id": ir}}
            for ir in sorted(missing)])
    result, declarations, retired = deepcopy(previous), [], set(scope["removed_instruction_ids"])
    for row in result.get("declarations", []):
        owner = row["instruction_id"]
        if owner in slots:
            declarations.extend(deepcopy(updates.pop(owner, [])))
        elif owner not in retired and owner not in scope["unmodeled_declaration_owners"]:
            declarations.append(row)
    for ir in sorted(updates):
        declarations.extend(deepcopy(updates[ir]))
    if declarations or "declarations" in result:
        result["declarations"] = declarations
    if gaps or "entry_gaps" in previous:
        # Rechecked rows keep their original order and multiplicity. Only new
        # rows have no prior coordinate and go at the end.
        pending = Counter(canonical_sha256(gap) for gap in gaps)
        retained = []
        for gap in previous.get("entry_gaps", []):
            ir = gap["instruction_id"]
            key = canonical_sha256(gap)
            if ir in retired or (ir in slots and not pending[key]):
                continue
            retained.append(deepcopy(gap))
            if ir in slots:
                pending[key] -= 1
        for gap in gaps:
            key = canonical_sha256(gap)
            if pending[key]:
                retained.append(gap)
                pending[key] -= 1
        result["entry_gaps"] = retained
    return result

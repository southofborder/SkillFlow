"""Locate processing coverage errors and merge only their authorized owners."""
from collections import defaultdict
from copy import deepcopy
import re

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import json_pointer, resolve_pointer
from skillflow.common.validation import structural_error


VERSION = "finite-processing-slots-v3"


def gap_positions(value):
    """Unmodeled claims choose an IR's representation; precision gaps do not."""
    positions = defaultdict(list)
    rows = value.get("processing_gaps", [])
    if isinstance(rows, list):
        for index, row in enumerate(rows):
            if isinstance(row, dict) and row.get("unmodeled") is True and isinstance(row.get("instruction_id"), str):
                positions[row["instruction_id"]].append(index)
    return positions


def coverage_diagnostics(value, expected, *, fixed_unmodeled=(), require_records=False):
    specs = value.get("ir_semantics", {})
    positions = gap_positions(value)
    if not isinstance(specs, dict):
        # No claim of individual omissions is possible within a malformed table.
        return []
    fixed = set(fixed_unmodeled)
    diagnostics = []
    for ir in sorted(expected):
        modeled, unmodeled = ir in specs, ir in positions or ir in fixed
        if modeled == unmodeled or (require_records and not modeled and ir not in fixed):
            problem = "conflict" if modeled else "missing"
            diagnostics.extend(structural_error("instruction_coverage", json_pointer("ir_semantics", ir),
                ("This CFG instruction is both modeled and explicitly unmodeled." if modeled else
                 "Supply an executable unit. Keep uncertainty local to fields, effects or control." if require_records else
                 "This CFG instruction has neither modeled semantics nor an explicit unmodeled gap."),
                coverage_slot={"instruction_id": ir, "problem": problem,
                    "gap_paths": [json_pointer("processing_gaps", index) for index in positions[ir]],
                    "fixed_unmodeled": ir in fixed}).diagnostics)
    for ir in sorted(set(specs) - expected):
        diagnostics.extend(structural_error("processing_instruction", json_pointer("ir_semantics", ir),
            "Modeled semantics must refer to an actual CFG instruction.").diagnostics)
    for ir in sorted(set(positions) - expected):
        for index in positions[ir]:
            diagnostics.extend(structural_error("processing_instruction", json_pointer("processing_gaps", index, "instruction_id"),
                "An unmodeled gap must refer to an actual CFG instruction.").diagnostics)
    return diagnostics


def _owns(pointer, path):
    return path == pointer or path.startswith(pointer + "/")


def _field_slot(candidate, owner, row):
    """Limit explicitly field-local repairs to their exact typed write site."""
    path = row["path"]
    if not owner.startswith("/ir_semantics/") or path == owner:
        return None
    relative = path[len(owner):]
    local_field = (
        row["code"] == "validate_ref" and re.fullmatch(r"/output_bindings/\d+/value", relative)
        or row["code"] == "mechanism_evidence_reference" and path.endswith("/evidences")
        or row["code"] == "input_contract_required" and path.endswith(("/input_contract", "/demand_transfer"))
        or row["code"] in {"source_action_order", "source_action_binding", "source_action_role"} and relative == "/action_bindings"
        or row["code"] == "schema" and re.search(r"/ops/\d+(?:/|$)", relative)
            and row.get("context", {}).get("type") != "extra_forbidden"
        or row["code"] == "source_action_inventory" and relative == "/source_actions"
    )
    if not local_field:
        return None
    parent, name = path.rsplit("/", 1)
    try:
        container = resolve_pointer(candidate, parent)
    except ValueError:
        return None
    if isinstance(container, list) and name.isdigit() and int(name) < len(container):
        return {"record_id": owner, "present": True, "value": container[int(name)]}
    if not isinstance(container, dict):
        return None
    slot = {"record_id": owner, "present": name in container}
    if name in container:
        slot["value"] = container[name]
    return slot


def correction_scope(candidate, diagnostics, records):
    """Authorize by exact original record coordinates or a checked CFG IR slot."""
    scoped, reserved = {}, set()
    specs = candidate.get("ir_semantics", {})
    positions = gap_positions(candidate)
    if isinstance(specs, dict):
        for row in diagnostics:
            slot = row.get("context", {}).get("coverage_slot")
            if row["code"] != "instruction_coverage" or not isinstance(slot, dict):
                continue
            ir = slot.get("instruction_id")
            if not isinstance(ir, str) or row["path"] != json_pointer("ir_semantics", ir):
                continue
            gap_paths = [json_pointer("processing_gaps", index) for index in positions[ir]]
            conflict = ir in specs and bool(gap_paths or slot.get("fixed_unmodeled"))
            missing = ir not in specs and not slot.get("fixed_unmodeled")
            if ((slot.get("problem") == "conflict" and conflict or slot.get("problem") == "missing" and missing)
                    and slot.get("gap_paths") == gap_paths and not slot.get("fixed_unmodeled")):
                scoped[ir] = {"problem": slot["problem"], "modeled": specs.get(ir),
                    "unmodeled_gaps": {pointer: records[pointer] for pointer in gap_paths}}
                if slot.get("retain_acquisition"):
                    scoped[ir]["retain_acquisition"] = True
                reserved.update([row["path"], *gap_paths])
    selected, field_slots, insertions, read_only = {}, {}, {}, {}
    def insertion_points(segments, path):
        yield path
        for index, item in enumerate(segments):
            if not isinstance(item, dict):
                continue
            base = f"{path}/{index}"
            if item.get("kind", "processing") == "processing":
                yield base + "/ops"
            for j, case in enumerate(item.get("cases", [])):
                yield from insertion_points(case.get("segments", []), f"{base}/cases/{j}/segments")
            if "body" in item:
                yield from insertion_points(item["body"], base + "/body")
    for key, value in records.items():
        if key in reserved:
            continue
        owned = [row for row in diagnostics if _owns(key, row["path"])]
        if not owned:
            continue
        from skillflow.processing.compiler.lowering import uses_units
        if key.startswith("/ir_semantics/") and uses_units(value):
            # Compiled positions (including generated bindings) cannot be
            # edited in an authored unit. Replace just that IR.
            selected[key] = value
            continue
        # A legacy instruction with no independent action manifest reports its
        # missing role on segments. That array permits insertions or replacing
        # one implicated placeholder, never a bulk overwrite of valid siblings.
        fields = {row["path"]: _field_slot(candidate, key, row) for row in owned
                  if not (row["code"] == "source_action_role" and row["path"] == key + "/segments")}
        if all(slot is not None for slot in fields.values()):
            field_slots.update(fields)
            # If the required local has no producer the binding leaf alone
            # cannot express a repair. The enclosing IR owns its segments.
            missing_producer = any(row["code"] == "validate_ref" and
                isinstance(row.get("context", {}).get("available_locals"), list) and
                isinstance(row.get("context", {}).get("current"), dict) and
                row["context"]["current"].get("kind") == "local"
                for row in owned)
            if missing_producer and isinstance(value, dict) and isinstance(value.get("segments"), list):
                field_slots[key + "/segments"] = {"record_id": key, "present": True,
                    "value": value["segments"], "purpose": "Define or select the missing source-backed local producer inside this IR."}
            for row in owned:
                if row["code"] == "source_action_role":
                    for suffix in row.get("context", {}).get("placeholder_operations", []):
                        pointer = key + suffix
                        field_slots[pointer] = {"record_id": key, "present": True,
                                                "value": resolve_pointer(candidate, pointer)}
            if any(row["code"] in {"source_action_binding", "source_action_role"} for row in owned):
                for path in insertion_points(value.get("segments", []), key + "/segments"):
                    insertions[path] = key
            read_only[key] = value
        else:
            selected[key] = value
    return {"candidate_sha256": canonical_sha256(candidate), "records": selected,
        "coverage_slots": scoped, "field_slots": field_slots, "read_only_records": read_only, "insertion_points": insertions}


def remove_coverage_claims(candidate, instruction_ids):
    """Remove both dispositions of exact ambiguous slots, preserving other rows."""
    if not instruction_ids:
        return
    for ir in instruction_ids:
        candidate.get("ir_semantics", {}).pop(ir, None)
    _remove_unmodeled(candidate, instruction_ids)


def _remove_unmodeled(candidate, instruction_ids):
    if isinstance(candidate.get("processing_gaps"), list):
        candidate["processing_gaps"] = [gap for gap in candidate["processing_gaps"] if not (
            isinstance(gap, dict) and gap.get("unmodeled") is True and gap.get("instruction_id") in instruction_ids)]


def merge_slots(candidate, correction, scope, *, validate_gap, instruction_ids=()):
    """Apply typed occurrence changes; the caller still validates the whole result."""
    records, slots, field_slots = scope["records"], scope["coverage_slots"], scope["field_slots"]
    if (canonical_sha256(candidate) != scope["candidate_sha256"]
            or not correction or not set(correction) <= {"replacements", "coverage_slots", "fields", "insertions"}):
        raise structural_error("processing_correction_scope", "", "Return only authorized corrections for the exact prior candidate.")
    for key in correction:
        if not isinstance(correction[key], list):
            raise structural_error("processing_correction_shape", json_pointer(key), "Correction tables must be arrays.")
    result, seen = deepcopy(candidate), set()
    for index, row in enumerate(correction.get("replacements", [])):
        if not isinstance(row, dict) or set(row) != {"record_id", "value"}:
            raise structural_error("record_replacement", json_pointer("replacements", index), "A replacement requires record_id and value.")
        pointer = row["record_id"]
        if not isinstance(pointer, str) or pointer not in records or pointer in seen:
            raise structural_error("record_identity", json_pointer("replacements", index, "record_id"),
                "Use each authorized existing identity (record_id) at most once.")
        seen.add(pointer)
        parent, token = pointer.rsplit("/", 1)
        container = resolve_pointer(result, parent)
        key = int(token) if isinstance(container, list) else token.replace("~1", "/").replace("~0", "~")
        updated = row["value"]
        if parent == "/expressions" and isinstance(updated, dict) and instruction_ids:
            old = records[pointer]
            owner = old.get("target", {}).get("instruction_id") if isinstance(old, dict) else None
            if owner in instruction_ids and (updated.get("target") or {}).get("instruction_id") != owner:
                # Keep this original for validation. The raw update remains
                # available to review and unrelated corrections still apply.
                continue
        if parent == "/processing_gaps" and isinstance(updated, dict) and updated.get("unmodeled") is True:
            previous = records[pointer]
            if not (isinstance(previous, dict) and previous.get("unmodeled") is True
                    and updated.get("instruction_id") == previous.get("instruction_id")):
                raise structural_error("processing_coverage_ownership", json_pointer("replacements", index),
                    "Changing an IR's modeled/unmodeled disposition requires an authorized coverage slot.")
        container[key] = deepcopy(updated)
    for index, row in enumerate(correction.get("fields", [])):
        if not isinstance(row, dict) or set(row) != {"path", "value"}:
            raise structural_error("processing_field_shape", json_pointer("fields", index), "A field correction requires path and value.")
        path = row["path"]
        if not isinstance(path, str) or path not in field_slots or path in seen:
            raise structural_error("processing_field_identity", json_pointer("fields", index, "path"),
                "Use each authorized field path at most once.")
        seen.add(path)
        parent, name = path.rsplit("/", 1)
        container = resolve_pointer(result, parent)
        container[int(name) if isinstance(container, list) else name.replace("~1", "/").replace("~0", "~")] = deepcopy(row["value"])
    # Indices are coordinates in the immutable candidate. Work backwards so
    # old operations keep their order even when several actions are inserted.
    additions = []
    for i, patch in enumerate(correction.get("insertions", [])):
        if not isinstance(patch, dict) or set(patch) != {"path", "index", "values"}:
            raise structural_error("processing_insertion", f"/insertions/{i}", "Supply an authorized array path, original index and nonempty values.")
        path, index, values = patch["path"], patch["index"], patch["values"]
        if (not isinstance(path, str) or path not in scope.get("insertion_points", {}) or type(index) is not int
                or not isinstance(values, list) or not values or not all(isinstance(v, dict) for v in values)
                or (path, index) in seen):
            raise structural_error("processing_insertion", f"/insertions/{i}", "Use distinct authorized insertion coordinates.")
        parent, field = path.rsplit("/", 1)
        target = resolve_pointer(result, parent).setdefault(field, [])
        if not 0 <= index <= len(target):
            raise structural_error("processing_insertion", f"/insertions/{i}/index", "Index is outside the original array.")
        seen.add((path, index))
        additions.append((target, index, values, path))
    for target, index, values, _ in sorted(additions, key=lambda change: change[1], reverse=True):
        target[index:index] = deepcopy(values)
    supplied, replacements, keep_modeled, keep_unmodeled = set(), [], set(), set()
    for index, row in enumerate(correction.get("coverage_slots", [])):
        pointer = json_pointer("coverage_slots", index)
        if (not isinstance(row, dict) or len(row) != 2 or "instruction_id" not in row
                or not ({"modeled", "unmodeled_gaps", "keep"} & set(row))):
            raise structural_error("processing_coverage_shape", pointer,
                "A coverage slot requires instruction_id and exactly one of modeled, unmodeled_gaps, or keep.")
        ir = row["instruction_id"]
        if not isinstance(ir, str) or ir not in slots or ir in supplied:
            raise structural_error("processing_coverage_identity", pointer + "/instruction_id",
                "Use each authorized CFG instruction_id at most once.")
        supplied.add(ir)
        if "keep" in row:
            if row["keep"] == "modeled" and ir in candidate.get("ir_semantics", {}):
                keep_modeled.add(ir)
            elif row["keep"] == "unmodeled" and slots[ir]["unmodeled_gaps"]:
                keep_unmodeled.add(ir)
            else:
                raise structural_error("processing_coverage_ownership", pointer + "/keep",
                    "The exact chosen modeled or unmodeled record must already exist.")
            continue
        if "modeled" in row and not isinstance(row["modeled"], dict):
            raise structural_error("processing_coverage_shape", pointer + "/modeled", "Modeled semantics must be an object.")
        if "unmodeled_gaps" in row:
            gaps = row["unmodeled_gaps"]
            if not isinstance(gaps, list) or not gaps:
                raise structural_error("processing_coverage_shape", pointer + "/unmodeled_gaps", "Supply at least one concrete source-backed gap.")
            for gap_index, gap in enumerate(gaps):
                if not isinstance(gap, dict) or gap.get("instruction_id") != ir or gap.get("unmodeled") is not True:
                    raise structural_error("processing_coverage_ownership", pointer + f"/unmodeled_gaps/{gap_index}",
                        "Every supplied gap must explicitly mark this exact instruction unmodeled.")
                validate_gap(gap, pointer + f"/unmodeled_gaps/{gap_index}")
            if not isinstance(candidate.get("processing_gaps", []), list):
                raise structural_error("processing_coverage_shape", pointer,
                    "The existing processing_gaps table is malformed; a slot cannot replace its container.")
        replacements.append(row)
    for ir in keep_unmodeled:
        if slots[ir].get("retain_acquisition"):
            continue  # Revalidate its known transfers with the localized gap.
        result["ir_semantics"].pop(ir, None)
    _remove_unmodeled(result, keep_modeled)
    remove_coverage_claims(result, supplied - keep_modeled - keep_unmodeled)
    for row in replacements:
        if "modeled" in row:
            result.setdefault("ir_semantics", {})[row["instruction_id"]] = deepcopy(row["modeled"])
        else:
            ir = row["instruction_id"]
            if slots[ir].get("retain_acquisition") and ir in candidate.get("ir_semantics", {}):
                result.setdefault("ir_semantics", {})[ir] = deepcopy(candidate["ir_semantics"][ir])
            result.setdefault("processing_gaps", []).extend(deepcopy(row["unmodeled_gaps"]))
    return result

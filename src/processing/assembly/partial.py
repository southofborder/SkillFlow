"""Keep independently valid records after a bounded correction."""
from copy import deepcopy

from skillflow.cfg.ir.references import cfg_instructions
from skillflow.common.source.evidence import json_pointer
from skillflow.common.validation import StructuralValidationError
from skillflow.processing.assembly.correction import _records
from skillflow.processing.assembly.fragments import validate_fragment
from skillflow.processing.assembly.records import _fragment_object, _kind, _parse
from skillflow.processing.compiler.controls import (
    _prefer_source_projections, assemble_outcome_dispatches, program_processing_controls,
)


def salvage_fragment(kind, raw, material, processing=None, *, validation_gaps=()):
    """Quarantine invalid whole records and retain explicit validation limits."""
    from skillflow.processing.contracts.limitations import validation_gap
    kind = _kind(kind)
    try:
        value = _fragment_object(kind, raw)
    except (ValueError, TypeError):
        return None, []
    if not _records(kind, value) or value.get("outcome") == "cannot_assess":
        return None, []
    value, gaps, upstream_gaps = deepcopy(value), [], deepcopy(list(validation_gaps))
    instructions = cfg_instructions(material["cfg"])
    requirements = {r["id"]: r for r in material.get("task", {}).get("requirements", [])}
    def task_gap(requirement):
        return {"requirement_id": requirement, "gaps": [{"reason": "A correspondence record failed deterministic validation; its unsupported preservation claim remains unresolved.",
                "evidences": deepcopy(requirements[requirement]["evidences"])}]}
    def add_gap(ir, diagnostics, unmodeled=True):
        if ir in instructions and not any(item["instruction_id"] == ir and item.get("origin") == "validation" for item in gaps):
            gap = validation_gap(ir, diagnostics, unmodeled=unmodeled)
            gaps.append(gap)
    attempted_bindings = set()
    repaired_acquisitions = set()
    if kind == "processing":
        from skillflow.processing.compiler.entries import (
            acquisition_ports, assemble_entry_transfers, scope_entry_gaps,
        )
        from skillflow.processing.compiler.calls import instantiate_transfers
        from skillflow.cfg.instantiation.templates import template_instances
        from skillflow.processing.contracts.limitations import unmodeled_ids
        from skillflow.common.source.files import task_source_files
        fixed = unmodeled_ids({"processing_gaps": upstream_gaps})
        entries = acquisition_ports(material)
        cfg = material["cfg"]
        files = task_source_files(material["source"])
        generated = program_processing_controls(cfg, files, owner=value)
        instances = template_instances(cfg)
        # A malformed record must still be removed by the normal typed
        # validation below. Recovery operates only on its proven signature.
        try:
            lowered = _parse(kind, value, cfg=material["cfg"], unit_cache=material.get("unit_cache"), files=files)
        except StructuralValidationError:
            pass
        else:
            value = lowered
            if isinstance(value.get("ir_semantics"), dict):
                skipped = fixed | unmodeled_ids(value)
                _prefer_source_projections(value["ir_semantics"], generated)
                for ir, row in generated.items():
                    if ir not in skipped:
                        value["ir_semantics"].setdefault(ir, row)
                value = instantiate_transfers(value, material["cfg"], fixed=fixed)
            for row in scope_entry_gaps(value, material, quarantine=True):
                add_gap(row["context"]["instruction_id"], [row], unmodeled=False)
            assemble_entry_transfers(value, material, fixed=fixed)
            assemble_outcome_dispatches(value, material, fixed=fixed)
            from skillflow.processing.compiler.handlers import assemble_handler_transfers
            # Leave contradictory authored rows for the normal per-record isolation loop below.
            assemble_handler_transfers(value, material, fixed=fixed, check_existing=False)
    for _ in range(len(_records(kind, value)) + len(instructions) + len(requirements) + 2):
        if kind == "processing":
            modeled = set(value.get("ir_semantics", {})) if isinstance(value.get("ir_semantics"), dict) else set()
            declared = {g.get("instruction_id") for g in (value.get("processing_gaps") or []) if isinstance(g, dict) and g.get("unmodeled")}
            # Defer missing-instance decisions until the template has been
            # accepted or isolated. _validate_fragment fills all proven rows.
            available = modeled | declared | generated.keys()
            deferred = {dest for dest, source in instances.items() if source in available}
            for ir in sorted(instructions.keys() - available - deferred - fixed):
                add_gap(ir, [{"code": "missing_processing", "path": json_pointer("ir_semantics", ir), "message": "No validated processing record is available."}])
        if kind == "task-correspondence":
            rows = value.setdefault("realizations", [])
            if isinstance(rows, list):
                known = {r.get("requirement_id") for r in rows if isinstance(r, dict)}
                rows.extend(task_gap(req) for req in requirements if req not in known)
        try:
            validated = validate_fragment(kind, value, material, processing, validation_gaps=[*upstream_gaps, *gaps])
            if kind == "processing" and not validated.get("ir_semantics") and not validated.get("processing_gaps"):
                return None, []
            return validated, gaps
        except StructuralValidationError as error:
            records = _records(kind, value)
            if kind == "processing":
                from skillflow.processing.generation.correction import remove_coverage_claims
                entry_errors = {ir for ir in entries.keys() - repaired_acquisitions - fixed
                                if any(row["path"] == json_pointer("ir_semantics", ir)
                                       or row["path"].startswith(json_pointer("ir_semantics", ir) + "/")
                                       for row in error.diagnostics)}
                if entry_errors:
                    # Only replace a failed *pure receive*. Other IRs retain
                    # the normal correction and quarantine rules.
                    repaired_acquisitions.update(entry_errors)
                    assemble_entry_transfers(value, material, repair=entry_errors, fixed=fixed)
                    continue
                rejected = {slot["instruction_id"]: row for row in error.diagnostics
                    if row["code"] == "instruction_coverage"
                    and (slot := row.get("context", {}).get("coverage_slot"))
                    and (slot["problem"] == "conflict" or slot["gap_paths"])}
                if rejected:
                    # Keep rejected claims as compiler diagnostics so a local
                    # revision can still supply the missing executable record.
                    remove_coverage_claims(value, rejected.keys())
                    for ir, row in rejected.items():
                        if not row["context"]["coverage_slot"]["fixed_unmodeled"]:
                            add_gap(ir, [row])
                    continue
            invalid = {key for key in records if any(row["path"] == key or row["path"].startswith(key + "/") for row in error.diagnostics)}
            if not invalid:
                return None, gaps
            def position(pointer):
                parent, token = pointer.rsplit("/", 1)
                return (parent, int(token) if isinstance(value.get(parent[1:]), list) else token)
            for pointer in sorted(invalid, key=position, reverse=True):
                record = records[pointer]
                field_name, token = pointer[1:].split("/", 1)
                container = value[field_name]
                key = int(token) if isinstance(container, list) else token.replace("~1", "/").replace("~0", "~")
                if kind == "processing" and field_name == "ir_semantics":
                    local = [row for row in error.diagnostics if row["path"] == pointer or row["path"].startswith(pointer + "/")]
                    if (key in instructions and key not in attempted_bindings and local
                            and all(row["code"] in {"source_action_binding", "source_action_order"} for row in local)):
                        from skillflow.processing.compiler.actions import recover_linear_bindings
                        attempted_bindings.add(key)
                        binding, reason = recover_linear_bindings(record, instructions[key], value)
                        if binding is not None:
                            record["action_bindings"] = binding
                            continue
                        local.append({"code": "source_action_unresolved", "path": pointer + "/action_bindings", "message": reason})
                    add_gap(key, local)
                elif kind == "sensitivity":
                    ir = record.get("instruction_id") if isinstance(record, dict) else None
                    for target in [ir] if ir in instructions else instructions:
                        add_gap(target, error.diagnostics, unmodeled=False)
                elif kind == "task-correspondence" and isinstance(record, dict):
                    reqs = {record.get("requirement_id")} | {g.get("requirement_id") for g in (record.get("demands") or []) if isinstance(g, dict)}
                    for req in reqs & requirements.keys():
                        rows = value.get("realizations", [])
                        rows[:] = [task_gap(req) if r.get("requirement_id") == req else r for r in rows]
                del container[key]
    return None, gaps

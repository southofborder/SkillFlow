"""Program-owned control records, protected outcomes and direct projections."""
from skillflow.common.source.evidence import json_pointer
from skillflow.common.validation import StructuralValidationError
from skillflow.processing.assembly.correction import _records
from skillflow.processing.assembly.records import _base_wire, _checkable_records, _reindex_diagnostics
from skillflow.processing.generation import response as flat


def _processing_probe(value, material, diagnostics, validation_gaps, expected):
    """Inspect independent typed records behind a diagnosed prerequisite error."""
    from skillflow.processing.contracts.limitations import validation_gap, unmodeled_ids
    from skillflow.processing.generation.correction import gap_positions

    hard_errors = [row for row in diagnostics if row["code"] != "instruction_coverage"]
    blocked_paths = {row["path"] for row in hard_errors}
    reported = list(diagnostics)
    records = _records("processing", value)
    original_locations = value.get("locations", {})
    fixed = unmodeled_ids({"processing_gaps": validation_gaps})
    positions = gap_positions(value)
    modeled = value.get("ir_semantics", {})
    overlaps = positions.keys() & modeled.keys() if isinstance(modeled, dict) else set()
    # Keep the modeled side for reference diagnostics. The coverage conflict
    # itself remains a rejection. Neither side is accepted by this probe.
    blocked_paths.update(json_pointer("processing_gaps", index) for ir in overlaps for index in positions[ir])
    blocked_paths.update(json_pointer("ir_semantics", ir) for ir in fixed)
    while True:
        projected, origins = _checkable_records("processing", value,
            unavailable=[{"path": path} for path in sorted(blocked_paths)])
        # Expressions whose local operations disappeared in the diagnostic
        # projection cannot establish an independent invalid target.
        surviving, expression_origins = [], {}
        for index, expression in enumerate(projected["expressions"]):
            target = expression.get("target", {})
            if "operation_path" in target and target["instruction_id"] not in projected["ir_semantics"]:
                continue
            expression_origins[json_pointer("expressions", len(surviving))] = origins[json_pointer("expressions", index)]
            surviving.append(expression)
        projected["expressions"] = surviving
        origins = {key: original for key, original in origins.items() if not key.startswith("/expressions/")}
        origins.update(expression_origins)
        unavailable = expected - set(projected["ir_semantics"]) - unmodeled_ids(projected) - fixed
        probe_gaps = [*validation_gaps, *(validation_gap(ir, [{"code": "record_diagnostic_only",
            "path": json_pointer("ir_semantics", ir), "message": "A missing sibling is excluded from this diagnostic-only check."}])
            for ir in sorted(unavailable))]
        try:
            flat.expand_processing(_base_wire(projected), material, validation_gaps=probe_gaps)
        except StructuralValidationError as error:
            rows = [row for row in error.diagnostics if any(row["path"] == prefix
                or row["path"].startswith(prefix + "/") for prefix in origins)]
            found = _reindex_diagnostics(rows, origins)
        else:
            return reported
        new_owners = set()
        for row in found:
            owner = next((key for key in records if row["path"] == key or row["path"].startswith(key + "/")), None)
            if owner is None:
                continue  # a projection-level rejection cannot license edits
            new_owners.add(owner)
            location = row.get("context", {}).get("current")
            unavailable_location = (row["message"].startswith("undefined location:") and isinstance(location, str)
                and isinstance(original_locations, dict) and location in original_locations
                and location not in projected["locations"])
            if not unavailable_location:
                reported.append(row)
        if not new_owners - blocked_paths:
            return reported
        blocked_paths.update(new_owners)


def assemble_outcome_dispatches(value, material, *, fixed=()):
    """Supply the control-only processing row for an already compiled outcome dispatch."""
    from skillflow.common.source.files import task_source_files
    from skillflow.processing.compiler.entries import _checked_gaps
    from skillflow.processing.generation.correction import gap_positions

    records = value["ir_semantics"]
    positions = gap_positions(value)
    gaps = value.get("processing_gaps", [])
    files = None
    resolved = set()
    for block in material["cfg"]["blocks"].values():
        if not block["instructions"]:
            continue
        terminal = block["instructions"][-1]
        meta = terminal.get("metadata", {})
        if terminal["opcode"] != "dispatch" or not meta.get("outcome_dispatch"):
            continue
        owner = terminal["id"]
        span = meta.get("source_span")
        if not span or owner in fixed:
            continue
        indexes = positions.get(owner, [])
        if indexes:
            if files is None:
                files = task_source_files(material["source"])
            if not _checked_gaps(terminal, value, indexes, files):
                continue
            if any(gaps[i].get("outputs") or gaps[i].get("locations") for i in indexes):
                continue
        if owner not in records:
            records[owner] = {"evidences": [{**span, "reason":
                "This terminator follows the named producer's return or throw continuation."}]}
            resolved.update(indexes)
    if resolved:
        value["processing_gaps"] = [gap for i, gap in enumerate(gaps) if i not in resolved]


def program_processing_controls(cfg, files, traversals=None, *, owner=None):
    """Exact executable control rows available without a semantic submission."""
    from skillflow.processing.compiler.arguments import argument_transfers
    from skillflow.processing.compiler.handlers import handler_transfers
    from skillflow.processing.compiler.calls import program_transfers
    from skillflow.processing.compiler.conditions import branch_transfers
    rows = {"ir_semantics": {}, "processing_gaps": []}
    assemble_outcome_dispatches(rows, {"cfg": cfg})
    generated = rows["ir_semantics"]
    generated.update(argument_transfers(cfg))
    generated.update(program_transfers(cfg, files))
    generated.update(branch_transfers(cfg, files))
    if any(ir["metadata"].get("origin_ref") for b in cfg["blocks"].values() for ir in b["instructions"]):
        from skillflow.processing.compiler.expressions import expression_transfers
        from skillflow.processing.compiler.collections import ordered_traversals
        from skillflow.processing.compiler.resource_states import resource_transfers
        generated.update(expression_transfers(cfg, files))
        generated.update(ordered_traversals(cfg, files) if traversals is None else traversals)
        states, locations = resource_transfers(cfg, files)
        generated.update(states)
        if states and owner is not None:
            owner.setdefault("locations", {}).update(locations)
            owner["ir_semantics"].update(states)
        # Generated projections and calculations obey the same exit contract
        # as authored units, including an error result exposed by the caller.
        from skillflow.processing.compiler.outcomes import complete_outcomes
        for block in cfg["blocks"].values():
            for ir in block["instructions"]:
                if ir["metadata"].get("protected_action") and ir["id"] in generated:
                    complete_outcomes(ir, generated[ir["id"]], locations)
    if any(b["instructions"] and b["instructions"][0]["opcode"] == "python_handler_merge" for b in cfg["blocks"].values()):
        generated.update(handler_transfers(cfg, files))
    return generated


def _prefer_source_projections(records, generated):
    """An exact local projection preserves guard values lost by a derived relation."""
    for key in records.keys() & generated.keys():
        segments = records[key].get("segments", [])
        exact = generated[key].get("segments", [])
        if (len(segments) != 1 or len(exact) != 1 or segments[0].get("mode") != "local"
                or segments[0].get("returns") or segments[0].get("model_inputs")):
            continue
        old, new = segments[0].get("ops"), exact[0].get("ops")
        if (old and new and all(op["op"] == "relate" and not op.get("demands") for op in old)
                and all(op["op"] == "select_part" for op in new)
                and len(old) == len(new) == len(records[key].get("output_bindings", []))):
            segments[0]["ops"] = new
            records[key]["output_bindings"] = generated[key]["output_bindings"]

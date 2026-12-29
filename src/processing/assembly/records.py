"""Read, locate and diagnose isolated annotation records."""
from copy import deepcopy

from pydantic import TypeAdapter, ValidationError

from skillflow.common.source.evidence import _json_object, json_pointer, resolve_pointer
from skillflow.common.types import Text
from skillflow.common.validation import StructuralValidationError, schema_error, structural_error
from skillflow.processing.generation import response as flat
from skillflow.processing.generation.records import ProcessingFragment, ProcessingIR
from skillflow.processing.sensitivity.response import ScopedSensitivity, SensitivityFragment
from skillflow.task.correspondence.response import (
    CorrespondenceFragment, OperationDemands, ScopedOperandGoal,
)


VERSION = "skillflow-document-fragments-v9"

# Independent Task extraction keeps its unchanged v5 correction contract.
TASK_CORRECTION_VERSION = "skillflow-document-fragments-v8"

_MODELS = {"processing": ProcessingFragment, "task-correspondence": CorrespondenceFragment,
           "sensitivity": SensitivityFragment}


def _kind(kind):
    return "task-correspondence" if kind == "mapping" else kind


def fragment_adapter(kind):
    return TypeAdapter(_MODELS[_kind(kind)])


def _fragment_object(kind, raw):
    if _kind(kind) == "processing":
        from skillflow.processing.generation.encoding import (
            ProcessingWireError, expand_processing_response,
        )
        from skillflow.processing.generation.diagnostics import processing_wire_diagnostics
        try:
            return expand_processing_response(raw)
        except ProcessingWireError as error:
            primary = structural_error("processing_wire", error.path, str(error))
            raise StructuralValidationError(primary.diagnostics + processing_wire_diagnostics(raw)) from error
        except (ValueError, TypeError) as error:
            # The original strict failure remains authoritative. Raw-pair
            # diagnostics never provide a parsed candidate or a salvage scope.
            primary = structural_error("json_format", "", str(error))
            raise StructuralValidationError(primary.diagnostics + processing_wire_diagnostics(raw)) from error
    value = _json_object(raw)
    # Keep the on-disk logical fragment and correction slots in explicit coordinates.
    return CorrespondenceFragment.bind_port(value) if _kind(kind) == "task-correspondence" else value


def _parse(kind, raw, processing=None, *, diagnostics=None, cfg=None, unit_cache=None, files=None, origins=None):
    try:
        value = _fragment_object(kind, raw)
    except StructuralValidationError:
        raise
    except (ValueError, TypeError) as error:
        raise structural_error("json_format", "", str(error)) from error
    found = []
    if kind == "processing" and cfg is not None:
        from skillflow.processing.compiler.lowering import lower_units
        value, found = lower_units(value, cfg, cache=unit_cache, files=files, origins=origins)
    found.extend(flat.format_diagnostics(value))
    if kind == "sensitivity" and processing is not None and isinstance(value.get("declarations"), list):
        for i, record in enumerate(value["declarations"]):
            if isinstance(record, dict) and isinstance(record.get("instruction_id"), str):
                try:
                    _sensitivity_evidence(record, processing, i)
                except StructuralValidationError as error:
                    found.extend(error.diagnostics)
    try:
        fragment_adapter(kind).validate_python(value)
    except ValidationError as error:
        found.extend(schema_error(error, candidate=value, schema=fragment_adapter(kind).json_schema()).diagnostics)
    if diagnostics is not None:
        diagnostics.extend(found)
    elif found:
        raise StructuralValidationError(found)
    return deepcopy(value)


def _checkable_records(kind, value, *, unavailable=()):
    """Diagnostic-only projection; it is never returned as an accepted answer.

    A malformed sibling must not prevent reference checks on a complete typed
    record. The original indexes are retained for every reported diagnostic.
    No record is repaired, and no semantic default is copied into the answer.
    """
    models = {
        "processing": {"ir_semantics": ProcessingIR, "locations": flat.FlatLocation,
            "expressions": flat.FlatSupplement, "processing_gaps": flat.FlatProcessingGap},
        "task-correspondence": {"realizations": flat.FlatRealization,
            "demands": ScopedOperandGoal, "operation_demands": OperationDemands},
        "sensitivity": {"declarations": ScopedSensitivity},
    }[kind]
    projected, origins = {}, {}
    for field_name, model in models.items():
        is_mapping = field_name in {"ir_semantics", "locations"}
        values = value.get(field_name)
        projected[field_name] = {} if is_mapping else []
        if not isinstance(values, dict if is_mapping else list):
            continue
        for key, record in (values.items() if is_mapping else enumerate(values)):
            pointer = json_pointer(field_name, key)
            if any(row["path"] == pointer or row["path"].startswith(pointer + "/") for row in unavailable):
                continue
            try:
                if is_mapping:
                    TypeAdapter(Text).validate_python(key)
                model.model_validate(record)
            except ValidationError:
                continue
            new_key = key if is_mapping else len(projected[field_name])
            if is_mapping:
                projected[field_name][key] = deepcopy(record)
            else:
                projected[field_name].append(deepcopy(record))
            origins[json_pointer(field_name, new_key)] = json_pointer(field_name, key)
    return projected, origins


def _reindex_diagnostics(rows, origins):
    result = []
    for diagnostic in rows:
        row = deepcopy(diagnostic)
        for prefix in sorted(origins, key=len, reverse=True):
            if row["path"] == prefix or row["path"].startswith(prefix + "/"):
                row["path"] = origins[prefix] + row["path"][len(prefix):]
                break
        result.append(row)
    return result


def _base_wire(processing):
    return {"outcome": "completed", "realizations": [], "demands": [],
            **deepcopy(processing)}


def _operation(processing, instruction, path):
    pointer = json_pointer("ir_semantics", instruction, *path)
    allowed = (path[::2] in (["segments", "ops"], ["segments", "body", "ops"],
        ["segments", "cases", "segments", "ops"], ["segments", "body", "cases", "segments", "ops"])
        and len(path) % 2 == 0 and all(type(index) is int and index >= 0 for index in path[1::2]))
    try:
        value = resolve_pointer(processing, pointer) if allowed else None
    except (KeyError, IndexError, ValueError, TypeError):
        value = None
    if not isinstance(value, dict) or "op" not in value:
        raise structural_error("operation_reference", "", "operation target must address an existing processing operation",
                               target=pointer)
    return value


def _sensitivity_evidence(record, processing, index):
    if record.get("evidences"):
        return deepcopy(record["evidences"])
    scope = record.get("case_path") or record.get("scope_path", [])
    path = ["ir_semantics", record["instruction_id"], *(scope if isinstance(scope, list) else [])]
    sources, _ = flat.nearest_source_evidence(processing, path)
    if sources:
        return sources
    raise structural_error("evidence_kind", f"/declarations/{index}/evidences",
        "sensitivity needs explicit source evidence or an existing source citation at its processing scope",
        inherited_from=json_pointer("ir_semantics", record["instruction_id"], *record.get("scope_path", []), "evidences"))

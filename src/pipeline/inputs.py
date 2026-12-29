"""Read the source, CFG and Task already bound to a verified document step."""

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.io.upstream import resolve_run_reference
from skillflow.processing.contracts.profiles import SCHEMA_VERSION
from skillflow.processing.material import checked_material, prepare_material

def resolve_material_owner(directory):
    from skillflow.common.io.manifests import read
    refs = read(directory / "inputs/references.json")
    return resolve_run_reference(directory, refs["source_owner"])


def resolve_task_owner(directory):
    from skillflow.common.io.manifests import read
    return resolve_run_reference(directory, read(directory / "manifest.json")["task_run_ref"])


def load_prepared_material(directory, manifest):
    """The caller validates the manifest and both inventories before loading."""
    from skillflow.pipeline.assembly import source_parts
    from skillflow.task.extraction.runner import load_task_run
    if manifest.get("preparation_status") != "ready" or manifest.get("upstream") is not None:
        raise ValueError("Expected a completed document-guided annotation")
    parts = source_parts(directory)
    task = load_task_run(resolve_run_reference(directory, manifest["task_run_ref"]))["task"]
    # The retained v23 annotation pins its own (read-only) interface rules.
    if manifest["identity"] == "skillflow-document-annotation-v23":
        from skillflow.processing.contracts.runtime import validate_runtime_contract
        runtime = validate_runtime_contract(parts["runtime_contract"], read_only=True)
        if runtime["version"] != "skillflow-abstract-runtime-v23":
            raise ValueError("Archived runtime contract differs from its annotation producer")
        value = prepare_material(parts["source"], parts["cfg"], task_baseline=task)
        value.update(version="security-profile-v24", runtime_contract=runtime)
    else:
        value = checked_material({"version": SCHEMA_VERSION, **parts, "task": task})
    if manifest["material_sha256"] != canonical_sha256(value):
        raise ValueError("Prepared material content identity differs")
    return value

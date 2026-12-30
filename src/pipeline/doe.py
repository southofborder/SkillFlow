"""Formal, deterministic DOE from one verified accepted joint annotation.

Upstream calls remain in the selected annotation. This stage binds its verified
propagation dependency and stores only its own analysis and restoration facts.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import re

from skillflow.common.io.atomic import atomic_write_chunks, atomic_write_text
from skillflow.common.llm.recording import canonical_sha256, implementation_provenance, sha_file
from skillflow.common.io.runs import exclusive_run
from skillflow.common.io.upstream import checked_run_path, make_run_reference, resolve_run_reference
from skillflow.common.source.evidence import _json_object
from skillflow.processing.contracts.joint import joint_source_files
from skillflow.processing.sensitivity.annotations import extract_sensitivity_candidate
from skillflow.propagation.facts.loading import PropagationMaterials
from skillflow.pipeline.propagation import check_propagation_unchanged, load_propagation_materials

from skillflow.propagation.backward.material import checked_demand_material
from skillflow.doe.review import (
    SensitivityReview, build_sensitivity_index, prepare_joint_sensitivity_review,
    validate_sensitivity_result, joint_demands,
)
from skillflow.doe.reporting.exposure import report_chunks
from skillflow.processing.contracts.evidence import (
    build_input_contract_review, checked_input_contract_review,
)


FORMAT_VERSION = 17
IDENTITY = f"skillflow-doe-run-v{FORMAT_VERSION}"
_MARKER = ".preparing.json"
_REVIEW_FILE = "audit/sensitivity-review.json"
_ARTIFACTS = frozenset({_REVIEW_FILE, "audit/index.json",
    "audit/demand-support.json", "audit/input-contract-review.json", "doe-result.json", "report.html", "report.md"})
_EDGE_FILE = "audit/input-edges.json"
_EDGE_ARTIFACTS = _ARTIFACTS | {_EDGE_FILE}
_POLICY = {"offline": True, "model_calls": 0, "execute_skill": False,
    "candidate_origin": "model_annotation", "declaration_coverage": "explicit_declarations_only",
    "global_minimality_proof": False, "indispensability_proof": False}
_SHARED_SINK_FIELDS = frozenset({"id", "boundary", "actual_payload", "related_requirements"})


def _read(path):
    return _json_object(Path(path).read_bytes().decode("utf-8"))


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _signed(value):
    return {**value, "manifest_sha256": canonical_sha256(value)}


def _check_signed(value, label):
    if value.get("manifest_sha256") != canonical_sha256({k: v for k, v in value.items() if k != "manifest_sha256"}):
        raise ValueError(label + " digest mismatch")


def _is_link(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _directory(run_dir):
    path = Path(run_dir).expanduser().absolute()
    for item in (path, *path.parents):
        if (item.exists() or item.is_symlink()) and _is_link(item):
            raise ValueError("Formal DOE does not follow directory links")
    if path.exists() and not path.is_dir():
        raise ValueError("Formal DOE run must be a directory")
    path = path.resolve()
    if path.exists() and any(_is_link(item) for item in path.rglob("*")):
        raise ValueError("Formal DOE does not follow artifact links")
    return path


def _check_implementation(value) -> None:
    if (not isinstance(value, dict) or set(value) != {"files", "sha256", "python"}
            or not isinstance(value["files"], dict) or not isinstance(value["python"], str)
            or any(not isinstance(name, str) or not isinstance(digest, str)
                   or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                   for name, digest in value["files"].items())
            or value["sha256"] != canonical_sha256(value["files"])):
        raise ValueError("DOE preparation implementation provenance differs")


def _inventory(directory, *, resumable, artifacts=_ARTIFACTS):
    allowed = artifacts | {_MARKER, ".runner.lock"} if resumable else {".runner.lock"}
    parents = {parent.as_posix() for name in allowed for parent in PurePosixPath(name).parents
               if parent.as_posix() != "."}
    for path in directory.rglob("*"):
        relative = path.relative_to(directory).as_posix()
        if _is_link(path):
            raise ValueError("Formal DOE does not follow artifact links")
        if path.is_dir():
            if relative not in parents:
                raise ValueError("Formal DOE requires a new or matching interrupted directory")
            continue
        temporary = re.fullmatch(r"\.(.+)\.[0-9a-f]{32}\.tmp", path.name)
        owner = (path.parent / temporary.group(1)).relative_to(directory).as_posix() if temporary else None
        if relative not in allowed and not (resumable and owner in allowed):
            raise ValueError("Formal DOE requires a new or matching interrupted directory")


def _write_matching(path, text):
    if path.exists() and path.read_bytes() != text.encode("utf-8"):
        raise ValueError("Interrupted formal DOE artifact differs: " + path.name)
    atomic_write_text(path, text)


def _model_bundle(source):
    loaded = source if isinstance(source, PropagationMaterials) else load_propagation_materials(source)
    if (loaded.provenance.get("kind") != "model_annotation"
            or not loaded.upstream_identity.get("accepted_response_sha256")):
        raise ValueError("Formal DOE requires an accepted model annotation, not an offline candidate")
    return loaded


def _demand_support(demand, result):
    """Keep only demand-specific checks; shared derivations/payloads live once."""
    return {key: deepcopy(value) for key, value in demand.items()
            if key not in {"goals", "derivations", "sinks"}} | {
        "extra_derivations": {key: deepcopy(value) for key, value in demand["derivations"].items()
                              if key not in result["derivations"]["demand"]},
        "sinks": [{key: deepcopy(value) for key, value in sink.items()
                   if key not in _SHARED_SINK_FIELDS - {"id"}} for sink in demand["sinks"]]}


def _restore_demand(result, support, goals):
    from skillflow.propagation.backward.results import DemandResult
    if set(support) != (set(DemandResult.model_fields) - {"goals", "derivations"} | {"extra_derivations"}):
        raise ValueError("Formal DOE demand support fields differ")
    sinks = {sink["id"]: sink for sink in result["sinks"]}
    if ([sink["id"] for sink in support["sinks"]] != [sink["id"] for sink in result["sinks"]]
            or any(set(sink) != {"id", "demanded_information", "conservative_retention",
                                "unestablished_ranges", "limitations"} for sink in support["sinks"])):
        raise ValueError("Formal DOE demand support coverage differs")
    if set(support["extra_derivations"]) & set(result["derivations"]["demand"]):
        raise ValueError("Formal DOE demand support duplicates shared derivations")
    value = {**{key: deepcopy(value) for key, value in support.items() if key != "extra_derivations"},
        "goals": deepcopy(goals),
        "derivations": {**deepcopy(support["extra_derivations"]), **deepcopy(result["derivations"]["demand"])},
        "sinks": [{**{key: deepcopy(sinks[row["id"]][key]) for key in _SHARED_SINK_FIELDS},
                   **deepcopy(row)} for row in support["sinks"]]}
    return value


def _index_snapshot(index):
    """Persist generated coordinates; declarations remain in the raw annotation."""
    return {"declarations": {identifier: {key: deepcopy(row[key]) for key in
            ("instruction_id", "scope_path", "declaration_index")}
            for identifier, row in index["declarations"].items()}}


def _validate(result, index, support, facts, annotation, input_contract_review, *, input_edges=None,
              expected_exposure=None):
    task = annotation["task"]
    demands = joint_demands(annotation)
    candidate = extract_sensitivity_candidate(annotation["raw_annotation"])
    facts, _task, annotation, _files = checked_demand_material(facts, task, annotation)
    full_index = build_sensitivity_index(annotation, candidate)
    if canonical_sha256(index) != canonical_sha256(_index_snapshot(full_index)):
        raise ValueError("Formal DOE declaration index differs from joint annotation")
    # A report saved before return binding normalization has only authored
    # seeds. Reconstruct its original goal list when validating that report.
    original = annotation["compiled_annotation"]["demands"]
    if len(demands["goals"]) != len(original):
        persisted = {s["goal_id"] for r in support["traceability"]["requirements"] for s in r["seeds"]}
        if persisted == {g["id"] for g in original}:
            demands["goals"] = original
    demand = _restore_demand(result, support, demands["goals"])
    validate_sensitivity_result(result, facts, task, annotation, demands, candidate, demand_result=demand,
                                input_contract_review=input_contract_review, input_edges=input_edges,
                                expected_exposure=expected_exposure)
    return SensitivityReview(deepcopy(result), full_index, demand, expected_exposure)


def _checked_task_provenance(annotation, provenance):
    """Keep processing acceptance distinct from the sealed Task's origin."""
    expected_sha = annotation["task"]["task_sha256"]
    value = deepcopy(provenance.get("task_provenance", {
        "kind": "unknown", "task_sha256": expected_sha}))
    if (not isinstance(value, dict) or set(value) != {"kind", "task_sha256"}
            or value["kind"] not in {"independent_task_run", "authored_fixture", "unknown"}
            or value["task_sha256"] != expected_sha):
        raise ValueError("DOE Task provenance differs from its sealed Task")
    return value


def _metadata(result, annotation, provenance):
    return {"candidate_origin": provenance.get("candidate_origin", "model_annotation"),
        "declaration_source": "accepted_joint_annotation",
        "task_provenance": _checked_task_provenance(annotation, provenance),
        "status": "complete", "model_calls": 0, "sink_count": len(result["sinks"]),
        "declaration_count": result["coverage"]["declarations"],
        "diagnostic_count": len(result["diagnostics"]), "business_filename": "doe-result.json"}


def _compute(facts, annotation, input_contract_review, input_edges=None):
    """The same zero-call computation for publication and failed-run replay."""
    review = prepare_joint_sensitivity_review(facts, annotation, input_contract_review=input_contract_review,
                                              input_edges=input_edges)
    result, index = review.to_dict(), _index_snapshot(review.index_dict())
    # Reuse the current demand snapshot when recording support evidence.
    demand = review._demand
    support = _demand_support(demand, result)
    # prepare_joint_sensitivity_review already validates the result and its
    # references. Reconstruction belongs to loading a saved result, not saving
    # the review we just computed.
    return review, result, index, support


def _checked_review(facts, annotation, value):
    files = joint_source_files(annotation["material"])
    if value is None:
        return build_input_contract_review(files=files, cfg=facts.cfg, annotation=annotation)
    return checked_input_contract_review(value, files=files, cfg=facts.cfg, annotation=annotation)


def _inputs(directory, facts, annotation, receipt, input_edges):
    if input_edges is None and (directory / _EDGE_FILE).is_file():
        input_edges = _read(directory / _EDGE_FILE)
    if receipt is None and (directory / "audit/input-contract-review.json").is_file():
        receipt = _read(directory / "audit/input-contract-review.json")
    receipt = _checked_review(facts, annotation, receipt)
    binding = {"input_contract_review_sha256": canonical_sha256(receipt)}
    if input_edges is not None:
        if input_edges.get("effective_cfg_sha256") != receipt["cfg_sha256"]:
            raise ValueError("Input edge decisions belong to a different effective CFG")
        binding["input_edges_sha256"] = canonical_sha256(input_edges)
    return receipt, input_edges, binding


def verify_uncommitted_doe(propagation_run, *, run_dir, input_contract_review=None, input_edges=None):
    """Recompute a failed computation without publishing or repairing artifacts.

    Its original exception is deliberately allowed to escape. A caller comparing
    the enclosing recorded run can then compare the genuine failure, rather than
    a missing-manifest error from the successful-result replay loader. Returning
    means the former computation failure did not recur, not a successful replay.
    """
    directory = _directory(run_dir)
    upstream = checked_run_path(propagation_run)
    if directory.is_relative_to(upstream) or upstream.is_relative_to(directory):
        raise ValueError("Formal DOE outputs cannot overlap propagation inputs")
    if (directory / "manifest.json").exists():
        raise ValueError("Uncommitted DOE verification requires no published manifest")
    loaded = _model_bundle(upstream)
    annotation = loaded.annotation
    receipt, input_edges, binding = _inputs(directory, loaded, annotation, input_contract_review, input_edges)
    expected = {"identity": IDENTITY, "schema_version": FORMAT_VERSION,
        "upstream": make_run_reference(directory, upstream),
        "upstream_identity": loaded.upstream_identity,
        "implementation": implementation_provenance(), **binding}
    marker_path = directory / _MARKER
    if marker_path.exists():
        marker = _read(marker_path)
        _check_signed(marker, "Formal DOE preparation marker")
        if (set(marker) != set(expected) | {"created_at", "manifest_sha256"}
                or any(canonical_sha256(marker.get(k)) != canonical_sha256(v)
                       for k, v in expected.items())):
            raise ValueError("Interrupted formal DOE input or implementation differs")
    _inventory(directory, resumable=marker_path.exists(), artifacts=_EDGE_ARTIFACTS if input_edges is not None else _ARTIFACTS)
    _compute(loaded, annotation, receipt, input_edges)


def run_doe(propagation_run, *, run_dir, input_contract_review=None, input_edges=None):
    """Freeze a checked model-derived propagation run and compute DOE once.

    Accept a run directory or the propagation owner's committed in-memory result.
    No Task, demand or sensitivity override is accepted. Restarts re-use a
    matching committed result; interrupted saves can resume with identical input.
    """
    directory = _directory(run_dir)
    reuse = isinstance(propagation_run, PropagationMaterials)
    if reuse and propagation_run.run_dir is None:
        raise ValueError("Formal DOE requires a committed propagation run")
    upstream = checked_run_path(propagation_run.run_dir if reuse else propagation_run)
    if directory.is_relative_to(upstream) or upstream.is_relative_to(directory):
        raise ValueError("Formal DOE outputs cannot overlap propagation inputs")
    loaded = _model_bundle(propagation_run if reuse else upstream)
    reference = make_run_reference(directory, upstream)
    if reference["manifest_sha256"] != loaded.upstream_identity["manifest_sha256"]:
        raise ValueError("Propagation manifest changed before DOE calculation")
    facts, annotation = loaded, loaded.annotation
    receipt, input_edges, binding = _inputs(directory, facts, annotation, input_contract_review, input_edges)
    artifacts = _EDGE_ARTIFACTS if input_edges is not None else _ARTIFACTS
    expected = {"identity": IDENTITY, "schema_version": FORMAT_VERSION,
        "upstream": reference,
        "upstream_identity": loaded.upstream_identity,
        "implementation": implementation_provenance(), **binding}
    with exclusive_run(directory):
        if (directory / "manifest.json").exists():
            if reuse:
                check_propagation_unchanged(upstream, loaded.manifest)
            stored = _load_materials(directory, _read(directory / "manifest.json"), upstream=loaded)
            if any(canonical_sha256(stored["manifest"].get(key)) != canonical_sha256(value)
                   for key, value in expected.items()):
                raise ValueError("Existing formal DOE input or implementation differs")
            return stored
        marker_path = directory / _MARKER
        if marker_path.exists():
            marker = _read(marker_path)
            _check_signed(marker, "Formal DOE preparation marker")
            if (set(marker) != set(expected) | {"created_at", "manifest_sha256"}
                    or any(canonical_sha256(marker.get(k)) != canonical_sha256(v)
                           for k, v in expected.items())):
                raise ValueError("Interrupted formal DOE input or implementation differs")
            _inventory(directory, resumable=True, artifacts=artifacts)
        else:
            _inventory(directory, resumable=False)
            marker = _signed({**expected, "created_at": _now()})
            atomic_write_text(marker_path, _json(marker))
        if input_edges is not None:
            _write_matching(directory / _EDGE_FILE, _json(input_edges))
        # One demand worklist, then sensitivity uses that same solved demand.
        review, result, index, support = _compute(facts, annotation, receipt, input_edges)
        values = {"audit/index.json": index, "audit/demand-support.json": support,
                  "audit/input-contract-review.json": receipt, _REVIEW_FILE: result,
                  "doe-result.json": review.exposure}
        for name, value in values.items():
            _write_matching(directory / name, _json(value))
        metadata = _metadata(result, annotation, loaded.provenance)
        for name in ("report.html", "report.md"):
            atomic_write_chunks(directory / name, report_chunks(review.exposure, markdown=name.endswith(".md")),
                                match_existing=True)
        check_propagation_unchanged(upstream, loaded.manifest)
        manifest = _signed({**expected, "created_at": marker["created_at"], "committed_at": _now(),
            "status": review.exposure["status"], "metadata": metadata,
            "result_sha256": canonical_sha256(review.exposure), "review_sha256": canonical_sha256(result),
            "index_sha256": canonical_sha256(index),
            "support_sha256": canonical_sha256(support),
            "artifacts": {name: sha_file(directory / name) for name in sorted(artifacts)},
            "policy": {**_POLICY, "candidate_origin": metadata["candidate_origin"]}})
        atomic_write_text(directory / "manifest.json", _json(manifest))
        return _loaded_result(manifest, loaded, review.exposure, review, support, receipt, input_edges)


def _load_materials(directory, manifest, *, upstream=None):
    if manifest.get("schema_version") != FORMAT_VERSION or manifest.get("identity") != IDENTITY:
        raise ValueError("Unsupported formal DOE run version")
    _check_signed(manifest, "Formal DOE manifest")
    has_edges = "input_edges_sha256" in manifest
    artifacts = _EDGE_ARTIFACTS if has_edges else _ARTIFACTS
    fields = {"identity", "schema_version", "upstream", "upstream_identity",
        "implementation", "created_at", "committed_at", "status", "metadata",
        "result_sha256", "index_sha256", "support_sha256", "input_contract_review_sha256", "artifacts", "policy", "manifest_sha256"}
    fields.add("review_sha256")
    if has_edges:
        fields.add("input_edges_sha256")
    if set(manifest) != fields:
        raise ValueError("Formal DOE manifest fields differ")
    _check_implementation(manifest["implementation"])
    policy = {**_POLICY, "candidate_origin": manifest["metadata"].get("candidate_origin")}
    if (canonical_sha256(manifest["policy"]) != canonical_sha256(policy)
            or set(manifest["artifacts"]) != artifacts):
        raise ValueError("Formal DOE policy or artifact inventory differs")
    for name, digest in manifest["artifacts"].items():
        if sha_file(directory / name) != digest:
            raise ValueError("Formal DOE artifact digest mismatch: " + name)
    public, index = _read(directory / "doe-result.json"), _read(directory / "audit/index.json")
    result = _read(directory / _REVIEW_FILE)
    if result.get("schema_version") != "skillflow-sensitivity-review-v13":
        raise ValueError("Formal DOE and sensitivity result versions differ")
    support = _read(directory / "audit/demand-support.json")
    persisted = {"result": public, "index": index, "support": support, "review": result}
    for key, value in persisted.items():
        if canonical_sha256(value) != manifest[key + "_sha256"]:
            raise ValueError("Formal DOE " + key + " digest mismatch")
    # Upstream owns accepted call recovery. Never relabel an authored fixture as
    # a model response, and never silently substitute another propagation run.
    origin = resolve_run_reference(directory, manifest["upstream"])
    if upstream is None:
        upstream = _model_bundle(origin)
    if canonical_sha256(upstream.upstream_identity) != canonical_sha256(manifest["upstream_identity"]):
        raise ValueError("Formal DOE input differs from verified propagation material")
    facts, annotation = upstream, upstream.annotation
    receipt = _checked_review(facts, annotation, _read(directory / "audit/input-contract-review.json"))
    if canonical_sha256(receipt) != manifest["input_contract_review_sha256"]:
        raise ValueError("Formal DOE input-contract review digest mismatch")
    input_edges = _read(directory / _EDGE_FILE) if has_edges else None
    if has_edges and (canonical_sha256(input_edges) != manifest["input_edges_sha256"]
                      or input_edges.get("effective_cfg_sha256") != receipt["cfg_sha256"]):
        raise ValueError("Formal DOE input edges differ from the selected graph or source decisions")
    review = _validate(result, index, support, facts, annotation, receipt, input_edges=input_edges,
                       expected_exposure=public)
    metadata = _metadata(result, annotation, upstream.provenance)
    if "task_provenance" not in manifest["metadata"]:
        # Existing current-format runs stay byte-for-byte intact. Their missing
        # field never means independent extraction; the checked origin is
        # exposed in the read-only return view below.
        metadata.pop("task_provenance")
    if (manifest["status"] != public["status"]
            or canonical_sha256(manifest["metadata"]) != canonical_sha256(metadata)):
        raise ValueError("Formal DOE status or metadata differs")
    return _loaded_result(manifest, upstream, public, review, support, receipt, input_edges)


def _loaded_result(manifest, upstream, result, review, support, receipt, input_edges=None):
    """Use one verified bundle for both newly saved and loaded DOE results."""
    annotation = upstream.annotation
    loaded = {"manifest": deepcopy(manifest), "materials": upstream, "annotation": annotation,
            "result": result, "review": review, "support": support,
            "input_contract_review": deepcopy(receipt),
            "upstream_identity": deepcopy(upstream.upstream_identity),
            "task_provenance": _checked_task_provenance(annotation, upstream.provenance)}
    if input_edges is not None:
        loaded["input_edges"] = input_edges
    return loaded


def load_doe_run(run_dir):
    """Read frozen content and accepted upstream identity without solving."""
    directory = _directory(run_dir)
    return _load_materials(directory, _read(directory / "manifest.json"))


def replay_doe(run_dir, *, input_edges=None):
    """Recompute once from frozen inputs; save no duplicate final result."""
    directory = _directory(run_dir)
    with exclusive_run(directory):
        loaded = load_doe_run(directory)
        current = implementation_provenance()
        if canonical_sha256(current) != canonical_sha256(loaded["manifest"]["implementation"]):
            raise ValueError("Formal DOE implementation identity changed")
        if input_edges is not None and canonical_sha256(input_edges) != loaded["manifest"].get("input_edges_sha256"):
            raise ValueError("Formal DOE replay input edges differ from the saved decisions")
        review, result, index, support = _compute(loaded["materials"], loaded["annotation"],
            loaded["input_contract_review"], loaded.get("input_edges"))
        actual = {"result": review.exposure, "review": result, "index": index, "support": support}
        differences = [key for key, value in actual.items()
                       if canonical_sha256(value) != loaded["manifest"][key + "_sha256"]]
        summary = {"identity": loaded["manifest"]["identity"], "status": "mismatch" if differences else "matched",
            "replayed_at": _now(), "model_calls": 0, "differences": differences,
            "result_sha256": canonical_sha256(actual["result"]), "implementation_sha256": current["sha256"]}
        summary["counts"] = review.exposure["counts"]
        atomic_write_text(directory / "replay-summary.json", _json(summary))
        if differences:
            raise ValueError("Formal DOE replay differs; see replay-summary.json")
        return summary

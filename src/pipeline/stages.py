"""Recorded document steps and complete-object submissions."""
import json

from skillflow.common.io.artifacts import ArtifactWriter
from skillflow.common.io.manifests import checked_manifest, file_reference, read, resolve_file, seal
from skillflow.common.io.runs import exclusive_run
from skillflow.common.io.upstream import checked_run_path, make_run_reference, resolve_run_reference
from skillflow.common.llm.recording import (
    canonical_sha256, implementation_provenance, injected_factory, now, sha_file,
    validated_trace,
)
from skillflow.common.llm.semantic_failure import SemanticFailure
from skillflow.common.llm.settings import analysis_config
from skillflow.common.llm.structural_correction import (
    ResponseChain, StructuralCorrectionLimitReached, chain_counts,
)
from skillflow.common.source.evidence import _json_object
from skillflow.common.source.snapshot import read_snapshot
from skillflow.common.validation import StructuralValidationError, structural_error


STEP_IDENTITY = "skillflow-document-step-v21"
ANNOTATION_IDENTITY = "skillflow-document-annotation-v25"

# Archived annotations pin the runtime rules in force at their capture.
READABLE_ANNOTATION_IDENTITIES = {ANNOTATION_IDENTITY, "skillflow-document-annotation-v24", "skillflow-document-annotation-v23"}
FRAGMENT_KINDS = {name + "_fragment": name for name in
                  ("processing", "task-correspondence", "sensitivity")}
_SCOPED = ("processing_revision", "sensitivity_revision", "correspondence_revision")


def _local_counts(directory, prefix):
    try:
        return chain_counts(directory, prefix)
    except Exception:
        return {"status": "unavailable"}


def _same_decision(left, right):
    return (canonical_sha256({key: value for key, value in left.items() if key != "counts"})
            == canonical_sha256({key: value for key, value in right.items() if key != "counts"}))


def processing_revision_evidence(owner):
    """Recover rejected rows from the bound terminal attempt, never as executable input."""
    result = read(owner / "result.json")
    gaps = result.get("validation_gaps", [])
    if not gaps:
        return [], {}
    from skillflow.common.llm.json_normalization import normalize_response
    from skillflow.common.llm.recording import read_json
    from skillflow.processing.generation.encoding import expand_processing_response
    chain = read(owner / "calls/chain.json")
    if (result.get("response_chain_sha256") != canonical_sha256(chain) or not chain["attempts"]
            or result.get("status") != "partial" or result.get("accepted_call") is not None):
        raise ValueError("Rejected processing records require a bound partial processing decision")
    attempt = chain["attempts"][-1]
    if attempt["status"] != "structural_invalid" or attempt["call"] != f"calls/a{len(chain['attempts']):03d}":
        raise ValueError("Rejected processing attempt does not match the terminal validation")
    folder = owner / attempt["call"]
    validation = read(folder / "validation.json")
    response = read_json(folder / "response.json")
    if (canonical_sha256(validation) != attempt["validation_sha256"]
            or canonical_sha256(response) != validation["response_sha256"]):
        raise ValueError("Rejected processing response or diagnostics differ from the terminal chain")
    merged = folder / "merged-candidate.json"
    candidate = read_json(merged) if merged.is_file() else normalize_response(response)[0]
    if canonical_sha256(candidate) != validation["candidate_sha256"]:
        raise ValueError("Rejected processing candidate differs from its terminal validation")
    records = expand_processing_response(candidate).get("ir_semantics", {})
    ids = {gap["instruction_id"] for gap in gaps}
    owners = result.get("rejected_owners", {})
    return gaps, {ir: records[owners.get(ir, ir)] for ir in sorted(ids) if owners.get(ir, ir) in records}


def scoped_dependencies(run, kind):
    graph = run / "graph/initial.json"
    current = (run / "manifest.json").is_file() and read(run / "manifest.json").get("policy", {}).get("review_protocol") == "independent-edges-v2"
    review = run / ("audit/processing-targets.json" if current else "review/result.json")
    step = run / "steps" / kind / "result.json"
    prefix = [step] + ([run / "steps/processing/result.json"]
                      if kind in {"sensitivity", "task-correspondence"} else [])
    return [*prefix, graph, review, run / "revision" / (kind + "-scope.json")]


def _step_context(directory, manifest):
    """Resolve explicit owners; never copy the full material into a step."""
    context = manifest.get("context", {})
    value = {"slot_revisions": True,
             "full_revision": directory.name.startswith("revision-")}
    if manifest.get("require_processing_records"):
        value["require_processing_records"] = True
    if manifest.get("explicit_task_outputs"):
        value["explicit_task_outputs"] = True
    if manifest.get("kind") == "graph_facts_v1":
        from skillflow.cfg.construction.validation import has_outcome_contract, local_definition_step
        value["require_local_definitions"] = local_definition_step(manifest)
        value["defer_calls"] = manifest.get("defer_calls", False)
        value["check_outcome_routes"] = has_outcome_contract(manifest)
    for name in ("source_owner", "task_run", "processing_step"):
        if name in context:
            value[name] = resolve_run_reference(directory, context[name])
    for name in ("cfg_path", "processing_candidate_path", "processing_scope_path",
                 "sensitivity_scope_path", "task-correspondence_scope_path"):
        if name in context:
            value[name] = resolve_file(directory, context[name])
    if "source_owner" in value:
        value["source"] = read_snapshot(value["source_owner"])[1]
        value["files"] = {"skill/" + row["path"]: row["content"] for row in value["source"]["files"]}
    if "task_run" in value:
        from skillflow.task.extraction.runner import load_task_run
        value["task"] = load_task_run(value["task_run"])["task"]
    if "cfg_path" in value:
        graph = read(value["cfg_path"])
        value["cfg"] = graph.get("cfg", graph)
        if manifest["kind"] == "processing_fragment" and graph.get("assembly", {}).get("defer_calls"):
            from skillflow.processing.binding import definition_scope
            value["definitions"] = graph["assembly"]["facts"]
            value["validation_gaps"] = definition_scope(value["cfg"])
            value["unit_cache"] = {}
    if "processing_scope_path" in value:
        from skillflow.processing.assembly.revision import processing_scope
        run = directory.parent.parent
        old_step = run / "steps/processing"
        expected_paths = scoped_dependencies(run, "processing")
        _, old_graph, review, path = expected_paths
        if (directory.name != "revision-processing" or value["processing_scope_path"] != path
                or [resolve_file(directory, ref) for ref in manifest["dependencies"][-4:]]
                   != expected_paths):
            raise ValueError("Scoped processing does not bind its original record owners")
        previous = load_step(old_step)
        findings = (read(review).get("review") or {}).get("findings", [])
        gaps, rejected = processing_revision_evidence(old_step)
        expected = processing_scope(read(old_graph)["cfg"], value["cfg"], findings, previous,
            validation_gaps=gaps, rejected_records=rejected, current_joins=True,
            scoped_rechecks=manifest["identity"] == STEP_IDENTITY)
        if expected is None or expected != read(path):
            raise ValueError("Processing revision scope differs from its bound dependency proof")
        value["processing_revision"] = {"scope": expected, "previous": previous}
        value["validation_gaps"] = expected["retained_validation_gaps"]
    if "processing_step" in value:
        value["processing"] = load_step(value["processing_step"])
        value["validation_gaps"] = read(value["processing_step"] / "result.json").get("validation_gaps", [])
    if "sensitivity_scope_path" in value:
        from skillflow.processing.sensitivity.revision import sensitivity_scope
        run = directory.parent.parent
        old_step, old_processing = run / "steps/sensitivity", run / "steps/processing"
        expected_paths = scoped_dependencies(run, "sensitivity")
        _, _, old_graph, review, path = expected_paths
        if (directory.name != "revision-sensitivity" or value["sensitivity_scope_path"] != path
                or [resolve_file(directory, ref) for ref in manifest["dependencies"][-5:]]
                   != expected_paths):
            raise ValueError("Scoped sensitivity does not bind its original record owners")
        previous = load_step(old_step)
        findings = (read(review).get("review") or {}).get("findings", [])
        expected = sensitivity_scope(read(old_graph)["cfg"], value["cfg"], load_step(old_processing),
                                     value["processing"], findings, previous)
        if expected != read(path):
            raise ValueError("Sensitivity revision scope differs from its bound dependency proof")
        value["sensitivity_revision"] = {"scope": expected, "previous": previous}
    if "task-correspondence_scope_path" in value:
        from skillflow.task.correspondence.revision import correspondence_scope
        run = directory.parent.parent
        old_step = run / "steps/task-correspondence"
        expected_paths = scoped_dependencies(run, "task-correspondence")
        _, _, old_graph, review, path = expected_paths
        if (directory.name != "revision-task-correspondence" or value["task-correspondence_scope_path"] != path
                or [resolve_file(directory, ref) for ref in manifest["dependencies"][-5:]] != expected_paths):
            raise ValueError("Scoped Task correspondence does not bind its original record owners")
        previous = load_step(old_step)
        old_context = _step_context(old_step, checked_manifest(old_step, manifest["identity"]))
        findings = (read(review).get("review") or {}).get("findings", [])
        expected = correspondence_scope(read(old_graph)["cfg"], value["cfg"], old_context["processing"],
            value["processing"], old_context["task"], value["task"], findings, previous,
            old_validation_gaps=old_context["validation_gaps"], new_validation_gaps=value["validation_gaps"])
        if expected is None or expected != read(path):
            raise ValueError("Task correspondence revision scope differs from its bound dependency proof")
        value["correspondence_revision"] = {"scope": expected, "previous": previous}
    if manifest["kind"] in {"full_annotation", "flat_annotation"}:
        from skillflow.processing.material import prepare_material
        value["material"] = prepare_material(value["source"], value["cfg"],
            task_baseline=value["task"])
    return value


def _fragment_material(context):
    if "task" in context:
        from skillflow.processing.material import prepare_material
        material = prepare_material(context["source"], context["cfg"], task_baseline=context["task"])
        if context.get("explicit_task_outputs"):
            material["explicit_task_outputs"] = True
        return material
    value = {key: context[key] for key in ("source", "cfg", "task", "require_processing_records", "unit_cache") if key in context}
    return value


def _correction_strategy(kind, context=None):
    from skillflow.cfg.construction.validation import FACTS, GraphFactsCorrection
    if kind == FACTS:
        return GraphFactsCorrection(context["files"],
                                    require_local_definitions=context.get("require_local_definitions", False),
                                    defer_calls=context.get("defer_calls", False))
    if kind in FRAGMENT_KINDS:
        if any((context or {}).get(key) for key in _SCOPED):
            return None
        from skillflow.processing.assembly.correction import fragment_correction_strategy
        strategy = fragment_correction_strategy(FRAGMENT_KINDS[kind])
        strategy.files = (context or {}).get("files")
        if strategy.kind == "processing" and context and "cfg" in context:
            from skillflow.cfg.ir.references import cfg_instructions
            strategy.instruction_ids = set(cfg_instructions(context["cfg"]))
        return strategy
    return None


def _bind_strategy(kind, context):
    from skillflow.cfg.construction.validation import FACTS
    strategy = _correction_strategy(kind, context)
    if kind == FACTS:
        context["graph_facts_strategy"] = strategy
    return strategy


def _run_candidate(chain, kind, context):
    value, gaps = _select_candidate(chain, kind, context)
    if "definitions" in context:
        from skillflow.processing.binding import execution_processing
        context["definition_rules"] = value
        context["definition_errors"] = gaps or []
        graph, value, errors = execution_processing(context["cfg"], context["definitions"],
            value, context["source"], gaps or (), measure=context.setdefault("timings", {}),
            rejected_owners=context.setdefault("rejected_owners", {}))
        context["execution"] = graph
        gaps = errors or None
    return value, gaps


def _select_candidate(chain, kind, context):
    """Keep validated independent records without accepting a failed whole answer."""
    try:
        value = chain.run()
        return value, (context.get("validation_gaps") or None) if context.get("processing_revision") else None
    except StructuralCorrectionLimitReached:
        if context.get("require_local_definitions"):
            from skillflow.cfg.construction.validation import local_summary_fallback
            local = local_summary_fallback(chain.last_candidate, context["files"],
                                           defer_calls=context.get("defer_calls", False))
            if local is not None:
                return local
        if ("_revision_partial" in context and context["revision_slots"]["raw_sha256"]
                == canonical_sha256(chain.last_candidate)):
            return context["_revision_partial"]
        if kind not in FRAGMENT_KINDS or any(context.get(key) for key in _SCOPED):
            raise
        from skillflow.processing.assembly.partial import salvage_fragment
        raw, entry_gaps = chain.last_candidate, []
        if kind == "sensitivity_fragment":
            from skillflow.processing.sensitivity.entries import retain_valid_entries
            raw, entry_gaps = retain_valid_entries(raw, context["cfg"], context["processing"], context["files"])
            if raw is None:
                raise
        value, gaps = salvage_fragment(FRAGMENT_KINDS[kind], raw,
            _fragment_material(context), processing=context.get("processing"),
            validation_gaps=context.get("validation_gaps", []))
        if value is None and kind == "sensitivity_fragment" and entry_gaps and raw == {"declarations": []}:
            # Every submitted record had a verified, localized rejection.
            # Preserve explicit partial coverage without declaring any seed.
            value = raw
        if value is None:
            raise
        return value, [*entry_gaps, *gaps]


def validate_step(kind, response, *, context=None, check_observations=False):
    if kind in FRAGMENT_KINDS:
        if context and context.get("slot_revisions"):
            context.pop("_revision_partial",None)
            context.pop("revision_slots",None)
            if context.get("full_revision") and not any(context.get(k) for k in _SCOPED):
                from skillflow.processing.assembly.merge import full_revision
                result = full_revision(FRAGMENT_KINDS[kind],response,context,_fragment_material(context))
                if result is not None:
                    value, gaps, receipt = result
                    context["revision_slots"] = receipt
                    if receipt["diagnostics"]:
                        context["_revision_partial"] = value, gaps
                        raise StructuralValidationError(receipt["diagnostics"])
                    return value
        if context and context.get("slot_revisions") and any(context.get(k) for k in _SCOPED):
            from skillflow.processing.assembly.merge import assemble_revision
            value, gaps, receipt = assemble_revision(FRAGMENT_KINDS[kind], response, context, _fragment_material(context))
            context["revision_slots"] = receipt
            if receipt["diagnostics"] or gaps:
                context["_revision_partial"] = value, gaps
                raise StructuralValidationError(receipt["diagnostics"] or [
                    {"code":"revision_upstream_gap", "path":"/ir_semantics/" + gap["instruction_id"],
                     "message":"A previously recorded validation gap remains at this instruction."} for gap in gaps])
            return value
        from skillflow.processing.assembly.fragments import validate_fragment
        revision = (context or {}).get("processing_revision")
        if revision:
            from skillflow.processing.assembly.revision import merge_processing_revision
            response = merge_processing_revision(revision["previous"], revision["scope"], response, files=context.get("files"))
        revision = (context or {}).get("sensitivity_revision")
        if revision:
            from skillflow.processing.sensitivity.revision import merge_sensitivity_revision
            response = merge_sensitivity_revision(revision["previous"], revision["scope"], response, files=context["files"])
        elif kind == "sensitivity_fragment":
            from skillflow.processing.sensitivity.entries import entry_catalogue, resolve_labels
            from skillflow.cfg.ir.references import cfg_instructions
            catalogue = entry_catalogue(context["cfg"], context["processing"])
            response = resolve_labels(response, catalogue, cfg_instructions(context["cfg"]), context["files"])
        revision = (context or {}).get("correspondence_revision")
        if revision:
            from skillflow.task.correspondence.revision import merge_correspondence_revision
            response = merge_correspondence_revision(revision["previous"], revision["scope"], response)
        return validate_fragment(FRAGMENT_KINDS[kind], response, _fragment_material(context or {}),
                                 processing=(context or {}).get("processing"),
                                 check_observations=check_observations,
                                 validation_gaps=(context or {}).get("validation_gaps", []))
    if kind in {"document", "flow_document"}:
        if isinstance(response, dict) or (isinstance(response, str) and response.lstrip().startswith('{')):
            try:
                failure = _json_object(response) if isinstance(response, str) else response
            except (ValueError, TypeError):
                failure = None
            if isinstance(failure, dict) and failure.get("outcome") == "cannot_assess" and kind == "flow_document":
                raise structural_error("whole_failure_forbidden", "/outcome",
                    "Return supported flow and source-located unresolved relationships, not a whole-analysis refusal")
            if isinstance(failure, dict) and failure.get("outcome") == "cannot_assess" and context and "source" in context:
                from skillflow.task.extraction.material import prepare_task_material
                from skillflow.task.extraction.services import validate_task_response
                validate_task_response(failure, prepare_task_material(context["source"]))
        if not isinstance(response, str) or not response.strip():
            raise structural_error("document", "", "Return a nonempty Markdown working document")
        return response
    context = context or {}
    try:
        value = _json_object(response)
    except (ValueError, TypeError) as error:
        raise structural_error("json_format", "", str(error)) from error
    from skillflow.cfg.construction.validation import FACTS, validate_graph
    if kind == FACTS:
        return validate_graph(kind, value, context)
    if kind == "full_annotation":
        from skillflow.processing.assembly.services import compile_response
        return compile_response(value, context["material"])[0]
    if kind == "flat_annotation":
        from skillflow.processing.generation.response import compile_flat_response
        return compile_flat_response(value, context["material"])[0]
    raise ValueError(f"Unsupported document step: {kind}")


def prepare_step(directory, prompt, *, kind, dependencies=(), context=None, max_corrections=None, config=None,
                 defer_calls=False):
    from skillflow.cfg.construction.validation import FACTS, GRAPH_CORRECTIONS, ROUTE_CONTRACT
    if kind == FACTS and (max_corrections is None or max_corrections > GRAPH_CORRECTIONS):
        max_corrections = GRAPH_CORRECTIONS
    directory, writer = checked_run_path(directory), ArtifactWriter(())
    config = analysis_config(config)
    context = context or {}
    allowed = {"source_owner", "cfg_path", "task_run", "processing_step", "processing_candidate_path",
               "processing_scope_path", "sensitivity_scope_path",
               "task-correspondence_scope_path"}
    if set(context) - allowed:
        raise ValueError("Unknown document-step context")
    required = {
        "full_annotation": {"source_owner", "cfg_path", "task_run"},
        "flat_annotation": {"source_owner", "cfg_path", "task_run"},
        "graph_facts_v1": {"source_owner"},
        "processing_fragment": {"source_owner", "cfg_path"},
        "task-correspondence_fragment": {"source_owner", "cfg_path", "task_run", "processing_step"},
        "sensitivity_fragment": {"source_owner", "cfg_path", "processing_step"}}.get(kind, set())
    if not required <= set(context):
        raise ValueError("Missing document-step context: " + ", ".join(sorted(required-set(context))))
    if "processing_candidate_path" in context and (kind != "processing_fragment" or "processing_scope_path" in context):
        raise ValueError("A saved processing answer supplies the full processing step")
    if "processing_scope_path" in context and (kind != "processing_fragment" or max_corrections != 0):
        raise ValueError("A scoped processing repair uses one bounded request")
    if "sensitivity_scope_path" in context and (kind != "sensitivity_fragment" or max_corrections != 0):
        raise ValueError("A scoped sensitivity repair uses at most one bounded request")
    if "task-correspondence_scope_path" in context and (kind != "task-correspondence_fragment" or max_corrections != 0):
        raise ValueError("A scoped Task correspondence repair uses at most one bounded request")
    refs = {}
    if kind in {"processing_fragment", "sensitivity_fragment"} and "task_run" in context:
        raise ValueError("Processing and sensitivity steps must not receive the Task")
    for name in ("source_owner", "task_run", "processing_step"):
        if name in context:
            refs[name] = make_run_reference(directory, context[name])
    for name in ("cfg_path", "processing_candidate_path", "processing_scope_path",
                 "sensitivity_scope_path", "task-correspondence_scope_path"):
        if name in context:
            refs[name] = file_reference(directory, context[name])
    directory.mkdir(parents=True, exist_ok=True)
    existing = {path.name for path in directory.iterdir()}
    if existing:
        if existing != {"prompt.txt"} or (directory / "prompt.txt").read_bytes() != prompt.encode("utf-8"):
            raise ValueError("Step preparation requires an empty directory or the identical prompt-only interruption")
    else:
        (directory / "prompt.txt").write_bytes(prompt.encode("utf-8"))
    manifest = seal({"identity": STEP_IDENTITY, "created_at": now(), "kind": kind,
        **({"defer_calls": True} if kind == FACTS and defer_calls else {}),
        **({"require_processing_records": True, "scoped_precision": True} if kind == "processing_fragment" else {}),
        **({"explicit_task_outputs": True, "check_observations": max_corrections != 0}
           if kind == "task-correspondence_fragment" else {}),
        **({"graph_route_contract": ROUTE_CONTRACT} if kind == FACTS else {}),
        "max_corrections": max_corrections,
        "config": config, "implementation": implementation_provenance(),
        "context": refs,
        "dependencies": [file_reference(directory, path) for path in dependencies],
        "files": {"prompt.txt": sha_file(directory / "prompt.txt")}})
    writer.json(directory / "manifest.json", manifest)
    return manifest


def _program_scope(context):
    if "processing_candidate_path" in context:
        return {"scope_sha256": sha_file(context["processing_candidate_path"])}
    revision = context.get("sensitivity_revision") or context.get("correspondence_revision")
    if revision is not None and not revision["scope"]["slots"]:
        return revision["scope"]
    return None


def _program_fragment(directory, manifest, context, writer, replay, *, recompute=True):
    if (directory / "calls").exists():
        raise ValueError("A program-only fragment cannot contain model calls")
    path = directory / "value.json"
    candidate = context.get("processing_candidate_path")
    if candidate and replay and not recompute:
        value = read(path)
    else:
        raw = read(candidate) if candidate else {"slots": []}
        value = validate_step(manifest["kind"], raw, context=context)
    if replay:
        if recompute and read(path) != value:
            raise ValueError("Program-carried fragment differs")
    else:
        writer.json(path, value)
    result = {"identity": manifest["identity"], "value_file": "value.json", "value_sha256": sha_file(path),
              ("processing_candidate_sha256" if candidate else "program_revision_sha256"): _program_scope(context)["scope_sha256"]}
    if replay:
        if read(directory / "result.json") != result:
            raise ValueError("Program-carried revision receipt differs")
    else:
        writer.json(directory / "result.json", result)
    return value


def run_step(directory, *, client=None, replay=False, stop_event=None, config=None, execution=None):
    directory, writer = checked_run_path(directory), ArtifactWriter(())
    if replay and client is not None:
        raise ValueError("Replay cannot accept a live client")
    with exclusive_run(directory):
        manifest = checked_manifest(directory, STEP_IDENTITY, recompute=True)
        saved_config = analysis_config(manifest["config"])
        if manifest["config"] != saved_config or (config is not None and analysis_config(config) != saved_config):
            raise ValueError("Document step configuration differs")
        context = _step_context(directory, manifest)
        for dep in manifest["dependencies"]:
            resolve_file(directory, dep)
        if _program_scope(context) is not None:
            if client is not None:
                raise ValueError("A program-carried fragment does not take a model client")
            return _program_fragment(directory, manifest, context, writer, replay)
        chain = ResponseChain(directory, prefix="calls", base_prompt=(directory / "prompt.txt").read_bytes().decode(),
            request_kind="document_guided_" + manifest["kind"], config=saved_config, writer=writer,
            validate=lambda raw: validate_step(manifest["kind"], raw, context=context,
                check_observations=manifest.get("check_observations", False) and len(chain.attempts) == 1),
            client_factory=None if client is None else injected_factory(client), replay=replay,
            max_corrections=manifest.get("max_corrections"), stop_event=stop_event,
            correction_strategy=_bind_strategy(manifest["kind"], context),
            validation_evidence=lambda candidate: (
                context["revision_slots"] if context.get("revision_slots")
                and context["revision_slots"]["raw_sha256"] == canonical_sha256(candidate) else None),
            interruption=(read(directory / "result.json").get("interruption")
                          if replay and (directory / "result.json").exists() else None))
        try:
            value, salvage = _run_candidate(chain, manifest["kind"], context)
        except SemanticFailure as error:
            result = {"identity": STEP_IDENTITY, "status": "semantic_failure", "failure": error.failure,
                "response_chain_sha256": canonical_sha256(chain.snapshot()), "counts": _local_counts(directory, "calls")}
            if replay:
                if not _same_decision(read(directory / "result.json"), result):
                    raise ValueError("Replayed semantic failure differs")
            else:
                writer.json(directory / "result.json", result)
            raise
        except StructuralCorrectionLimitReached as error:
            result = {"identity": STEP_IDENTITY, "status": "structural_failure", "reason": str(error),
                "response_chain_sha256": canonical_sha256(chain.snapshot()), "counts": _local_counts(directory, "calls")}
            if replay:
                if not _same_decision(read(directory / "result.json"), result):
                    raise ValueError("Replayed structural failure differs")
            else:
                writer.json(directory / "result.json", result)
            raise
        except KeyboardInterrupt:
            result = {"identity": STEP_IDENTITY, "status": "interrupted", "interruption": chain.cursor,
                "response_chain_sha256": canonical_sha256(chain.snapshot()), "counts": _local_counts(directory, "calls")}
            if replay:
                if not _same_decision(read(directory / "result.json"), result):
                    raise ValueError("Replayed stage interruption differs")
            else:
                writer.json(directory / "result.json", result)
            raise
        encoded = value.encode("utf-8") if isinstance(value, str) else None
        name = "document.md" if encoded is not None else "value.json"
        if replay:
            saved = (directory / name).read_bytes().decode() if encoded is not None else read(directory / name)
            if saved != value:
                raise ValueError("Replayed document step differs")
        else:
            if encoded is not None:
                (directory / name).write_bytes(encoded)
            else:
                writer.json(directory / name, value)
        result = {"identity": STEP_IDENTITY, "accepted_call": chain.accepted_call,
            "value_file": name, "value_sha256": sha_file(directory / name),
            "response_chain_sha256": canonical_sha256(chain.snapshot()), "counts": _local_counts(directory, "calls")}
        if "execution" in context:
            result["execution_sha256"] = canonical_sha256(context["execution"])
            if context["rejected_owners"]:
                result["rejected_owners"] = context["rejected_owners"]
            if execution is not None:
                execution.update(cfg=context["execution"], timings=context["timings"])
            if not replay:
                writer.json(directory / "definitions.json", {"rules": context["definition_rules"],
                    "validation_gaps": context["definition_errors"]})
                writer.json(directory / "timings.json", context["timings"])
        if (context.get("revision_slots") is not None and
                context["revision_slots"]["raw_sha256"] == canonical_sha256(chain.last_candidate)):
            result["revision_slots"] = context["revision_slots"]
        if salvage is not None:
            result.update(status="partial", validation_gaps=salvage,
                          reason=("Missing local function bodies remain as call-site summaries after graph corrections"
                                  if context.get("require_local_definitions") else
                                  "Only independently validated records are available after the single correction"))
        if replay:
            if not _same_decision(read(directory / "result.json"), result):
                raise ValueError("Replayed step selection or counts differ")
        else:
            writer.json(directory / "result.json", result)
        return value


def _saved_step_value(directory, manifest):
    """Read an already validated value without replaying semantic corrections.

    Bytes and terminal selection remain checked. Explicit recomputation below
    is responsible for reconstructing normalization, record replacement and
    semantic validation from the archived answers.
    """
    result = read(directory / "result.json")
    chain = read(directory / "calls/chain.json")
    expected_name = "document.md" if manifest["kind"] in {"document", "flow_document"} else "value.json"
    if (result.get("identity") != STEP_IDENTITY or result.get("value_file") != expected_name
            or result.get("value_sha256") != sha_file(directory / expected_name)
            or result.get("response_chain_sha256") != canonical_sha256(chain)
            or result.get("accepted_call") != chain.get("accepted_call")
            or chain.get("prefix") != "calls"
            or chain.get("request_kind") != "document_guided_" + manifest["kind"]):
        raise ValueError("Accepted document step differs from its request chain")
    attempts = chain.get("attempts", [])
    partial = result.get("status") == "partial"
    if (not attempts or (partial and (chain.get("accepted_call") is not None
            or attempts[-1].get("status") != "structural_invalid"
            or not isinstance(result.get("validation_gaps"), list)))
            or (not partial and (attempts[-1].get("status") != "valid"
                or attempts[-1].get("call") != chain.get("accepted_call")
                or "validation_gaps" in result))):
        raise ValueError("Saved validation coverage differs from its recorded terminal decision")
    for number, row in enumerate(attempts, 1):
        if row.get("call") != f"calls/a{number:03d}":
            raise ValueError("Saved request sequence differs")
        owner = directory / row["call"]
        for name, key in (("request.json", "request_sha256"), ("call.json", "call_sha256"),
                          ("validation.json", "validation_sha256")):
            digest = sha_file(owner / name) if name == "call.json" else canonical_sha256(read(owner / name))
            if digest != row.get(key):
                raise ValueError("Saved request artifact changed: " + row["call"] + "/" + name)
        validation = read(owner / "validation.json")
        normalization = owner / "normalization.json"
        if (canonical_sha256(read(normalization)) if normalization.is_file() else None) != validation.get("normalization_sha256"):
            raise ValueError("Saved request normalization changed: " + row["call"])
        if number == len(attempts):
            receipt = result.get("revision_slots")
            if ((validation.get("revision_slots_sha256") is not None or receipt is not None)
                    and (not isinstance(receipt,dict) or canonical_sha256(receipt) != validation.get("revision_slots_sha256")
                        or receipt["raw_sha256"] != validation["candidate_sha256"]
                        or receipt.get("assembled_sha256") != canonical_sha256(read(directory / expected_name))
                        or receipt.get("validation_gaps_sha256") != canonical_sha256(result.get("validation_gaps",[])))):
                raise ValueError("Saved revision slot assembly differs from its verified terminal decision")
        call = read(owner / "call.json")
        trace = validated_trace(owner / "transport.json")
        if (len(trace) != 1 or trace[0].get("status") != "complete"
                or trace[0].get("response") != call.get("response") or trace[0].get("prompt") != call.get("prompt")):
            raise ValueError("Saved request transport changed: " + row["call"])
        if (call.get("status") != "complete"
                or canonical_sha256(call.get("response")) != call.get("response_sha256")
                or canonical_sha256(json.loads((owner / "response.json").read_bytes().decode("utf-8"))) != call.get("response_sha256")
                or canonical_sha256((owner / "prompt.txt").read_bytes().decode("utf-8")) != call.get("prompt_sha256")):
            raise ValueError("Saved request response or prompt changed: " + row["call"])
    return ((directory / expected_name).read_bytes().decode("utf-8")
            if expected_name == "document.md" else read(directory / expected_name))


def load_step(directory, *, recompute=False):
    directory = checked_run_path(directory)
    manifest = checked_manifest(directory, STEP_IDENTITY, recompute=recompute)
    config = analysis_config(manifest["config"])
    if manifest["config"] != config:
        raise ValueError("Document step configuration differs")
    context = _step_context(directory, manifest)
    for dep in manifest["dependencies"]:
        resolve_file(directory, dep)
    if _program_scope(context) is not None:
        return _program_fragment(directory, manifest, context, ArtifactWriter(()), True,
                                 recompute=recompute or "processing_candidate_path" not in context)
    if not recompute:
        return _saved_step_value(directory, manifest)
    chain = ResponseChain(directory, prefix="calls", base_prompt=(directory / "prompt.txt").read_bytes().decode(),
        request_kind="document_guided_" + manifest["kind"], config=config, writer=ArtifactWriter(()),
        validate=lambda raw: validate_step(manifest["kind"], raw, context=context,
            check_observations=manifest.get("check_observations", False) and len(chain.attempts) == 1),
        replay=True, read_only=True,
        max_corrections=manifest.get("max_corrections"),
        correction_strategy=_bind_strategy(manifest["kind"], context))
    value, salvage = _run_candidate(chain, manifest["kind"], context)
    result = read(directory / "result.json")
    if (result["value_sha256"] != sha_file(directory / result["value_file"])
            or result["accepted_call"] != chain.accepted_call
            or result["response_chain_sha256"] != canonical_sha256(chain.snapshot())):
        raise ValueError("Accepted document step differs from its request chain")
    saved = ((directory / result["value_file"]).read_bytes().decode() if manifest["kind"] in {"document", "flow_document"}
             else read(directory / result["value_file"]))
    if saved != value:
        raise ValueError("Saved step differs from its actual response")
    if (result.get("validation_gaps") != salvage
            or (result.get("status") == "partial") != (salvage is not None)):
        raise ValueError("Saved validation coverage differs from its actual failed response")
    return value

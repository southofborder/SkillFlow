"""Assemble six isolated inputs, then review candidate edges before propagation."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from copy import deepcopy
from html import escape
from queue import Empty, Queue
from threading import Event

from skillflow.common.io.artifacts import ArtifactWriter
from skillflow.common.source.snapshot import freeze_input, read_snapshot
from skillflow.common.llm.request_errors import ModelRequestFailure
from skillflow.common.llm.recording import (
    canonical_sha256, implementation_provenance, now, SavedCallFailure,
)
from skillflow.common.io.runs import exclusive_run
from skillflow.common.llm.semantic_failure import SemanticFailure
from skillflow.common.llm.structural_correction import chain_counts, StructuralCorrectionLimitReached
from skillflow.common.io.upstream import checked_run_path
from skillflow.cfg.construction.validation import GRAPH_CORRECTIONS
from skillflow.common.llm.settings import analysis_config
from skillflow.common.io.manifests import (
    checked_manifest, file_reference, inventory, read, resolve_file, seal,
)
from skillflow.pipeline.stages import prepare_step, run_step
from skillflow.pipeline.assembly import save_assembled_annotation

IDENTITY = "skillflow-document-guided-run-v26"
SOURCE_IDENTITY = "skillflow-document-source-v6"
POLICY = {"independent_requests": True, "whole_objects": True, "normal_semantic_calls": 7,
          "annotation_assembly": "program", "whole_analysis_refusal": False,
          "workers": 2, "semantic_repairs": 1, "structural_corrections": 1, "graph_corrections": GRAPH_CORRECTIONS,
          "source_only_task": True, "task_mapping_reads_sensitivity": False,
          "abstraction": "finite_loop_summaries", "member_demand_markers": "scoped_nested",
          "semantic_source_view": "complete_frozen_source",
          "downstream_presentation": "exact-shared-fragment-input-v1",
          "delivery_preflight": "final-adapter-prefix-and-sections-v1",
          "dispatch_successors": "binary", "ordinary_write_default": "replace",
          "review_protocol": "independent-edges-v2", "review_request_failure": "retain_fields_v1",
          "address_identity": "typed_value_address_separation_v1",
          "execution_failure_scope": "actual_dependency_rows_v1",
          "accepted_upstream": "immutable_selected_cfg_v1",
          "review_validation": "strict-record-isolation-v1",
          "processing_presentation": "exact-shared-values-v1",
          "processing_wire_guidance": "complete-grammar-v1",
          "processing_format_diagnostics": "bounded-raw-pairs-v1",
          "cfg_correction_scope": "program-facts-finite-slots-v1",
          "cfg_assembly": "program",
          "cfg_validation": "aggregate_preflight_compiler_v1",
          "shared_repair_admission": "local_processing_validation_v1",
          "repair_request_failure": "retain_original_bound_bundle_v1",
          "fatal_phase_replay": "recorded_artifact_bound_frontier_v3",
          "input_contract_review": "compiled_fields",
          "submission_self_check": True,
          "monitor_model_calls": 0, "usage_required": False}
WRITER = ArtifactWriter(())
NAMES = ("task", "flow", "graph", "processing", "task-correspondence", "sensitivity")
UPSTREAM = NAMES[:4]
FIXED_UPSTREAM = frozenset(NAMES[:3])
FRAGMENTS = frozenset(NAMES[3:])
DOWNSTREAM_REQUESTS = FRAGMENTS | {"edges"} | {"revision-" + name for name in FRAGMENTS}
GLOBAL_REQUIREMENTS = ("Preserve source obligations, actual input versions and recipient pairing. "
                       "Retain conflicts without unsupported precedence. A local excerpt cannot override the Skill. "
                       "Do not infer saved-file ownership from names or a shared analysis label.")
DEPS = {"task": (), "flow": (), "graph": ("flow",),
        "processing": ("flow", "graph"), "task-correspondence": ("task", "graph", "processing"),
        "sensitivity": ("graph", "processing")}


def processing_targets(gaps):
    """The only admissible local revision targets are actual compiler failures."""
    return sorted({g["instruction_id"] for g in gaps
                   if g.get("origin") == "validation" and g.get("validation_errors")})


def _validation_scope(gaps):
    # A different diagnostic for the same omitted rule does not change the
    # facts available to Task correspondence or sensitivity.
    return {(g["instruction_id"], g["unmodeled"], tuple(g["outputs"]), tuple(g["locations"]), g["control"])
            for g in gaps}


def _initial():
    return {"status": "prepared", "stage": "task", "repair_used": False, "graph_review": None,
            "annotation_review": None, "repair_review": None,
            "selected_annotation": None, "diagnostic_only": True,
            "limitations": [], "stages": {}}


def _failure_reason(error):
    """Replay preserves the original request failure, not its saved-call wrapper."""
    kind = error.error_type if isinstance(error, SavedCallFailure) else type(error).__name__
    return kind + ": " + str(error)


def _confirmed_request_failure(error):
    """Known-ended delivery failures only; never process or record uncertainty."""
    return (not getattr(error, "recording_failed", False)
            and (isinstance(error, ModelRequestFailure)
                 or (isinstance(error, SavedCallFailure)
                     and error.error_type in {"ModelRequestFailure", "InputTooLarge"})))


def _counts(run):
    counts = {"logical_calls": 0, "structural_corrections": 0, "json_normalizations": 0}
    try:
        fixed_upstream = "revalidated_upstream" in read(run / "manifest.json")
        inherited_history = dict(counts)
        for path in sorted(run.rglob("chain.json")):
            relative = path.relative_to(run).parts
            if "transport" in relative:
                continue
            observed = chain_counts(path.parent.parent, path.parent.name)
            ledger = inherited_history if fixed_upstream and relative[0] == "inherited" else counts
            for key in counts:
                ledger[key] += observed.get(key, 0)
        if (run / "edges/calls/edges/a001/call.json").exists():
            counts["logical_calls"] += 1
        if fixed_upstream:
            counts.update(scope="fresh_downstream_requests", inherited_history=inherited_history)
    except Exception:
        return {"status": "unavailable"}
    return counts


def _save(run, result, *, replay=False):
    value = {**deepcopy(result), "identity": IDENTITY, "counts": _counts(run)}
    if value.get("doe"):
        # Until publication the stage receipts must still agree with the
        # underlying validators, including when replaying a failed run.
        for step in value["stages"].values():
            if step["status"] in {"partial", "incomplete"}:
                step["status"] = "processed"
    if replay:
        saved = read(run / "result.json")
        if value["counts"].get("scope") == "fresh_downstream_requests" and saved.get("counts") != value["counts"]:
            raise ValueError("Replayed fresh and inherited request counts differ")
        if canonical_sha256({key: item for key, item in saved.items() if key != "counts"}) != canonical_sha256({
                key: item for key, item in value.items() if key != "counts"}):
            raise ValueError("Replayed guided decisions differ from saved results")
        return saved
    WRITER.json(run / "result.json", value)
    try:
        policy = ("Task, flow and graph are inherited. Processing was recompiled from a saved answer. "
                  "Only Task correspondence, sensitivity and candidate review need fresh responses."
                  if value["stages"].get("processing", {}).get("origin") == "revalidated_processing" else
                  "The Task and flow are inherited. The first graph answer was revalidated offline. "
                  "Up to four normal downstream requests and local corrections use two workers."
                  if value["counts"].get("scope") == "fresh_downstream_requests" else
                  "Up to seven normal analysis calls including one candidate review, program-assembled annotation; two dependency-aware workers; no model monitoring calls.")
        if value.get("stop_after") == "processing":
            policy = "Stop after processing and graph certification. No edge review, propagation or DOE."
        lines = ["# Document-guided analysis", "", f"Status: {value['status']}; stage: {value['stage']}.",
                 "", policy,
                 "", "| Stage | Status |", "|---|---|"]
        lines += [f"| {name} | {row['status']} |" for name, row in sorted(value["stages"].items())]
        lines += ["", "Local call counts: " + str(value["counts"])]
        if value.get("reason"):
            lines += ["", "Reason: " + value["reason"]]
        if value.get("doe"):
            counts = value["doe"]
            lines += ["", "## Data overexposure",
                      ("DOE risk detected." if counts['boundary_items'] else "No DOE risk detected."),
                      f"{counts['boundary_items']} boundary items in {counts['chains']} exposure chains.",
                      "", "[DOE report](doe/report.md) · [DOE results](doe/doe-result.json)"]
        elif value["limitations"]:
            lines += ["", *["- " + item for item in value["limitations"]]]
        text = "\n".join(lines) + "\n"
        (run / "report.md").write_text(text, encoding="utf-8")
        links = [("selection.json", "Selected bundle"), ("graph/selected.json", "Complete CFG"),
                 ("edges/cfg.json", "Effective CFG"), ("doe/doe-result.json", "DOE results"),
                 ("doe/report.html", "DOE")]
        html = "".join(f'<li><a href="{path}">{label}</a></li>' for path, label in links if (run / path).exists())
        (run / "index.html").write_text("<!doctype html><meta charset='utf-8'><title>Document-guided analysis</title>"
            "<style>body{max-width:1100px;margin:32px auto;font:17px/1.7 system-ui}pre{white-space:pre-wrap}</style>"
            + "<pre>" + escape(text) + "</pre><ul>" + html + "</ul>", encoding="utf-8")
    except OSError:
        pass
    return value


def prepare(input, *, run_dir, config=None, stop_after=None, task_flow_from=None, processing_gate=False):
    """Freeze source and policy without any client, probe or profile."""
    config = analysis_config(config)
    if processing_gate and stop_after:
        raise ValueError("Choose either conditional continuation or a terminal checkpoint")
    if stop_after not in (None, "processing") or (task_flow_from and stop_after != "processing"):
        raise ValueError("Task/flow-only reuse is for the processing checkpoint")
    run, source = checked_run_path(run_dir), checked_run_path(input)
    if source.is_dir() and (run.is_relative_to(source) or source.is_relative_to(run)):
        raise ValueError("Run and source directories must not overlap")
    run.mkdir(parents=True, exist_ok=True)
    with exclusive_run(run):
        if any(path.name != ".runner.lock" for path in run.iterdir()):
            raise ValueError("Preparation requires a new empty directory")
        freeze_input(source, run / "source", WRITER)
        WRITER.json(run / "source/manifest.json", seal({"identity": SOURCE_IDENTITY,
            "implementation": implementation_provenance(), "files": inventory(run / "source")}))
        scope, frozen = {}, {}
        if processing_gate:
            scope["processing_gate"] = True
        if stop_after:
            scope["stop_after"] = stop_after
        if task_flow_from:
            from shutil import copyfile
            donor = checked_run_path(task_flow_from)
            if read_snapshot(donor / "source")[1]["source_sha256"] != read_snapshot(run / "source")[1]["source_sha256"]:
                raise ValueError("Task and flow belong to a different source snapshot")
            scope["task_flow_origin"] = {"run": str(donor), "producer": read(donor / "manifest.json")["implementation"]["sha256"]}
            for key in ("task/task.json", "task/result.json", "steps/flow/document.md", "steps/flow/result.json"):
                target = run / "inherited" / key
                target.parent.mkdir(exist_ok=True, parents=True)
                copyfile(donor / key, target)
            frozen = {"inherited/" + key: sha for key, sha in inventory(run / "inherited").items()}
        manifest = seal({"identity": IDENTITY, "created_at": now(), "policy": POLICY, **scope,
            "implementation": implementation_provenance(), "config": config, "files": frozen,
            "source": file_reference(run, run / "source/manifest.json")})
        WRITER.json(run / "manifest.json", manifest)
        _save(run, _initial())
    return manifest


def prepare_from_accepted_cfg(parent, *, run_dir, config=None):
    """Prepare a separate run from bound accepted upstream values, without new calls."""
    from skillflow.pipeline.reuse import prepare_from_accepted_cfg as prepare_accepted
    return prepare_accepted(parent, run_dir=run_dir, config=config)


def prepare_from_revalidated_graph(parent, *, run_dir, config=None, renderer=None, processing_step=None):
    """Recompile the original graph and optionally a saved processing answer."""
    from skillflow.pipeline.recompile import prepare
    return prepare(parent, run_dir=run_dir, config=config, renderer=renderer, processing_step=processing_step)


def _verify(run):
    manifest = checked_manifest(run, IDENTITY, recompute=True)
    config = analysis_config(manifest["config"])
    if manifest["policy"] != POLICY or manifest["config"] != config:
        raise ValueError("Document-guided policy or configuration differs")
    resolve_file(run, manifest["source"])
    checked_manifest(run / "source", SOURCE_IDENTITY)
    read_snapshot(run / "source")
    return config


def _stable(path, value, replay):
    if path.exists():
        if read(path) != value:
            raise ValueError("Saved candidate differs: " + str(path))
    elif replay:
        raise ValueError("Missing candidate during replay: " + str(path))
    else:
        WRITER.json(path, value)
    return path


def _certificate(run, label, graph, replay, renderer, certificate_origin=None):
    from skillflow.cfg.lean.controlled import recertify_inherited, render_controlled, verify_controlled
    from skillflow.cfg.ir.cfg import ControlFlowGraph
    target = run / "graph" / label / "controlled.json"
    cfg = ControlFlowGraph.model_validate(graph)
    if certificate_origin is not None:
        local = recertify_inherited(target.read_bytes(), expected_sha256=certificate_origin["sha256"],
                                    cfg=cfg, executable=renderer)
        receipt = {
            "identity": "skillflow-inherited-controlled-verification-v1",
            "inherited_document": certificate_origin, "local_certificate": local,
        }
        receipt_path = target.with_name("local-verification.json")
        if receipt_path.exists():
            if canonical_sha256(read(receipt_path)) != canonical_sha256(receipt):
                raise ValueError("Local graph verification receipt differs from the reproduced proof")
        elif replay:
            raise ValueError("Missing local graph verification receipt")
        else:
            WRITER.json(receipt_path, receipt)
    elif target.exists():
        verify_controlled(read(target), cfg=cfg, executable=renderer)
    elif replay:
        raise ValueError("Missing graph certificate")
    else:
        # Rendering already performs the complete certified roundtrip.
        WRITER.json(target, render_controlled(cfg, executable=renderer))


def _replay_interrupted(run, saved, config):
    """Verify recorded stage cursors without replaying a nondeterministic schedule."""
    from skillflow.task.extraction.runner import run_task
    from skillflow.pipeline.assembly import load_annotation
    if (run / "task/manifest.json").exists():
        run_task(run / "task", config=config, replay=True, max_corrections=1)
    for manifest in sorted((run / "steps").glob("*/manifest.json")):
        owner = manifest.parent
        expected = read(owner / "result.json") if (owner / "result.json").exists() else {}
        try:
            run_step(owner, replay=True, config=config)
        except KeyboardInterrupt:
            if expected.get("status") != "interrupted":
                raise ValueError("Unrecorded stage interruption")
        except SemanticFailure:
            if expected.get("status") != "semantic_failure":
                raise
        except StructuralCorrectionLimitReached:
            if expected.get("status") != "structural_failure":
                raise
        except Exception as error:
            if (isinstance(error, SavedCallFailure) and error.error_type == "KeyboardInterrupt"
                    and expected.get("status") == "interrupted"
                    and not getattr(error, "recording_failed", False)):
                continue
            retained = saved.get("stages", {}).get(owner.name, {})
            if not (owner.name.startswith("revision-")
                    and retained.get("status") == "request_failure"
                    and saved.get("selected_annotation") == "annotation"
                    and _confirmed_request_failure(error)
                    and retained.get("reason") == _failure_reason(error)):
                raise
    for owner in (run / "annotation", run / "revision/annotation"):
        if (owner / "manifest.json").exists():
            load_annotation(owner)
    if (run / "selection.json").exists():
        for reference in read(run / "selection.json").values():
            resolve_file(run, reference)
    return saved


class _StageFailure(Exception):
    def __init__(self, status, reason, failure=None):
        super().__init__(reason)
        self.status, self.failure = status, failure


def _accept_processing(run, values, errors, review, replay):
    """Call the local source reviewer once, after graph certification and before scheduling consumers."""
    path = run / "audit/processing-review.json"
    blockers = [f"{key}: {detail['reason']}" for key, detail in errors.items()]
    decision = {}
    if "processing" in values:
        graph, rules = values["graph"]["value"], values["processing"]["value"]
        ids = {ir["id"] for block in graph["blocks"].values() for ir in block["instructions"]}
        decision.update(graph_sha256=canonical_sha256(graph), processing_sha256=canonical_sha256(rules),
                        total=len(ids), compiled=len(rules["ir_semantics"]))
        if ids != rules["ir_semantics"].keys() or any(g.get("unmodeled") for g in rules.get("processing_gaps", [])):
            blockers.append("Missing executable processing rules")
    if not blockers:
        if replay or path.exists():
            local = read(path)["review"]
        elif review is not None:
            local = review(run, values)
        else:
            raise ValueError("This run requires a local processing review")
        decision["review"] = local
        blockers.extend(local["blockers"])
    decision.update(accepted=not blockers, blockers=sorted(blockers))
    _stable(path, decision, replay)
    return decision


def run(run_dir, *, client_factory=None, replay=False, renderer=None, progress=None,
        processing_review=None, edge_conflicts=None):
    from skillflow.task.extraction.runner import prepare_task_run, run_task, load_task_run
    from skillflow.processing.contracts.runtime import runtime_contract
    from skillflow.cfg.construction.prompts import build_flow_prompt, build_graph_facts_prompt
    from skillflow.processing.assembly.prompts import build_fragment_prompt
    from skillflow.processing.generation.prompts import build_processing_revision_prompt
    from skillflow.processing.sensitivity.prompts import build_sensitivity_revision_prompt
    from skillflow.task.correspondence.prompts import build_correspondence_revision_prompt
    from skillflow.cfg.construction.validation import FACTS
    run = checked_run_path(run_dir)
    if replay and client_factory is not None:
        raise ValueError("Offline replay cannot accept a live client")
    with exclusive_run(run):
        config = _verify(run)
        from skillflow.pipeline.reuse import load_accepted_upstream
        inherited_values = load_accepted_upstream(run)
        manifest = read(run / "manifest.json")
        checkpoint = manifest.get("stop_after") == "processing"
        gated = manifest.get("processing_gate", False)
        fixed_upstream = "revalidated_upstream" in manifest
        if "task_flow_origin" in manifest:
            task_file = run / "inherited/task/task.json"
            flow_file = run / "inherited/steps/flow/document.md"
            inherited_values = {"task": dict(value=read(task_file), path=task_file, origin="inherited"),
                                "flow": dict(value=flow_file.read_bytes().decode("utf-8"), path=flow_file, origin="inherited")}
        if fixed_upstream and not all(inherited_values.get(key, {}).get("value") is not None for key in FIXED_UPSTREAM):
            raise ValueError("A downstream-only run requires the verified inherited Task, flow and CFG")
        saved = read(run / "result.json")
        if saved["status"] not in {"prepared", "running", "interrupted"} and not replay:
            replay, client_factory = True, None
        if "graph" in inherited_values:
            graph = inherited_values["graph"]
            _certificate(run, "initial", graph["value"], replay, renderer, graph["certificate_origin"])
        if replay and saved["status"] == "interrupted":
            return _replay_interrupted(run, saved, config)
        if replay and saved.get("fatal_frontier_error"):
            raise ValueError("The terminal failure lacks a complete fatal frontier: " + saved["fatal_frontier_error"])
        if replay and saved.get("status") == "failed":
            from skillflow.pipeline.failures import replay_fatal_frontier, requires_fatal_frontier
            if (saved.get("fatal_frontier") is not None or (run / "audit/fatal-semantic-frontier.json").exists()
                    or requires_fatal_frontier(run, saved)):
                return replay_fatal_frontier(run, saved, config, renderer=renderer)
        result, stopping, events = _initial(), Event(), Queue()
        if checkpoint:
            result["stop_after"] = "processing"
        result["status"] = "running"
        source = read_snapshot(run / "source")[1]
        files = {"skill/" + row["path"]: row["content"] for row in source["files"]}
        rules = GLOBAL_REQUIREMENTS

        def mark(name, status="running", **extra):
            result["stage"], result["stages"][name] = name, {"status": status, **extra}
            if replay and saved["status"] == "interrupted" and saved["stage"] == name and status != "running":
                if saved["stages"].get(name, {}).get("status") == status:
                    raise KeyboardInterrupt(saved.get("reason", "Recorded user interruption"))
            if not replay:
                _save(run, result)
            if progress is not None:
                try:
                    progress(deepcopy(result))
                except KeyboardInterrupt:
                    raise
                except Exception:
                    pass

        def finish_running(status, reason, *, current_status=None):
            # Stage observers must not mistake a terminal run for an active call.
            # This does not claim that aborted independent branches were invalid.
            for name, row in result["stages"].items():
                if row["status"] == "running":
                    terminal = current_status if name == result["stage"] and current_status else status
                    result["stages"][name] = {"status": terminal, "reason": reason}

        def client(name, owner):
            if fixed_upstream and name not in DOWNSTREAM_REQUESTS:
                raise ValueError("Request outside the downstream-only run scope: " + name)
            if replay:
                return None
            if client_factory is None:
                raise ValueError("A live run requires an explicit isolated client factory")
            return client_factory(name, owner)

        def step(name, prompt, *, kind="document", context=None, dependencies=(), max_corrections=1, program=False,
                 execution=None):
            target = run / "steps" / name
            if not (target / "manifest.json").exists():
                if replay:
                    raise ValueError("Missing prepared stage: " + name)
                prepare_step(target, prompt, kind=kind,
                    context={"source_owner": run / "source", **(context or {})},
                    dependencies=[run / "source/manifest.json", *dependencies],
                    max_corrections=max_corrections, config=config, defer_calls=name == "graph")
            elif (target / "prompt.txt").read_bytes().decode("utf-8") != prompt:
                raise ValueError("Prepared stage differs from current upstream: " + name)
            value = run_step(target, client=None if program else client(name, target), replay=replay,
                             stop_event=stopping, config=config, execution=execution)
            return {"value": value, "path": target / "result.json", "step": target,
                    "partial": read(target / "result.json").get("status") == "partial"}

        def phase(base=None, prior_errors=None, *, retain_prior_on_request_failure=False):
            revision = base is not None
            values = dict(base if revision else inherited_values)
            if not revision:
                for inherited_name, item in values.items():
                    mark(inherited_name, "complete", origin=item.get("origin", "accepted_upstream"))
            values.pop("annotation", None)
            invalid = {"processing", "assembly"} if revision else set(NAMES) - set(values)
            errors = {name: deepcopy(detail) for name, detail in (prior_errors or {}).items()
                      if name not in invalid}
            for key in invalid:
                values.pop(key, None)

            def stage_name(key):
                return "revision-" + key if revision else key

            def job(key):
                name = stage_name(key)
                events.put((name, "running", {}))
                if stopping.is_set():
                    raise KeyboardInterrupt("User interrupted before stage")
                if key == "task":
                    owner = run / "task"
                    if not (owner / "manifest.json").exists():
                        if replay:
                            raise ValueError("Missing Task preparation")
                        prepare_task_run(owner, source_owner=run / "source", config=config,
                            resume_preparation=True, max_corrections=1, require_observations=True,
                            allow_cannot_assess=False, self_check=POLICY["submission_self_check"])
                    outcome = run_task(owner, client=client(name, owner), config=config,
                        replay=replay, max_corrections=1, stop_event=stopping)
                    if outcome["status"] == "interrupted":
                        raise KeyboardInterrupt(outcome.get("reason", "Task interrupted"))
                    if outcome["status"] != "complete":
                        if outcome["status"] not in {"semantic_failure", "structural_failure"}:
                            raise RuntimeError(outcome.get("reason", "Task execution failed"))
                        raise _StageFailure(outcome["status"], outcome.get("reason", "Task failed"), outcome.get("failure"))
                    return {"value": load_task_run(owner)["task"], "path": owner / "task.json", "owner": owner}
                if key == "flow":
                    return step(name, build_flow_prompt(files=files, global_requirements=rules,
                        self_check=POLICY["submission_self_check"]), kind="flow_document")
                if key == "graph":
                    item = step(name, build_graph_facts_prompt(files=files,
                        documents={"flow": values["flow"]["value"]}, global_requirements=rules,
                        self_check=POLICY["submission_self_check"]), kind=FACTS, dependencies=[values["flow"]["path"]],
                        max_corrections=POLICY["graph_corrections"])
                    graph = item["value"]["cfg"]
                    if item["value"].get("assembly", {}).get("defer_calls"):
                        return {"value": graph, "path": item["step"] / "value.json", "definitions": True,
                                **({"local_gap": read(item["path"])["reason"]} if item["partial"] else {})}
                    _certificate(run, "initial", graph, replay, renderer)
                    path = _stable(run / "graph/initial.json", {"cfg": graph}, replay)
                    return {"value": graph, "path": path,
                            **({"local_gap": read(item["path"])["reason"]} if item["partial"] else {})}
                graph = values["graph"]
                if key in {"processing", "task-correspondence", "sensitivity"}:
                    docs = ({"flow": values["flow"]["value"]} if key == "processing"
                            else {"processing": values["processing"]["value"]})
                    dependencies = [graph["path"], values["flow" if key == "processing" else "processing"]["path"]]
                    extra, context = {}, {"cfg_path": graph["path"]}
                    if key == "processing":
                        extra["runtime_contract"] = runtime_contract()
                        if revision and "processing" in base and "graph" in base:
                            from skillflow.processing.assembly.revision import processing_scope
                            old = base["processing"]
                            from skillflow.pipeline.stages import processing_revision_evidence
                            previous_gaps, rejected = processing_revision_evidence(old["step"])
                            scope = processing_scope(base["graph"]["value"], graph["value"],
                                [], old["value"],
                                validation_gaps=previous_gaps, rejected_records=rejected)
                            if scope is not None and scope["slots"]:
                                path = _stable(run / "revision/processing-scope.json", scope, replay)
                                item = step(name, build_processing_revision_prompt(files=files,
                                    flow=values["flow"]["value"], runtime_contract=extra["runtime_contract"],
                                    scope=scope, global_requirements=rules), kind="processing_fragment",
                                    context={**context, "processing_scope_path": path},
                                    dependencies=[*dependencies, old["path"], base["graph"]["path"],
                                                  run / "audit/processing-targets.json", path], max_corrections=0)
                                if (not scope.get("unresolved_targets")
                                        and graph["value"] == base["graph"]["value"]
                                        and item["value"] == old["value"]
                                        and _validation_scope(read(item["path"]).get("validation_gaps", []))
                                        == _validation_scope(previous_gaps)):
                                    return old
                                if scope.get("unresolved_targets"):
                                    item["local_gap"] = "No finite processing scope for: " + ", ".join(
                                        scope["unresolved_targets"])
                                return item
                            return {"deferred": True, "prior": (old if graph["path"] == base["graph"]["path"] else None),
                                    "reason": "The challenged processing dependencies have no verified finite revision scope"}
                    if key == "task-correspondence":
                        extra["task"] = values["task"]["value"]
                        dependencies.append(values["task"]["path"])
                        context["task_run"] = values["task"]["owner"]
                    if key != "processing":
                        context["processing_step"] = values["processing"]["step"]
                    if key == "task-correspondence" and revision and {"task-correspondence", "processing", "task", "graph"} <= base.keys():
                        from skillflow.task.correspondence.revision import correspondence_scope
                        old, prior = base["task-correspondence"], base["processing"]
                        current = values["processing"]
                        scope = correspondence_scope(base["graph"]["value"], graph["value"], prior["value"],
                            current["value"], base["task"]["value"], values["task"]["value"],
                            [], old["value"],
                            old_validation_gaps=read(prior["path"]).get("validation_gaps", []),
                            new_validation_gaps=read(current["path"]).get("validation_gaps", []))
                        if scope is not None:
                            if (not scope["slots"] and not scope["removed_requirement_ids"] and
                                    all(values[dep]["path"] == base[dep]["path"] for dep in DEPS[key])):
                                return old
                            path = _stable(run / "revision/task-correspondence-scope.json", scope, replay)
                            prompt = (build_correspondence_revision_prompt(files=files, scope=scope, cfg=graph["value"],
                                processing=current["value"], global_requirements=rules) if scope["slots"]
                                else "Program-carried Task correspondence; no semantic request.")
                            item = step(name, prompt, kind="task-correspondence_fragment", program=not scope["slots"],
                                context={**context, "task-correspondence_scope_path": path},
                                dependencies=[*dependencies, old["path"], prior["path"], base["graph"]["path"],
                                              run / "audit/processing-targets.json", path], max_corrections=0)
                            if (item["value"] == old["value"] and
                                    all(values[dep]["path"] == base[dep]["path"] for dep in DEPS[key])):
                                return old
                            return item
                        if all(values[dep]["path"] == base[dep]["path"] for dep in DEPS[key]):
                            return {"deferred": True, "prior": old,
                                    "reason": "The Task correspondence finding has no exact requirement owner"}
                    if key == "sensitivity" and revision and {"sensitivity", "processing", "graph"} <= base.keys():
                        from skillflow.processing.sensitivity.revision import sensitivity_scope
                        old, prior = base["sensitivity"], base["processing"]
                        scope = sensitivity_scope(base["graph"]["value"], graph["value"], prior["value"],
                            values["processing"]["value"], [], old["value"])
                        if not scope["slots"] and not scope["removed_instruction_ids"] and graph["path"] == base["graph"]["path"] and prior["path"] == values["processing"]["path"]:
                            if scope["unresolved_targets"]:
                                return {"deferred": True, "prior": old,
                                        "reason": "The challenged sensitivity declarations have no exact retained owner"}
                            return old
                        path = _stable(run / "revision/sensitivity-scope.json", scope, replay)
                        prompt = (build_sensitivity_revision_prompt(files=files, scope=scope, global_requirements=rules)
                                  if scope["slots"] else "Program-carried sensitivity; no semantic request.")
                        item = step(name, prompt, kind="sensitivity_fragment", program=not scope["slots"],
                            context={**context, "sensitivity_scope_path": path},
                            dependencies=[*dependencies, old["path"], prior["path"], base["graph"]["path"],
                                          run / "audit/processing-targets.json", path], max_corrections=0)
                        if scope["unresolved_targets"]:
                            item["local_gap"] = "No finite sensitivity scope for: " + ", ".join(scope["unresolved_targets"])
                        return item
                    if revision:
                        extra["repair_context"] = {"previous_fragment": base.get(key, {}).get("value"),
                            "source_rechecks": []}
                    execution = {} if key == "processing" and graph.get("definitions") else None
                    item = step(name, build_fragment_prompt(key, files=files, documents=docs,
                        cfg=graph["value"], global_requirements=rules,
                        self_check=POLICY["submission_self_check"], **extra),
                        kind=key + "_fragment", context=context, dependencies=dependencies, execution=execution)
                    if execution is not None:
                        from time import monotonic
                        cfg = execution["cfg"]
                        path = _stable(run / "graph/initial.json", {"cfg": cfg}, replay)
                        before = monotonic()
                        _certificate(run, "initial", cfg, replay, renderer)
                        if not replay:
                            WRITER.json(run / "graph/timings.json", {**execution["timings"], "lean": monotonic() - before})
                        graph.update(value=cfg, path=path, definitions=False)
                    return item
                raise ValueError("Unknown semantic stage: " + key)

            futures, attempted = {}, set(values) | set(errors)
            pending_review = gated and not revision
            with ThreadPoolExecutor(max_workers=2) as pool:
                try:
                    while True:
                        for key in (UPSTREAM if checkpoint or pending_review else NAMES):
                            if key not in attempted and all(dep in values for dep in DEPS[key]):
                                attempted.add(key)
                                futures[pool.submit(job, key)] = key
                        while True:
                            try:
                                name, status, extra = events.get_nowait()
                                if result["stages"].get(name, {}).get("status") not in {
                                        "complete", "partial", "semantic_failure", "structural_failure", "request_failure", "deferred"}:
                                    mark(name, status, **extra)
                            except Empty:
                                break
                        if not futures:
                            if pending_review:
                                mark("processing-review")
                                decision = _accept_processing(run, values, errors, processing_review, replay)
                                result["processing_review"] = decision
                                if not decision["accepted"]:
                                    mark("processing-review", "partial")
                                    return values, errors
                                mark("processing-review", "complete")
                                pending_review = False
                                continue
                            break
                        done, _ = wait(futures, timeout=0.1, return_when=FIRST_COMPLETED)
                        for future in done:
                            key = futures.pop(future)
                            try:
                                value = future.result()
                                if value.get("deferred"):
                                    errors[key] = {"status": "deferred", "reason": value["reason"]}
                                    if value["prior"] is not None:
                                        values[key] = value["prior"]
                                    mark(stage_name(key), **errors[key])
                                    continue
                                if (key == "processing" and revision
                                        and value["path"] != base.get("processing", {}).get("path")):
                                    for child in ("task-correspondence", "sensitivity"):
                                        values.pop(child, None)
                                        errors.pop(child, None)
                                        attempted.discard(child)
                                values[key] = value
                                partial = values[key].get("partial", False) or bool(value.get("local_gap"))
                                if partial:
                                    errors[key] = {"status": "partial", "reason": value.get("local_gap") or
                                                   "Invalid records retained as explicit local validation gaps"}
                                mark(stage_name(key), "partial" if partial else "complete")
                            except (SemanticFailure, StructuralCorrectionLimitReached, _StageFailure) as error:
                                status = ("semantic_failure" if isinstance(error, SemanticFailure) else
                                          "structural_failure" if isinstance(error, StructuralCorrectionLimitReached) else error.status)
                                detail = {"status": status, "reason": str(error)}
                                if getattr(error, "failure", None) is not None:
                                    detail["failure"] = error.failure
                                if getattr(error, "diagnostics", None) is not None:
                                    detail["diagnostics"] = error.diagnostics
                                from skillflow.pipeline.rejections import capture_failed_stage
                                evidence = capture_failed_stage(run, stage=key, attempt=stage_name(key),
                                    files=files, failure=detail)
                                _stable(run / "audit/failed-stages" / (stage_name(key).replace("/", "-") + ".json"),
                                    evidence, replay)
                                detail["evidence"] = evidence
                                errors[key] = detail
                                mark(stage_name(key), status, reason=str(error))
                            except KeyboardInterrupt as error:
                                mark(stage_name(key), "interrupted", reason=str(error))
                                raise
                            except Exception as error:
                                if (revision and retain_prior_on_request_failure
                                        and _confirmed_request_failure(error)):
                                    # Retain the original assembly when a correction cannot be delivered.
                                    detail = {"status": "request_failure", "reason": _failure_reason(error)}
                                    errors[key] = detail
                                    mark(stage_name(key), **detail)
                                    continue
                                mark(stage_name(key), "failed", reason=_failure_reason(error))
                                raise
                except BaseException:
                    stopping.set()
                    for future in futures:
                        future.cancel()
                    raise
            if checkpoint:
                return values, errors
            for key in NAMES:
                if key not in attempted:
                    mark(stage_name(key), "skipped", reason="A required upstream object is unavailable")
            assembly_inputs = {"task", "graph", "processing", "task-correspondence", "sensitivity"}
            if (revision and "annotation" in base and assembly_inputs <= values.keys()
                    and all(values[key]["path"] == base[key]["path"] for key in assembly_inputs)):
                values["annotation"] = base["annotation"]
                mark("revision/assembly", "skipped", reason="The published assembly inputs are unchanged")
            elif assembly_inputs <= values.keys():
                name = "revision/assembly" if revision else "assembly"
                mark(name)
                owner = run / ("revision/annotation" if revision else "annotation")
                try:
                    accepted = save_assembled_annotation(owner, source_owner=run / "source",
                        cfg_path=values["graph"]["path"], task_run=values["task"]["owner"],
                        fragment_steps={key: values[key]["step"] for key in
                                        ("processing", "task-correspondence", "sensitivity")})
                    values["annotation"] = {"value": accepted, "path": owner / "manifest.json", "owner": owner}
                    mark(name, "partial" if accepted["raw_annotation"].get("processing_gaps") else "complete")
                except Exception as error:
                    errors["assembly"] = {"status": "structural_failure", "reason": type(error).__name__ + ": " + str(error)}
                    mark(name, "structural_failure", reason=str(error))
            return values, errors

        try:
            from skillflow.pipeline.analysis import finish
            values, errors = phase()
            if gated and not result["processing_review"]["accepted"]:
                result["status"] = "partial" if "processing" in values else next(iter(errors.values()))["status"]
                result["limitations"].extend(result["processing_review"]["blockers"])
                return _save(run, result, replay=replay)
            if checkpoint:
                result["status"] = ("complete" if not errors else "partial" if "processing" in values else
                                    next(e["status"] for e in errors.values() if e["status"] != "partial"))
                result["limitations"].extend(name + ": " + detail["reason"] for name, detail in sorted(errors.items()))
                return _save(run, result, replay=replay)
            # The only extra semantic work is localized to real compiler gaps.
            gaps = read(values["processing"]["path"]).get("validation_gaps", []) if "processing" in values else []
            targets = processing_targets(gaps)
            if targets and "task" in values:
                result["repair_used"] = True
                _stable(run / "audit/processing-targets.json", {"processing_validation_targets": targets}, replay)
                revised, revised_errors = phase(base=values, prior_errors=errors,
                    retain_prior_on_request_failure="annotation" in values)
                if "annotation" in revised:
                    values, errors = revised, revised_errors
                else:
                    result["limitations"].append("Local correction could not be assembled. Original fragments retained.")
            if "annotation" in values:
                selected = values["annotation"]["owner"]
                selection = {"task": file_reference(run, values["task"]["path"]),
                             "cfg": file_reference(run, values["graph"]["path"]),
                             "annotation": file_reference(run, selected / "manifest.json")}
                _stable(run / "selection.json", selection, replay)
                _stable(run / "graph/selected.json", {"cfg": values["graph"]["value"]}, replay)
                result["selected_annotation"] = selected.relative_to(run).as_posix()
            result["graph_review"] = result["annotation_review"] = "not_requested"
            result["limitations"].extend(name + ": " + detail["reason"] for name, detail in sorted(errors.items()))
            finish(run, values, files, result, client=client, mark=mark, stable=_stable, replay=replay,
                   edge_conflicts=edge_conflicts)
        except KeyboardInterrupt as error:
            stopping.set()
            finish_running("interrupted", str(error))
            result.update(status="interrupted", reason=str(error))
        except Exception as error:
            stopping.set()
            reason = _failure_reason(error)
            finish_running("aborted", reason, current_status="failed")
            result.update(status="failed", reason=reason)
            if not replay:
                from skillflow.pipeline.failures import capture_fatal_frontier
                try:
                    frontier = capture_fatal_frontier(run, result, writer=WRITER, error=error)
                except Exception as frontier_error:
                    # Preserve the actual primary failure even if its audit
                    # receipt cannot be completed. This boundary is explicitly
                    # non-replayable; it never authorizes backend continuation.
                    result["fatal_frontier_error"] = _failure_reason(frontier_error)
                else:
                    if frontier is not None:
                        result["fatal_frontier"] = frontier
        return _save(run, result, replay=replay)


def replay(run_dir, *, renderer=None):
    return run(run_dir, replay=True, renderer=renderer)

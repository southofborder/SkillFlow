"""Continue from the CFG published by whole-input DOE. Runs locally without an LLM."""
from copy import deepcopy
from collections import Counter
from hashlib import sha256
import json

from time import monotonic

from skillflow.common.io.atomic import atomic_write_text, atomic_write_chunks
from skillflow.common.llm.recording import canonical_sha256, implementation_provenance
from skillflow.processing.generation.response import compile_flat_response
from skillflow.processing.compiler.choices import compact_relation_inputs
from skillflow.processing.contracts.evidence import build_input_contract_review
from skillflow.doe.review import prepare_joint_sensitivity_review
from skillflow.propagation.facts.loading import compiled_payload
from skillflow.propagation.facts.loading import materials_from_result
from skillflow.processing.material import prepare_material
from skillflow.propagation.forward.solver import propagate


def compact_processing(semantics, *, inspect_only=False):
    """Execute only declared dependency slots of lowered, local field calculations."""
    stats = Counter()

    def visit(segments):
        for segment in segments:
            for case in segment.get("cases", []):
                visit(case.get("segments", []))
            visit(segment.get("body", []))
            if segment.get("mode") != "local":
                continue
            for i, op in enumerate(segment.get("ops", [])):
                if op["op"] == "relate":
                    projected = compact_relation_inputs(op)
                    stats["relations"] += 1
                    stats["changed"] += projected != op
                    stats["inputs_before"] += len(op["inputs"])
                    stats["inputs_after"] += len(projected["inputs"])
                    if not inspect_only:
                        segment["ops"][i] = projected

    for spec in semantics.values():
        visit(spec.get("segments", []))
    return dict(stats)


def effective_material(inputs, cfg):
    files = [{"path": name.removeprefix("skill/"), "content": text,
              "sha256": sha256(text.encode("utf-8")).hexdigest()}
             for name, text in inputs["files"].items() if name.startswith("skill/")]
    source = {"files": files, "source_sha256": inputs["task"]["source_sha256"]}
    return prepare_material(source, cfg, task_baseline=inputs["task"])


def compile_effective(inputs, cfg, wire):
    """Compact only local compute slots. Never modify the submitted annotation."""
    material = effective_material(inputs, cfg)
    wire = deepcopy(wire)
    ports = compact_processing(wire["ir_semantics"])
    return material, ports, compile_flat_response(wire, material)


def review_effective(inputs, owner, client=None, *, source_conflicts=None):
    """Review once and compile the accepted edits before publishing any removals."""
    from skillflow.common.llm.request_errors import ModelRequestFailure
    from skillflow.common.llm.recording import SavedCallFailure
    from skillflow.doe.edges.review import edge_result, request_edges

    failure = None
    try:
        answer = request_edges(inputs, owner, client)
    except (ModelRequestFailure, SavedCallFailure) as exc:
        kind = exc.error_type if isinstance(exc, SavedCallFailure) else type(exc).__name__
        if kind not in {"InputTooLarge", "ModelRequestFailure"} or getattr(exc, "recording_failed", False):
            raise
        failure = f"{kind}: {exc}"
        answer = None

    prepared = None

    def compile_edit(graph, wire):
        # Keep the last successfully compiled proposal. Rejected edits never
        # invalidate a sibling's graph and the accepted program is used once.
        nonlocal prepared
        prepared = compile_effective(inputs, graph, wire)

    if callable(source_conflicts):
        source_conflicts = source_conflicts(answer) if answer is not None else {}
    verdict, effective, wire = edge_result(inputs, answer, source_conflicts=source_conflicts, validate=compile_edit)
    return verdict, effective, wire, prepared, failure


def calculate(inputs, edges, output):
    """Load a standalone bundle without a guided-run owner and compute its field report."""
    result, cfg, wire = (json.loads((edges / file).read_bytes())
                         for file in ("edge-doe.json", "cfg.json", "wire.json"))
    for name, value in (("effective_cfg", cfg), ("source_cfg", inputs["cfg"]),
                        ("source_wire", inputs["annotation"]), ("effective_wire", wire),
                        ("source_task", inputs["task"]), ("files", inputs["files"])):
        if result.get(name + "_sha256") != canonical_sha256(value):
            raise ValueError("The reviewed input does not match the projected analysis: " + name)

    from skillflow.doe.reporting.exposure import report_chunks

    def save(folder, name, value):
        atomic_write_text(folder / name, json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")

    start = monotonic()
    propagation = output / "propagation"
    material, ports, (wire, raw, compiled, mapping) = compile_effective(inputs, cfg, wire)
    save(output, "compiled.json", compiled)
    save(output, "wire.json", wire)
    save(output, "mapping.json", mapping)
    info = dict(graph=result["effective_cfg_sha256"],
                implementation=implementation_provenance()["sha256"], ports=ports,
                modeled=len(compiled["ir_semantics"]), model_calls=0, compile_seconds=monotonic()-start)
    solved = propagate(cfg, compiled_payload(compiled))
    facts = materials_from_result(solved, material=material, raw_annotation=raw, _validated_annotation=True,
                                  compiled_annotation=compiled, mapping=mapping, wire_annotation=wire,
                                  provenance={"kind": "source_edge_projection"})
    info.update(propagation_status=facts.status, coverage=Counter(facts.coverage.values()),
                boundaries=len(facts.sinks), propagation_seconds=monotonic()-start-info["compile_seconds"])
    for name in ("records", "data", "coverage", "diagnostics", "sinks", "stats"):
        save(propagation, name + ".json", getattr(facts, name))
    save(propagation, "result.json", info)
    annotation = facts.annotation
    receipt = build_input_contract_review(files=inputs["files"], cfg=cfg, annotation=annotation,
                                          review={"status": "compiled_fields"})
    audit = output / "audit"
    save(audit, "input-contract-review.json", receipt)
    analysis = prepare_joint_sensitivity_review(facts, annotation, input_contract_review=receipt,
                                                 input_edges=result)
    save(audit, "fields.json", analysis.demand_dict())
    save(audit, "sensitivity-review.json", analysis.to_dict())
    summary = analysis.exposure
    save(output, "doe-result.json", summary)
    for suffix in ("md", "html"):
        atomic_write_chunks(output / ("report." + suffix), report_chunks(summary, markdown=suffix == "md"))
    info.update(status=summary["status"], counts=summary["counts"], seconds=monotonic()-start)
    save(output, "result.json", info)
    return info

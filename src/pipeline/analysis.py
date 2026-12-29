"""The final guided request owns whole-edge decisions. Fields run locally afterwards."""
from collections import Counter

from skillflow.doe.edges.analysis import compact_processing, compile_effective, review_effective
from skillflow.processing.ports import candidate_edges, input_edge_inventory


def finish(run, values, files, result, *, client, mark, stable, replay, edge_conflicts=None):
    from skillflow.common.io.manifests import read
    from skillflow.pipeline.assembly import save_projected_annotation

    selected = values.get("annotation", {}).get("value")
    cfg = values.get("graph", {}).get("value")
    if cfg is None or "task" not in values:
        result.update(status="failed", reason="No selected CFG and Task for input analysis")
        return
    owner = run / "edges"
    mark("edges")
    annotation = selected or {}
    inventory = input_edge_inventory(cfg, annotation.get("raw_annotation"), annotation.get("mapping"), independent=True)
    inputs = {"files": files, "task": values["task"]["value"], "cfg": cfg,
              "annotation": annotation.get("wire_annotation"), "input_edge_inventory": inventory}
    stable(owner / "inputs.json", inputs, replay)
    request = None
    if candidate_edges(inventory) and not replay and not (owner / "calls/edges/a001/call.json").exists():
        request = client("edges", owner)
    def counterexamples(answer):
        path = owner / "source-conflicts.json"
        if path.exists():
            rows = read(path)
        elif edge_conflicts is not None and not replay:
            rows = edge_conflicts(inputs, answer)
            stable(path, rows, replay)
        else:
            return {}
        return {(ir, i): reason for ir, i, reason in rows}

    verdict, effective, wire, prepared, failure = review_effective(
        inputs, owner, request, source_conflicts=counterexamples)
    if failure:
        result["limitations"].append(failure)
    stable(owner / "cfg.json", effective, replay)
    if wire is not None:
        stable(owner / "wire.json", wire, replay)
    stable(owner / "edge-doe.json", verdict, replay)
    rows = verdict["decisions"]
    counts = Counter(row["review_status"] for row in rows)
    unresolved = sum(bool(row["signals"]) and row["decision"] == "unresolved" for row in rows)
    result["input_edges"] = {"review": dict(counts), "unresolved_candidates": unresolved,
                             "effective_cfg": "edges/cfg.json"}
    if unresolved:
        result["limitations"].append(f"{unresolved} candidate input edges remain unresolved.")
    mark("edges", "unavailable" if counts["unavailable"] else "partial" if unresolved else "complete")
    if selected is None:
        result.update(status="failed", reason="No executable annotation.")
        return

    from skillflow.common.io.upstream import make_run_reference
    from skillflow.pipeline.doe import run_doe, replay_doe, verify_uncommitted_doe
    from skillflow.pipeline.propagation import (
        run_propagation, replay_propagation, load_propagation_materials,
    )

    original = values["annotation"]["owner"]
    active = original
    if prepared is None and compact_processing(wire["ir_semantics"], inspect_only=True).get("changed"):
        prepared = compile_effective(inputs, effective, wire)
    if prepared is not None:
        active = owner / "annotation"
        if replay and not (active / "manifest.json").exists():
            raise ValueError("Missing effective annotation for edge projection")
        save_projected_annotation(active, selected=original, cfg_path=owner / "cfg.json",
                                  decisions_path=owner / "edge-doe.json", prepared=prepared)
    result["effective_annotation"] = active.relative_to(run).as_posix()
    mark("propagation")
    propagation, output = run / "propagation", run / "doe"
    if replay:
        facts = replay_propagation(propagation)
    elif (propagation / "manifest.json").exists():
        facts = load_propagation_materials(propagation)
    else:
        facts = run_propagation(active, run_dir=propagation)
    if facts.manifest["upstream"] != make_run_reference(propagation, active):
        raise ValueError("Propagation belongs to a different effective annotation")
    mark("propagation", facts.status)
    if facts.status != "complete":
        result["limitations"].append("Propagation is incomplete: " + facts.status)
    mark("doe")
    if replay:
        if not (output / "manifest.json").exists():
            verify_uncommitted_doe(propagation, run_dir=output, input_edges=verdict)
            raise ValueError("Previously failed DOE computation now succeeds")
        computed = replay_doe(output, input_edges=verdict)
        status = read(output / "manifest.json")["status"]
    else:
        computed = run_doe(facts, run_dir=output, input_edges=verdict)
        status = computed["result"]["status"]
    result["doe"] = computed["counts"] if replay else computed["result"]["counts"]
    mark("doe", status)
    if status != "complete":
        result["limitations"].append("DOE retains analysis limitations.")
    result["diagnostic_only"] = bool(result["limitations"])
    result["status"] = "partial" if result["diagnostic_only"] else "complete"

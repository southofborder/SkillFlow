"""Evaluate a new Task and correspondence on a fixed processing step."""
from pathlib import Path

from skillflow.common.source.snapshot import read_snapshot
from skillflow.common.io.upstream import resolve_run_reference
from skillflow.task.extraction.runner import load_task_run, prepare_task_run, run_task
from skillflow.common.llm.settings import analysis_config
from skillflow.pipeline.stages import load_step, prepare_step, run_step
from skillflow.common.io.manifests import read, resolve_file
from skillflow.processing.assembly.prompts import build_fragment_prompt
from skillflow.pipeline.runner import GLOBAL_REQUIREMENTS, POLICY


def run_task_pair(directory, processing_step, *, client_factory, config=None, progress=None):
    """Use the actual source and execution graph bound to an accepted step.

    Each stage has its own saved manifest, lineage and correction chain. No old
    Task or edge opinion is an input. The caller owns the subsequent local solve.
    """
    directory, step = Path(directory), Path(processing_step)
    manifest = read(step / "manifest.json")
    if manifest["kind"] != "processing_fragment":
        raise ValueError("Expected a processing step")
    processing = load_step(step)
    source = resolve_run_reference(step, manifest["context"]["source_owner"])
    graph = resolve_file(step, manifest["context"]["cfg_path"])
    graph_record = read(graph)
    # A definition-level prompt may have produced a separate execution graph.
    # Never silently use its definition coordinates for an instance experiment.
    cfg = graph_record.get("cfg", graph_record)
    if graph_record.get("assembly", {}).get("defer_calls"):
        raise ValueError("Supply the revalidated processing step on the execution CFG")
    config = analysis_config(config or manifest["config"])
    task_run = directory / "task"
    target = directory / "steps/task-correspondence"
    if task_run.exists() or target.exists():
        raise FileExistsError("The comparison requires a fresh Task and correspondence")
    budget = POLICY["structural_corrections"]
    prepare_task_run(task_run, source_owner=source, config=config, self_check=True,
                     allow_cannot_assess=False, require_observations=True, max_corrections=budget)
    if progress:
        progress("task", task_run)
    result = run_task(task_run, client=client_factory("task", task_run),
                      config=config, max_corrections=budget)
    if result["status"] != "complete":
        raise ValueError(result.get("reason") or "Task did not complete")
    task = load_task_run(task_run)["task"]
    files = {"skill/" + row["path"]: row["content"] for row in read_snapshot(source)[1]["files"]}
    prompt = build_fragment_prompt("task-correspondence", files=files, cfg=cfg, task=task,
        documents={"processing": processing}, global_requirements=GLOBAL_REQUIREMENTS, self_check=True)
    prepare_step(target, prompt, kind="task-correspondence_fragment", config=config,
        context=dict(source_owner=source, cfg_path=graph, task_run=task_run, processing_step=step),
        dependencies=[source / "manifest.json", graph, step / "result.json", task_run / "task.json"],
        max_corrections=budget)
    if progress:
        progress("task-correspondence", target)
    return run_step(target, client=client_factory("task-correspondence", target), config=config)

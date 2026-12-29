"""Join, persist, and reload the accepted stage outputs."""
from skillflow.common.io.artifacts import ArtifactWriter
from skillflow.common.io.manifests import (
    checked_manifest, file_reference, inventory, read, resolve_file, seal,
)
from skillflow.common.io.upstream import checked_run_path, make_run_reference, resolve_run_reference
from skillflow.common.llm.recording import canonical_sha256, implementation_provenance, now
from skillflow.common.llm.settings import analysis_config
from skillflow.common.source.snapshot import read_snapshot
from skillflow.pipeline.stages import (
    ANNOTATION_IDENTITY, READABLE_ANNOTATION_IDENTITIES, STEP_IDENTITY, _step_context,
    load_step,
)


def source_parts(directory):
    """Resolve separately owned source and CFG without duplicating their contents."""
    directory = checked_run_path(directory)
    refs = read(directory / "inputs/references.json")
    source_owner = resolve_run_reference(directory, refs["source_owner"])
    _, source, _ = read_snapshot(source_owner)
    cfg = read(resolve_file(directory, refs["cfg"]))
    return {"source": source, "cfg": cfg.get("cfg", cfg),
        "runtime_contract": read(directory / "inputs/runtime-contract.json")}


def save_whole_annotation(directory, *, step, source_owner, cfg_path, task_run):
    """Publish the actual single accepted response for existing downstream stages."""
    from skillflow.task.extraction.runner import load_task_run
    from skillflow.processing.material import prepare_material
    from skillflow.processing.contracts.runtime import runtime_contract
    from skillflow.processing.assembly.services import compile_response
    directory, step = checked_run_path(directory), checked_run_path(step)
    writer = ArtifactWriter(())
    stage = checked_manifest(step, STEP_IDENTITY)
    config = analysis_config(stage["config"])
    if stage["kind"] not in {"full_annotation", "flat_annotation"}:
        raise ValueError("A complete annotation step is required")
    context = _step_context(step, stage)
    _, source, _ = read_snapshot(source_owner)
    cfg = read(cfg_path)
    task = load_task_run(task_run)["task"]
    material = prepare_material(source, cfg.get("cfg", cfg), task_baseline=task)
    if canonical_sha256(context["material"]) != canonical_sha256(material):
        raise ValueError("Accepted annotation belongs to different frozen material")
    wire = None
    if stage["kind"] == "flat_annotation":
        from skillflow.processing.generation.response import compile_flat_response
        wire, raw, compiled, mapping = compile_flat_response(load_step(step), material)
    else:
        raw, compiled, mapping = compile_response(load_step(step), material)
    if (directory / "manifest.json").exists():
        saved = load_annotation(directory)
        refs = read(directory / "inputs/references.json")
        if (saved["raw_annotation"] != raw or
                resolve_run_reference(directory, refs.get("annotation_step", {})) != step):
            raise ValueError("Existing annotation publication differs")
        return saved
    directory.mkdir(parents=True, exist_ok=True)
    # An interrupted publication is recoverable only if each existing output
    # matches the same accepted response; never overwrite unrelated material.
    outputs = {
        "inputs/references.json": {"source_owner": make_run_reference(directory, source_owner),
            "cfg": file_reference(directory, cfg_path),
            "annotation_step": make_run_reference(directory, step)},
        "inputs/runtime-contract.json": runtime_contract(),
        "audit/raw-annotation.json": raw, "audit/compiled-response.json": compiled,
        "audit/compilation-map.json": mapping,
    }
    if wire is not None:
        outputs["audit/wire-annotation.json"] = wire
    existing = {p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file()}
    if existing - set(outputs):
        raise ValueError("Unknown files in annotation publication")
    for name, value in outputs.items():
        path = directory / name
        if path.exists() and canonical_sha256(read(path)) != canonical_sha256(value):
            raise ValueError("Interrupted annotation publication differs: " + name)
        writer.json(path, value)
    manifest = seal({"identity": ANNOTATION_IDENTITY, "schema_version": 3 if wire is not None else 2,
        "created_at": now(), "preparation_status": "ready", "config": config,
        "upstream": None, "task_run_ref": make_run_reference(directory, task_run),
        "task_origin": "independent_extraction", "candidate_origin": (
            "single_complete_flat_response" if wire is not None else "single_complete_model_response"),
        "implementation": implementation_provenance(), "material_sha256": canonical_sha256(material),
        "files": {"inputs/" + name: digest for name, digest in inventory(directory / "inputs").items()},
        "artifacts": {"audit/" + name: digest for name, digest in inventory(directory / "audit").items()}})
    writer.json(directory / "manifest.json", manifest)
    return load_annotation(directory)


def _assembled_values(steps, material, *, recompute=False):
    from skillflow.processing.assembly.fragments import assemble_fragments
    values = {name: load_step(owner, recompute=recompute) for name, owner in steps.items()}
    if read(steps["processing"] / "manifest.json").get("scoped_precision"):
        from skillflow.processing.assembly.fragments import split_processing_notes
        values["processing"], _ = split_processing_notes(values["processing"])
    gaps = [gap for owner in steps.values()
            for gap in read(owner / "result.json").get("validation_gaps", [])]
    return assemble_fragments(values["processing"], values["task-correspondence"],
                              values["sensitivity"], material, validation_gaps=gaps)


def save_assembled_annotation(directory, *, source_owner, cfg_path, task_run, fragment_steps):
    """Publish a deterministic composition of three independently saved fragments."""
    from skillflow.task.extraction.runner import load_task_run
    from skillflow.processing.material import prepare_material
    directory = checked_run_path(directory)
    expected = {"processing", "task-correspondence", "sensitivity"}
    if set(fragment_steps) != expected:
        raise ValueError("Assembly requires exactly the three semantic owners")
    steps = {key: checked_run_path(owner) for key, owner in fragment_steps.items()}
    configs = [checked_manifest(owner, STEP_IDENTITY)["config"] for owner in steps.values()]
    if any(config != configs[0] for config in configs):
        raise ValueError("Fragment configurations differ")
    _, source, _ = read_snapshot(source_owner)
    graph = read(cfg_path)
    task = load_task_run(task_run)["task"]
    material = prepare_material(source, graph.get("cfg", graph), task_baseline=task)
    # Validate each recorded context against the same CFG/source/processing epoch.
    for name, owner in steps.items():
        manifest = checked_manifest(owner, STEP_IDENTITY)
        context = _step_context(owner, manifest)
        cfg_digest = (read(owner / "result.json")["execution_sha256"] if "definitions" in context
                      else canonical_sha256(context["cfg"]))
        if (manifest["kind"] != name + "_fragment"
                or cfg_digest != canonical_sha256(material["cfg"])
                or canonical_sha256(context["source"]) != canonical_sha256(source)):
            raise ValueError("A fragment belongs to different source or CFG")
        if name != "processing" and context["processing_step"] != steps["processing"]:
            raise ValueError("A fragment consumes another processing version")
        if name == "task-correspondence" and context["task_run"] != checked_run_path(task_run):
            raise ValueError("Task correspondence belongs to another sealed Task")
    wire, raw, compiled, mapping = _assembled_values(steps, material)
    refs = {"source_owner": make_run_reference(directory, source_owner), "cfg": file_reference(directory, cfg_path),
            "fragment_steps": {key: make_run_reference(directory, owner) for key, owner in steps.items()}}
    return _save_composition(directory, refs, task_run, configs[0], "program_assembled_fragments",
                             material, (wire, raw, compiled, mapping))


def save_projected_annotation(directory, *, selected, cfg_path, decisions_path, prepared):
    """Publish the effective program while the selected assembly retains its original owners."""
    from skillflow.pipeline.inputs import resolve_material_owner, resolve_task_owner

    # The caller just compiled this proposal and wrote the original and effective
    # records. Bind their files here. Only the external reader needs to reopen them.
    directory, selected, decisions_path = map(checked_run_path, (directory, selected, decisions_path))
    original = read(selected / "manifest.json")
    material, _, values = prepared
    inputs_path, wire_path = decisions_path.with_name("inputs.json"), decisions_path.with_name("wire.json")
    refs = {"source_owner": make_run_reference(directory, resolve_material_owner(selected)),
            "selected_annotation": make_run_reference(directory, selected), "cfg": file_reference(directory, cfg_path),
            "edge_inputs": file_reference(directory, inputs_path), "edge_decisions": file_reference(directory, decisions_path),
            "edge_wire": file_reference(directory, wire_path)}
    return _save_composition(directory, refs, resolve_task_owner(selected), original["config"],
                             "source_edge_projection", material, values)


def _save_composition(directory, refs, task_run, config, origin, material, values):
    wire, raw, compiled, mapping = values
    writer = ArtifactWriter(())
    outputs = {
        "inputs/references.json": refs,
        "inputs/runtime-contract.json": material["runtime_contract"],
        "audit/wire-annotation.json": wire, "audit/raw-annotation.json": raw,
        "audit/compiled-response.json": compiled, "audit/compilation-map.json": mapping,
    }
    if (directory / "manifest.json").exists():
        saved = load_annotation(directory)
        if saved["wire_annotation"] != wire or read(directory / "inputs/references.json") != outputs["inputs/references.json"]:
            raise ValueError("Existing program assembly differs")
        return saved
    directory.mkdir(parents=True, exist_ok=True)
    existing = {p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file()}
    if existing - set(outputs):
        raise ValueError("Unknown files in program assembly")
    for name, value in outputs.items():
        path = directory / name
        if path.exists() and canonical_sha256(read(path)) != canonical_sha256(value):
            raise ValueError("Interrupted program assembly differs: " + name)
        writer.json(path, value)
    manifest = seal({"identity": ANNOTATION_IDENTITY, "schema_version": 4,
        "created_at": now(), "preparation_status": "ready", "config": config,
        "upstream": None, "task_run_ref": make_run_reference(directory, task_run),
        "task_origin": "independent_extraction", "candidate_origin": origin,
        "implementation": implementation_provenance(), "material_sha256": canonical_sha256(material),
        "files": {"inputs/" + name: digest for name, digest in inventory(directory / "inputs").items()},
        "artifacts": {"audit/" + name: digest for name, digest in inventory(directory / "audit").items()}})
    writer.json(directory / "manifest.json", manifest)
    return load_annotation(directory)


def _check_annotation_steps(directory, manifest, refs):
    """Check bound step bytes/dependencies; do not reconstruct their semantics."""
    origin = manifest["candidate_origin"]
    if origin == "source_edge_projection":
        selected = resolve_run_reference(directory, refs["selected_annotation"])
        original = read(selected / "manifest.json")
        if original.get("candidate_origin") != "program_assembled_fragments":
            raise ValueError("Projection must reference the original fragment assembly")
        check_annotation_unchanged(selected, original)
        for key in ("edge_inputs", "edge_decisions", "edge_wire"):
            resolve_file(directory, refs[key])
        return {key: refs[key] for key in ("selected_annotation", "edge_inputs", "edge_decisions", "edge_wire")}
    if origin in {"single_complete_model_response", "single_complete_flat_response"}:
        key, references = "annotation_step", [refs["annotation_step"]]
    elif origin == "program_assembled_fragments":
        if set(refs["fragment_steps"]) != {"processing", "task-correspondence", "sensitivity"}:
            raise ValueError("Assembly requires exactly the three semantic owners")
        key, references = "fragment_steps", refs["fragment_steps"].values()
    else:
        raise ValueError("Unknown annotation candidate origin")
    for ref in references:
        load_step(resolve_run_reference(directory, ref))
    return {key: refs[key]}


def check_annotation_unchanged(directory, manifest):
    """Check persisted bindings before commit without loading compiled payloads."""
    from skillflow.pipeline.inputs import load_prepared_material
    directory = checked_run_path(directory)
    identity = manifest.get("identity")
    if identity not in READABLE_ANNOTATION_IDENTITIES or checked_manifest(directory, identity) != manifest:
        raise ValueError("Annotation input changed during calculation")
    if {"inputs/" + k: v for k, v in inventory(directory / "inputs").items()} != manifest["files"]:
        raise ValueError("Unexpected composition input")
    if {"audit/" + k: v for k, v in inventory(directory / "audit").items()} != manifest["artifacts"]:
        raise ValueError("Composition output changed")
    load_prepared_material(directory, manifest)
    _check_annotation_steps(directory, manifest, read(directory / "inputs/references.json"))


def load_annotation(directory, *, recompute=False):
    from skillflow.pipeline.inputs import load_prepared_material
    directory = checked_run_path(directory)
    identity = read(directory / "manifest.json").get("identity")
    if identity not in READABLE_ANNOTATION_IDENTITIES or recompute and identity != ANNOTATION_IDENTITY:
        raise ValueError("Unsupported annotation protocol for this operation")
    manifest = checked_manifest(directory, identity, recompute=recompute)
    if {"inputs/" + k: v for k, v in inventory(directory / "inputs").items()} != manifest["files"]:
        raise ValueError("Unexpected composition input")
    if {"audit/" + k: v for k, v in inventory(directory / "audit").items()} != manifest["artifacts"]:
        raise ValueError("Composition output changed")
    material = load_prepared_material(directory, manifest)
    refs = read(directory / "inputs/references.json")
    wire = None
    if not recompute:
        provenance = _check_annotation_steps(directory, manifest, refs)
        raw = read(directory / "audit/raw-annotation.json")
        compiled = read(directory / "audit/compiled-response.json")
        mapping = read(directory / "audit/compilation-map.json")
        if (directory / "audit/wire-annotation.json").is_file():
            wire = read(directory / "audit/wire-annotation.json")
    elif manifest["candidate_origin"] in {"single_complete_model_response", "single_complete_flat_response"}:
        from skillflow.processing.assembly.services import compile_response
        step = resolve_run_reference(directory, refs["annotation_step"])
        step_manifest = checked_manifest(step, STEP_IDENTITY)
        context = _step_context(step, step_manifest)
        if (step_manifest["kind"] not in {"full_annotation", "flat_annotation"} or
                canonical_sha256(context["material"]) != canonical_sha256(material)):
            raise ValueError("Annotation step no longer matches the published material")
        if manifest["candidate_origin"] == "single_complete_flat_response":
            from skillflow.processing.generation.response import compile_flat_response
            wire, raw, compiled, mapping = compile_flat_response(load_step(step, recompute=True), material)
            if canonical_sha256(read(directory / "audit/wire-annotation.json")) != canonical_sha256(wire):
                raise ValueError("Saved flat response differs from its genuine response chain")
        else:
            raw, compiled, mapping = compile_response(load_step(step, recompute=True), material)
        provenance = {"annotation_step": refs["annotation_step"]}
    elif manifest["candidate_origin"] == "program_assembled_fragments":
        steps = {name: resolve_run_reference(directory, ref) for name, ref in refs["fragment_steps"].items()}
        wire, raw, compiled, mapping = _assembled_values(steps, material, recompute=True)
        if canonical_sha256(read(directory / "audit/wire-annotation.json")) != canonical_sha256(wire):
            raise ValueError("Program assembly differs from its genuine fragment responses")
        provenance = {"fragment_steps": refs["fragment_steps"]}
    elif manifest["candidate_origin"] == "source_edge_projection":
        from skillflow.doe.edges.analysis import compile_effective
        provenance = _check_annotation_steps(directory, manifest, refs)
        projected, _, values = compile_effective(read(resolve_file(directory, refs["edge_inputs"])),
            material["cfg"], read(resolve_file(directory, refs["edge_wire"])))
        wire, raw, compiled, mapping = values
        if projected != material or wire != read(directory / "audit/wire-annotation.json"):
            raise ValueError("Saved annotation differs from the input edge projection")
    else:
        raise ValueError("Unknown annotation candidate origin")
    if recompute:
        for name, value in (("raw-annotation.json", raw), ("compiled-response.json", compiled), ("compilation-map.json", mapping)):
            if canonical_sha256(read(directory / "audit" / name)) != canonical_sha256(value):
                raise ValueError("Saved annotation differs from its accepted model response")
    from skillflow.processing.assembly.compiler import validate_boundary_format
    validate_boundary_format(compiled, mapping, material)
    _, _, metadata = read_snapshot(resolve_run_reference(directory, refs["source_owner"]))
    identity = {"identity": manifest["identity"], "manifest_sha256": manifest["manifest_sha256"],
        "accepted_response_sha256": canonical_sha256(wire if wire is not None else raw), "candidate_origin": manifest["candidate_origin"],
        "implementation": manifest["implementation"], **provenance}
    return {"manifest": manifest, "material": material, "raw_annotation": raw,
        "wire_annotation": wire,
        "compiled_annotation": compiled, "mapping": mapping, "task": material["task"],
        "source_metadata": metadata, "upstream_identity": identity,
        "result": {"status": "complete", "candidate_origin": manifest["candidate_origin"]}}

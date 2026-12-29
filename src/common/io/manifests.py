"""Read and seal a recorded stage and its relative inputs."""
import os
from copy import deepcopy
from pathlib import Path

from skillflow.common.io.upstream import checked_run_path
from skillflow.common.llm.recording import canonical_sha256, implementation_provenance, sha_file
from skillflow.common.source.evidence import _json_object


def read(path):
    return _json_object(checked_run_path(path).read_bytes().decode("utf-8"))


def inventory(directory):
    return {p.relative_to(directory).as_posix(): sha_file(checked_run_path(p))
            for p in sorted(Path(directory).rglob("*")) if p.is_file() and p.name != ".runner.lock"}


def seal(value):
    return {**deepcopy(value), "manifest_sha256": canonical_sha256(value)}


def checked_manifest(directory, identity, *, recompute=False):
    directory = checked_run_path(directory)
    value = read(directory / "manifest.json")
    if value.get("identity") != identity or seal({k: v for k, v in value.items() if k != "manifest_sha256"}) != value:
        raise ValueError("Document-guided run identity mismatch")
    producer = value.get("implementation", {})
    if not producer.get("files") or canonical_sha256(producer["files"]) != producer.get("sha256"):
        raise ValueError("Invalid producer identity")
    if recompute and producer != implementation_provenance():
        raise ValueError("Document-guided recomputation requires its original implementation")
    for relative, digest in value.get("files", {}).items():
        path = checked_run_path(directory / relative)
        if not path.is_relative_to(directory) or sha_file(path) != digest:
            raise ValueError("Frozen document-guided input changed: " + relative)
    return value


def file_reference(owner, path):
    path = checked_run_path(path)
    return {"path": Path(os.path.relpath(path, owner)).as_posix(), "sha256": sha_file(path)}


def resolve_file(owner, ref):
    if set(ref) != {"path", "sha256"}:
        raise ValueError("Invalid explicit artifact reference")
    path = checked_run_path(Path(owner) / ref["path"])
    if sha_file(path) != ref["sha256"]:
        raise ValueError("Referenced artifact changed: " + ref["path"])
    return path

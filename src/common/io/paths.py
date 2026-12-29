"""Locate the installed Lean sources, a project checkout and explicit inputs."""
from __future__ import annotations

import hashlib
from pathlib import Path
import skillflow
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 remains supported by the package.
    import tomli as tomllib


def project_root(start: str | Path | None = None) -> Path:
    """Find the nearest root pyproject identifying this project as skillflow.

    No import-time traversal or fixed parent depth is used. Installed clients can
    identify a checked-out project from the working directory.
    """
    starts = [Path(start)] if start is not None else [Path(__file__), Path.cwd()]
    visited: set[Path] = set()
    for beginning in starts:
        beginning = beginning.expanduser().resolve()
        beginning = beginning.parent if beginning.is_file() else beginning
        for candidate in (beginning, *beginning.parents):
            if candidate in visited:
                continue
            visited.add(candidate)
            marker = candidate / "pyproject.toml"
            if not marker.is_file():
                continue
            try:
                with marker.open("rb") as handle:
                    definition = tomllib.load(handle)
            except (OSError, tomllib.TOMLDecodeError) as error:
                raise ValueError(f"Cannot read project marker: {marker}") from error
            if definition.get("project", {}).get("name") == "skillflow":
                return candidate
    raise FileNotFoundError("No pyproject.toml with project.name='skillflow' identifies the project root")


def formal_root() -> Path:
    """Use the Lean sources installed with this Python package."""
    return Path(skillflow.__file__).resolve().parent / "cfg" / "lean"


def is_protected_output(directory: Path) -> bool:
    """Never write an analysis into a dataset or the source material of a study."""
    for folder in (directory, *directory.parents):
        if folder.match("experiments/datasets"):
            parent = folder.parent.parent
        elif folder.match("experiments/results/archive") or folder.match("experiments/results/comparison"):
            parent = folder.parent.parent.parent
        elif folder.name.lower() in {"data", "dataset", "result"}:
            parent = folder.parent
        else:
            continue
        if (parent / "pyproject.toml").is_file() and project_root(start=parent) == parent:
            return True
    return False


def resolve_material_path(
    address: str | Path, *, base: str | Path | None = None, expected_sha256: str | None = None,
) -> Path:
    """Resolve supplied paths only. Check file bytes when a source digest was supplied."""
    path = Path(address).expanduser()
    if not path.is_absolute():
        path = (Path(base).expanduser() if base is not None else project_root()) / path
    resolved = path.resolve(strict=True)
    if expected_sha256 is not None and (
        not resolved.is_file() or hashlib.sha256(resolved.read_bytes()).hexdigest() != expected_sha256
    ):
        raise ValueError(f"Material digest mismatch: {resolved}")
    return resolved

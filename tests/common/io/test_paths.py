import hashlib
from pathlib import Path

import pytest

from skillflow.common.io import paths


def test_root_is_lazy_and_independent_of_nesting(tmp_path):
    root = tmp_path / "arbitrary"
    nested = root / "one/two/three"
    nested.mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "skillflow"\n', encoding="utf-8")
    (root / "one/pyproject.toml").write_text('[project]\nname = "unrelated"\n', encoding="utf-8")
    assert paths.project_root(nested) == root


def test_wheel_output_checks_the_destination_checkout_even_under_a_nested_project(tmp_path):
    marker = '[project]\nname = "skillflow"\n'
    checkout = tmp_path / "clone"
    nested = checkout / "dataset/skill"
    nested.mkdir(parents=True)
    (checkout / "pyproject.toml").write_text(marker, encoding="utf-8")
    (nested / "pyproject.toml").write_text(marker, encoding="utf-8")
    assert paths.is_protected_output(nested / "analysis")
    assert paths.is_protected_output(checkout / "result")
    assert paths.is_protected_output(checkout / "data/corpus")
    assert paths.is_protected_output(checkout / "experiments/datasets/controls")
    assert paths.is_protected_output(checkout / "experiments/results/archive/reference")
    assert paths.is_protected_output(checkout / "experiments/results/comparison/paired100")
    assert not paths.is_protected_output(checkout / "experiments/results/verification")
    assert not paths.is_protected_output(checkout / "work/result")
    assert not paths.is_protected_output(tmp_path / "dataset/user-output")


def test_explicit_external_input_does_not_require_checkout(tmp_path, monkeypatch):
    external = tmp_path / "external.json"
    external.write_bytes(b"explicit")
    def missing():
        raise FileNotFoundError("no checkout")
    monkeypatch.setattr(paths, "project_root", missing)
    assert paths.resolve_material_path(external) == external
    assert paths.resolve_material_path(external.name, base=tmp_path) == external


def test_common_does_not_import_analysis_stages():
    import ast
    import skillflow.common.source.evidence as source
    for path in Path(source.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            modules = [node.module or ""] if isinstance(node, ast.ImportFrom) else [
                alias.name for alias in node.names
            ] if isinstance(node, ast.Import) else []
            assert not any(module.startswith(("skillflow.cfg", "skillflow.propagation")) for module in modules), path


def test_supplied_material_must_match_its_digest(tmp_path):
    f = tmp_path / "input"
    f.write_bytes(b"unchanged")
    expected = hashlib.sha256(f.read_bytes()).hexdigest()
    assert paths.resolve_material_path("input", base=tmp_path, expected_sha256=expected) == f
    f.write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        paths.resolve_material_path(f, expected_sha256=expected)

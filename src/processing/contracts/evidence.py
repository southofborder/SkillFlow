"""Bind a compiled input contract to its source, selected CFG and annotation."""

from skillflow.common.llm.recording import canonical_sha256

VERSION = "skillflow-input-contract-review-v7"


def build_input_contract_review(*, files, cfg, annotation, review=None):
    """Keep the recorded v7 envelope for independent edge and DOE readers."""
    if review is not None and review != {"status": "compiled_fields"}:
        raise ValueError("Expected the compiled field contract")
    compiled = annotation["compiled_annotation"]
    binding = {
        "source_sha256": canonical_sha256(files),
        "cfg_sha256": canonical_sha256(cfg),
        "annotation_sha256": canonical_sha256({
            "task": annotation["task"], "raw_annotation": annotation["raw_annotation"],
            "compiled_annotation": compiled, "mapping": annotation["mapping"],
        }),
        "contracts_sha256": canonical_sha256(compiled.get("input_contracts", [])),
        "obligations_sha256": canonical_sha256([]),
    }
    core = {"status": "compiled_fields", "binding": binding, "checks": []}
    value = {"schema_version": VERSION, **binding, "review_sha256": canonical_sha256(core),
             "review_core": core, "review_status": core["status"], "source_review_complete": False, "checks": []}
    return {**value, "receipt_sha256": canonical_sha256(value)}


def checked_input_contract_review(value, *, files, cfg, annotation):
    if value != build_input_contract_review(files=files, cfg=cfg, annotation=annotation):
        raise ValueError("Compiled field rules belong to another selected bundle or their receipt changed")
    return value

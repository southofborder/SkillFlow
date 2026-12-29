"""Compile source-backed parameter defaults for an invocation."""
from skillflow.cfg.construction.python_arguments import OMITTED, SUPPLIED


def argument_transfers(cfg):
    records = {}
    for key, block in cfg["blocks"].items():
        if not block["instructions"]:
            continue
        end = block["instructions"][-1]
        if end.get("metadata", {}).get("predicate") != "python_argument_supplied":
            continue
        targets = {edge["condition_text"]: edge["target_block_id"] for edge in cfg["edges"]
                   if edge["source_block_id"] == key}
        evidence = [{**end["metadata"]["source_span"], "reason": "Python applies the signature default only on omission."}]
        branch = {"op": "branch", "input": {"kind": "input", "index": 0}, "predicate": "selector",
                  "selector": {"path": [], "tests": [{"kind": "missing"}], "outcome": 1},
                  "true_target": targets[SUPPLIED], "false_target": targets[OMITTED], "evidences": evidence}
        records[end["id"]] = {"segments": [{"mode": "local", "ops": [branch], "returns": []}], "evidences": evidence}
        for target in targets.values():
            ir = cfg["blocks"][target]["instructions"][0]
            records[ir["id"]] = {"output_bindings": [{"output_index": 0, "value": {"kind": "input", "index": 0}}],
                                 "evidences": evidence}
    return records

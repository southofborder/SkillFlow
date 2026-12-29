"""Build program-derived transfers for a known value or port."""
from skillflow.cfg.construction.calls import source_span


def _input(index=0):
    return {"kind": "input", "index": index}


def _row(ir, ops, outputs):
    reason = "Transfer these values along this source invocation or iteration and its actual incoming edges."
    row = {"evidences": [{**source_span(ir), "reason": reason}]}
    if ops:
        row["segments"] = [{"mode": "local", "ops": ops, "returns": []}]
    if outputs:
        row["output_bindings"] = [{"output_index": i, "value": ref} for i, ref in enumerate(outputs)]
    return row


def _inputs(ir):
    return [{"literal": v.get("literal_value")} if v["type"] == "literal"
            else {v["type"]: v.get("semantic_name") or v["identifier"]} for v in ir["inputs"]]


def _absent(name):
    return {"op": "select_part", "input": {"kind": "literal", "value": {}},
            "path": [name], "on_missing": "absent", "output": name}

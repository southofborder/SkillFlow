"""Apply the declared fallback only to an omitted or undefined argument."""
from skillflow.processing.compiler.conditions import conditional_cases


def apply_defaults(row, defaults):
    """Place one missing test per supplied, nonconstant argument before its output."""
    for item in defaults:
        i = item["index"]
        name = f"default_{i}"
        fallback = ({"kind": "input", "index": item["literal_index"]} if "literal_index" in item
                    else {"kind": "literal", "value": item["value"]})
        guard = {"input_index": item.get("input_index", i), "path": [], "tests": [{"kind": "missing"}]}
        port = row["output_bindings"][i]
        row.setdefault("segments", []).append(conditional_cases(name, guard, fallback, port["value"]))
        port["value"] = {"kind": "local", "name": name}
    return row

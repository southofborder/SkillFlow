"""Bind a source-proven comparison or cardinality to its scalar computation."""
from collections import defaultdict
import re

from skillflow.processing.compiler.records import _input, _row
from skillflow.cfg.construction.calls import source_span
from skillflow.common.source.typescript import source_facts


_COMPARISONS = {"===": "eq", "!==": "ne", ">": "gt", ">=": "ge", "<": "lt", "<=": "le"}


def _expression(fact, ir):
    operand, *right = ir["inputs"]
    path = fact["path"][:-1] if fact["array_length"] else fact["path"]
    if path and operand["type"] == "result":
        # A separately projected input is not the whole object referenced in the source.
        name = operand.get("semantic_name") or operand["identifier"]
        if name.split(".")[-1] != fact["operand"]:
            return
    expr = {"op": "ref", "value": _input()}
    if path:
        expr = {"op": "field", "arg": expr, "path": path}
    if fact["array_length"]:
        expr = {"op": "count", "arg": expr}
    if "op" not in fact:
        return expr if not right else None
    op = _COMPARISONS.get(fact["op"])
    if not op:  # No implicit JavaScript equality coercion in the expression language.
        return
    if fact["undefined"]:
        if right or op not in ("eq", "ne"):
            return
        present = {"op": "present", "arg": expr}
        return present if op == "ne" else {"op": "not", "arg": present}
    literal = fact["value"]
    rhs = {"op": "literal", "value": literal}
    if right:
        actual = right[0].get("literal_value")
        if right[0]["type"] != "literal" or type(actual) is not type(literal) or actual != literal:
            return
        rhs = {"op": "ref", "value": _input(1)}
    return {"op": op, "left": expr, "right": rhs}


def bind_runtime_operands(unit, ir, files, locations):
    """Read syntax-proven metadata as data at its actual comparison site."""
    if unit.get("effects") or len(unit["relations"]) != 1 or len(ir["outputs"]) != 1:
        return
    field = unit["relations"][0]
    if not field.get("depends") or field.get("path") or field.get("copy_from"):
        return
    resources = {v["identifier"]: i for i, v in enumerate(ir["inputs"]) if v["type"] == "external_resource"}
    if not resources:
        return
    span = source_span(ir)
    ports = list(unit["inputs"] if unit.get("inputs") is not None else range(len(ir["inputs"])))
    if any(isinstance(p, dict) and "source" in p for p in ports):
        return  # Preserve an already explicit acquisition.
    for read in source_facts(files).get("runtime_reads", ()):
        if read["source"] != span or read["name"] not in resources:
            continue
        index = resources[read["name"]]
        key = f"runtime_{ir['id']}_{index}"
        locations[key] = dict(kind="runtime_context", name=span["file"] + "#" + read["name"],
            operand_refs=[dict(instruction_id=ir["id"], side="input", index=index)],
            access_scope="task", retention="task", evidences=[span])
        slot = ports.index(index) if index in ports else len(ports)
        ports[slot:slot+1] = [dict(name=key, source=key)]
        unit["inputs"] = ports
        if not any(d["input_index"] == slot for d in field["depends"]):
            field["depends"].append(dict(input_index=slot, property="value"))


def refine_member_expressions(unit, ir, files):
    """Use an exact source comparison when the declared member and its operands match."""
    span = source_span(ir)
    if not span or ir["opcode"] != "value" or len(ir["inputs"]) != 2 or unit.get("effects"):
        return
    if unit.get("inputs") not in (None, [0, 1]):
        return
    for row in unit["relations"]:
        if not isinstance(row, dict) or len(row.get("path") or []) != 1 or row.get("uncertain") or row.get("needs"):
            continue
        deps = row.get("depends") or []
        if len(deps) != 2 or not all(isinstance(d, dict) and d.get("input_index") == i and not d.get("path")
                                     for i, d in enumerate(deps)):
            continue
        choices = [c for c in source_facts(files)["conditions"] if c.get("member") == row["path"][0]
                   and c["source"]["file"] == span["file"] and span["start_line"] <= c["source"]["start_line"]
                   and c["source"]["end_line"] <= span["end_line"]]
        if len(choices) != 1 or not choices[0]["array_length"] or deps[0].get("property") != "cardinality":
            continue
        if expr := _expression(choices[0], ir):
            row.pop("depends")
            row["expression"] = expr


def expression_transfers(cfg, files):
    """Only replace an entire scalar result. A comparison inside a larger result stays local."""
    facts = source_facts(files)
    updates = {(c["source"]["file"], c["source"]["start_line"], c["source"]["end_line"], c["assignedMember"])
               for c in facts["calls"] if c.get("assignedMember")}
    by_span = defaultdict(list)
    for item in (*facts["conditions"], *facts["members"]):
        if item.get("op") or item["array_length"]:
            span = item["source"]
            by_span[span["file"], span["start_line"], span["end_line"]].append(item)

    generated = {}
    for block in cfg["blocks"].values():
        rows = block["instructions"]
        tested = {inp["identifier"]: source_span(ir) for ir in rows if ir["opcode"] == "dispatch"
                  and ir["metadata"].get("branch_test", {}).get("test") == "truthy"
                  for inp in ir["inputs"] if inp["type"] == "result"}
        for ir in rows:
            span = source_span(ir)
            # obj.key = call(...) with a materialized RHS and a fixed key port.
            ports = ir["inputs"]
            if (span and ir["opcode"] == "value" and len(ir["outputs"]) == 1 and len(ports) == 3
                    and ports[0]["type"] == ports[2]["type"] == "result"
                    and isinstance(key := ports[1].get("literal_value"), str)
                    and (span["file"], span["start_line"], span["end_line"], key) in updates):
                generated[ir["id"]] = _row(ir, [dict(op="update_fields", input=_input(),
                    updates=[dict(path=[key], value=_input(2))], output="updated")],
                    [dict(kind="local", name="updated")])
                continue
            if (not span or ir["opcode"] != "value" or len(ir["outputs"]) != 1
                    or len(ir["inputs"]) not in (1, 2) or ir["inputs"][0]["type"] not in ("result", "literal")
                    or len(ir["metadata"].get("source_actions", [])) > 1):
                continue
            choices = by_span.get((span["file"], span["start_line"], span["end_line"]))
            if not choices:
                continue
            # Only the whole condition of this dispatch, a direct assignment/return,
            # or a separately anchored expression can own the scalar formula.
            text = ir["metadata"].get("script_content", "").strip().rstrip(";,").strip()
            rhs = re.sub(r"^(?:return\s+|(?:(?:const|let|var)\s+)?[\w$]+\s*(?::[^=]+)?=\s*)", "", text)
            guard = tested.get(ir["outputs"][0]["identifier"]) or {}
            # A dispatch can cite the enclosing if statement including its body.
            test_line = guard.get("file") == span["file"] and guard.get("start_line") == span["start_line"]
            candidates = [item for item in choices if item["text"] == rhs
                          or item["text"] == ir["metadata"].get("expression")
                          or (item.get("predicate") and test_line)]
            if len(candidates) != 1 or (expr := _expression(candidates[0], ir)) is None:
                continue
            refs = [_input(i) for i in range(len(ir["inputs"]))]
            operation = {"op": "compute", "inputs": refs, "output": "scalar",
                         "dependencies": ["derived"] * len(refs),
                         "expression": {"expression": expr, "evidences": [
                             {**span, "reason": "The source expression determines this scalar result."}]}}
            generated[ir["id"]] = _row(ir, [operation], [{"kind": "local", "name": "scalar"}])
    return generated

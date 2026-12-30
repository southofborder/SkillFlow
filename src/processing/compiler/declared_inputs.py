"""Apply the external interface assumption to actual payload slots only."""
from copy import deepcopy

from skillflow.common.source.typescript import calls_at


def add_required(rows, requirements):
    """Normalize positive claims at the actual port, path and property."""
    slots = {slot["input_index"]: slot for slot in rows}
    for item in requirements:
        index = item["input_index"]
        if index not in slots:
            raise ValueError("Interface index must address a delivered argument")
        slot = slots[index]
        info = dict(path=item.get("path", []), property=item.get("property", "value"))
        if item.get("if_present"):
            info["if_present"] = True
        match = next((r for r in slot["required"] if r["property"] == info["property"]
                      and r.get("path", []) == info["path"]), None)
        if match is None:
            slot["required"].append(info)
        elif not info.get("if_present"):
            match.pop("if_present", None)
        if not info["path"] and info["property"] == "value":
            slot.update(remainder="independent")
            slot.pop("gap", None)
    return slots


def with_declared(effect, contract, evidence):
    """Merge positive declaration evidence. Never close unlisted sibling fields."""
    declared = effect.get("declared")
    if not declared:
        return contract
    if contract is None:
        from skillflow.processing.compiler.lowering import _invocation
        contract = _invocation({"target": effect.get("location", effect.get("target")),
                                "fields": effect.get("inputs", effect.get("fields", []))},
                               "The supplied declaration applies to this external call.", evidence)
    result = deepcopy(contract)
    slots = add_required(result["inputs"], declared)
    for index in {item["input_index"] for item in declared}:
        slot = slots[index]
        slot["reason"] += " EM19 preserves the supplied declared information."
        # Only leaf containers are open to Task-based selection. A record
        # with named children still has an unknown interface for extra keys.
        for item in declared:
            if item["input_index"] != index or item.get("property") != "presence":
                continue
            path = item.get("path", [])
            if any(r.get("path", [])[:len(path)] == path and (r.get("path", []) != path or r["property"] == "value")
                   for r in slot["required"]):
                continue
            if path:
                slot.setdefault("content_paths", []).append(path)
            else:
                slot.update(remainder="independent")
                slot.pop("gap", None)
    return result


def bind_declarations(ir, record, files, locations):
    """Use an unambiguous package declaration, never the object's inferred call-site type."""
    calls = calls_at(ir.get("metadata", {}).get("source_span"), files)
    if len(calls) != 1 or not calls[0].get("declared_inputs"):
        return
    call = calls[0]

    def bind(unit, inherited):
        citations = unit.get("evidences") or inherited
        effects = [e for e in unit.get("effects", ()) if e.get("kind") == "deliver"
                   and locations.get(e.get("target"), {}).get("kind") in {"tool", "remote"}]
        if len(effects) == 1 and len(effects[0]["fields"]) == len(call["args"]):
            effect = effects[0]
            explicit = {(r["input_index"], tuple(map(str, r.get("path", ()))))
                        for r in effect.get("declared", ())}
            for row in call["declared_inputs"]:
                # An authored content/role declaration can distinguish free text from an ID.
                if (row["input_index"], tuple(row["path"])) not in explicit:
                    effect.setdefault("declared", []).append(deepcopy(row))
            span = call["declaration"]
            unit["evidences"] = [*citations, {**span, "reason": "External parameter declaration (EM19)."}]
        for key in ("cases", "segments", "body"):
            for child in unit.get(key, ()):
                bind(child, citations)

    from skillflow.processing.compiler.scope import _source
    bind(record, [dict(row, reason="The invocation supplies the actual arguments.") for row in _source(ir)])

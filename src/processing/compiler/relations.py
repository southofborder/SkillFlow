"""Lower one source-backed field map to one auditable compute occurrence.

Only the map is authored. Both analysis directions use the same reviewed
rules. Inputs remain in their original order even when no output uses them.
"""
from __future__ import annotations

from pydantic import Field, model_validator

from skillflow.task.targets import GoalPath
from skillflow.processing.contracts.inputs import (
    DemandTransfer, InformationProperty, InformationRequirement, InputInformationRequirement,
)
from skillflow.common.types import Index, StrictSpec, Text


class CopySource(StrictSpec):
    input_index: Index
    path: GoalPath = Field(default_factory=list)


class Dependency(InputInformationRequirement):
    input_index: Index


class UncertainDependency(InformationRequirement):
    input_index: Index
    reason: Text


class OutputNeed(InformationRequirement):
    """A separately established inverse for one requested property of this result."""
    depends: list[Dependency]
    uncertain: list[UncertainDependency] = Field(default_factory=list)


class FieldRule(InformationRequirement):
    """Output selector with its content source and other influences."""
    property: InformationProperty = "value"
    copy_from: CopySource | None = None
    depends: list[Dependency] = Field(default_factory=list)
    uncertain: list[UncertainDependency] = Field(default_factory=list)
    exact: bool = Field(default=False, exclude_if=lambda v: not v)
    needs: list[OutputNeed] = Field(default_factory=list, exclude_if=lambda rows: not rows)

    @model_validator(mode="after")
    def supported_source(self):
        if self.copy_from is not None and self.property != "value":
            raise ValueError("copy_from requires a value output")
        if self.copy_from is None and not self.depends and not self.uncertain:
            raise ValueError("Declare the copied value, dependencies or scoped uncertainty; use literal for a constant")
        if self.needs and self.copy_from is not None:
            raise ValueError("A copy already transfers the requested information to its source")
        return self


def _field_rows(op, evidences):
    """Lower unit and response fields against their own positional arguments."""
    rules, needs = [], []
    used, uncertain = set(), set()

    def lower(field, path, *, forward):
        inputs = [{"input_index": i, "required": [], "remainder": "independent",
                   "reason": op["reason"]} for i in range(len(op["inputs"]))]

        def slot(index):
            if index >= len(inputs):
                raise ValueError(f"Relation input_index {index} is outside its {len(inputs)} actual inputs")
            return inputs[index]

        relation = {"kind": "derived"}
        if forward and field.exact:
            relation["exact"] = True
        if forward and field.copy_from is not None:
            source = field.copy_from.model_dump(mode="json")
            relation = {"kind": "copy", **source}
            slot(source["input_index"])["required"].append({"property": "value", "path": source["path"]})
            used.add(source["input_index"])
        for item in field.depends:
            required = slot(item.input_index)["required"]
            info = item.model_dump(mode="json", exclude={"input_index"})
            # A copied field can also control its own selection. Keep the copy
            # relation, with one demand for the field (unconditional wins).
            same = next((r for r in required if r["path"] == info["path"]
                         and r["property"] == info["property"]), None)
            if same is None:
                required.append(info)
            elif not item.if_present:
                same.pop("if_present", None)
            if forward:
                used.add(item.input_index)
        for item in field.uncertain:
            info = item.model_dump(mode="json", exclude={"input_index", "reason"})
            gap = {"code": "unsupported_relation", "reason": item.reason, "missing": item.reason,
                   "resolution": f"Establish how input {item.input_index} {info} affects "
                                 f"{op['output']} {field.property} at {field.path}.",
                   "evidences": evidences}
            slot(item.input_index).setdefault("unresolved_ranges", []).append({"information": info, "gap": gap})
            if forward:
                uncertain.add(item.input_index)
        return {"output": {"property": field.property, "path": path}, "inputs": inputs,
                **({"relation": relation} if forward else {}), "reason": op["reason"], "evidences": evidences}

    for raw in op["fields"]:
        field = FieldRule.model_validate(raw)
        rules.append(lower(field, field.path, forward=True))
        for need in field.needs:
            needs.append(lower(need, field.path + need.path, forward=False))
    return rules, needs, used - uncertain


def response_rows(fields, inputs, reason, evidences):
    """The request has no receiver slot. Unknown response fields stay open."""
    rules, needs, _ = _field_rows({"fields": fields, "inputs": inputs, "output": "response",
                                   "reason": reason}, evidences)
    if needs:
        raise ValueError("Use one response relation per output property")
    return rules


def lower_relation(op, evidences):
    """Compile a complete field map, including the complement of each row."""
    rules, needs, derived = _field_rows(op, evidences)
    parts = [rule["output"] for rule in rules]
    whole = {"property": "value", "path": []} in parts
    transfer = DemandTransfer.model_validate({"rules": rules, "needs": needs, **({} if whole else {"output_parts": parts})})
    return {"op": "compute", "inputs": op["inputs"], "output": op["output"],
            "dependencies": ["derived" if i in derived else "possible" for i in range(len(op["inputs"]))],
            "demand_transfer": transfer.model_dump(mode="json"), "evidences": evidences,
            **({"demands": op["demands"]} if "demands" in op else {})}

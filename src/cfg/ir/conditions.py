"""A field test and its language-specific branch selector."""
from typing import Literal

from pydantic import Field, FiniteFloat, model_validator

from skillflow.common.types import Index, StrictSpec


class Condition(StrictSpec):
    input_index: Index
    path: list[str | Index] = Field(default_factory=list)
    test: Literal["missing", "null", "string", "nonempty_string", "object", "array", "equals", "truthy"]
    value: str | int | FiniteFloat | bool | None = None

    @model_validator(mode="after")
    def comparison(self):
        if (self.test == "equals") != ("value" in self.model_fields_set):
            raise ValueError("Only equals needs a comparison value, including explicit null")
        return self


def selector(condition, ir):
    test = condition["test"]
    if test == "truthy":
        span = ir.get("metadata", {}).get("source_span") or {}
        if span.get("file", "").endswith((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")):
            test = "js_truthy"
        elif span.get("file", "").endswith(".py"):
            test = "python_truthy"
        else:
            # With no language-specific conversion, require a Boolean result.
            return {"path": condition.get("path", []), "tests": [{"kind": "equals", "value": True}]}
    row = {"kind": test}
    if test == "equals":
        row["value"] = condition["value"]
    return {"path": condition.get("path", []), "tests": [row]}

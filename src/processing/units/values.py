"""Lexical symbolic values shared by transfer and semantic declarations."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, JsonValue, TypeAdapter, field_validator

from skillflow.common.json_values import _check_json_value
from skillflow.common.types import Index, StrictSpec, Text
from skillflow.processing.units.selectors import CaseGuard


class InputRef(StrictSpec):
    kind: Literal["input"]
    index: Index


class LocalRef(StrictSpec):
    kind: Literal["local"]
    name: Text


class LiteralRef(StrictSpec):
    kind: Literal["literal"]
    value: JsonValue

    @field_validator("value", mode="before")
    @classmethod
    def strict_json(cls, value: Any):
        _check_json_value(value)
        return value


class AlternativesRef(StrictSpec):
    kind: Literal["alternatives"]
    items: list["ValueRef"]
    guard: CaseGuard | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("items")
    @classmethod
    def nonempty(cls, value):
        if not value:
            raise ValueError("alternatives must contain at least one candidate")
        return value


ValueRef = Annotated[InputRef | LocalRef | LiteralRef | AlternativesRef, Field(discriminator="kind")]
AlternativesRef.model_rebuild()
value_adapter = TypeAdapter(ValueRef)

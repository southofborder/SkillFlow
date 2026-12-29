"""Lexically scoped sensitivity labels and evidence gaps."""
from typing import Annotated

from pydantic import Field, model_validator

from skillflow.common.types import StrictSpec, Text
from skillflow.processing.generation import response as flat
from skillflow.processing.sensitivity.entries import EntryGap


class ScopedSensitivity(flat.FlatSensitivity):
    instruction_id: Text
    scope_path: list[str | Annotated[int, Field(strict=True, ge=0)]] = Field(default_factory=list)
    case_path: list[str | Annotated[int, Field(strict=True, ge=0)]] | None = None
    evidences: list[flat._WIRE_EVIDENCE_TYPES[0]] = Field(default_factory=list)

    @model_validator(mode="after")
    def scope_shape(self):
        if self.scope_path and not (len(self.scope_path) == 2 and self.scope_path[0] == "segments" and type(self.scope_path[1]) is int):
            raise ValueError("sensitivity scope is the IR or one existing for_each segment")
        if self.case_path is not None:
            path = self.case_path
            if not (path[::2] in (["segments", "cases"], ["segments", "body", "cases"])
                    and len(path) % 2 == 0 and all(type(index) is int for index in path[1::2])):
                raise ValueError("case_path must select one exact case in the IR or current for_each scope")
            if bool(self.scope_path) != (len(path) == 6) or self.scope_path and path[:2] != self.scope_path:
                raise ValueError("case_path must remain inside the declaration's exact lexical scope")
        return self


class SensitivityFragment(StrictSpec):
    declarations: list[ScopedSensitivity] = Field(default_factory=list)
    entry_gaps: list[EntryGap] = Field(default_factory=list)

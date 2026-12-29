"""Bind information requirements to explicit operands and operations."""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from skillflow.common.types import StrictSpec, Text
from skillflow.processing.generation import response as flat
from skillflow.task.targets import OperandGoal, OperationTaskGoal


class ScopedOperandGoal(OperandGoal):
    scope: Literal["instance", "definition"] = "instance"
    identifies: Text | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def reusable_target(self):
        if self.scope == "definition" and (self.expected is not None or not hasattr(self.target, "instruction_id")):
            raise ValueError("Use instance scope for expected references and non-instruction targets.")
        return self


class ScopedOperationGoal(OperationTaskGoal):
    scope: Literal["instance", "definition"] = "instance"
    identifies: Text | None = Field(default=None, exclude_if=lambda v: v is None)


class OperationDemands(StrictSpec):
    instruction_id: Text
    operation_path: list[str | Annotated[int, Field(strict=True, ge=0)]]
    demands: list[ScopedOperationGoal] = Field(min_length=1)


class CorrespondenceFragment(StrictSpec):
    realizations: list[flat.FlatRealization]
    demands: list[ScopedOperandGoal] = Field(default_factory=list)
    operation_demands: list[OperationDemands] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def bind_port(cls, value):
        """Share a single explicit input coordinate, never a purpose or scope."""
        if not (isinstance(value, dict) and isinstance(value.get("demands"), list)
                and isinstance(value.get("realizations"), list)):
            return value
        goals = value["demands"]
        if not any(isinstance(g, dict) and "target" not in g for g in goals):
            return value
        ports = {}
        for row in value["realizations"]:
            match row:
                case {"requirement_id": str(req), "bindings": [{"target": {"side": "input"} as target}]}:
                    ports[req] = target

        def bind(goal):
            if (isinstance(goal, dict) and "target" not in goal and goal.get("scope", "instance") == "instance"
                    and goal.get("preserve") != "action" and goal.get("expected") is None
                    and isinstance(req := goal.get("requirement_id"), str) and req in ports):
                return {**goal, "target": dict(ports[req])}
            return goal
        return {**value, "demands": [bind(goal) for goal in goals]}

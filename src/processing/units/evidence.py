"""Claim evidence points into frozen source or a typed reference registry.

The program extracts the cited content. A valid location does not establish
that the content supports the accompanying semantic interpretation.
"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from skillflow.task.models import TaskEvidence
from skillflow.common.types import StrictSpec, Text
from skillflow.cfg.ir.references import CFGTarget

SourceEvidence = TaskEvidence


def cfg_evidence_targets(value):
    """Visit only CFG citations in a processing record, never literal data."""
    if isinstance(value, dict):
        if value.get("kind") == "literal" or value.get("op") == "literal":
            return
        for key, child in value.items():
            if key == "evidences" and isinstance(child, list):
                yield from (row["target"] for row in child if isinstance(row, dict) and "target" in row)
            else:
                yield from cfg_evidence_targets(child)
    elif isinstance(value, list):
        for child in value:
            yield from cfg_evidence_targets(child)


def bind_evidence(value, ids):
    # Inherited citations can share an object. Resolve all old IDs before writing any new one.
    updates = [(target, ids[old]) for target in cfg_evidence_targets(value)
               if (old := target.get("instruction_id")) in ids]
    for target, actual in updates:
        target["instruction_id"] = actual


class RuleEvidence(StrictSpec):
    rule_id: Text
    reason: Text


class CFGEvidence(StrictSpec):
    target: CFGTarget
    reason: Text


SpecEvidence = SourceEvidence | CFGEvidence | RuleEvidence
Evidences = Annotated[list[SpecEvidence], Field(min_length=1)]
Operator = Literal["llm", "agent_runtime", "tool", "human"]
OPERATORS = ("llm", "agent_runtime", "tool", "human")


class OperatorSourceEvidence(SourceEvidence):
    value: Operator | None


class OperatorRuleEvidence(RuleEvidence):
    value: Operator | None


class OperatorCFGEvidence(CFGEvidence):
    value: Operator | None


OperatorEvidence = OperatorSourceEvidence | OperatorCFGEvidence | OperatorRuleEvidence

Effect = Literal[
    "context_read", "context_write", "fs_read", "fs_write", "net_send", "net_receive",
    "model_observe", "user_output", "transform",
]
RawEffect = Literal[
    "context_read", "context_write", "fs_read", "fs_write", "net_send", "net_receive",
    "user_output", "transform",
]
EFFECTS = (
    "context_read", "context_write", "fs_read", "fs_write", "net_send", "net_receive",
    "model_observe", "user_output", "transform",
)

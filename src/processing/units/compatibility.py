"""One structural operation/effect/boundary contract for specs and facts.

This module never infers labels from opcodes, tool names or evidence prose.
It checks only explicitly supplied abstract operations and boundary categories.
"""

from skillflow.common.validation import structural_error, validation_at

INTERACTION_EFFECTS = {
    "read": {"context_read", "fs_read"},
    "receive": {"net_receive"},
    "deliver": {"net_send", "model_observe", "user_output"},
    "write": {"context_write", "fs_write"},
}
EFFECT_BOUNDARIES = {
    "context_read": {"runtime_context"}, "context_write": {"runtime_context"},
    "fs_read": {"storage"}, "fs_write": {"storage"},
    "net_send": {"remote"}, "net_receive": {"remote"},
    "model_observe": {"model_context"}, "user_output": {"user"},
}
TRANSFORM_OPERATIONS = {"select_part", "exclude_parts", "update_fields", "build", "compute", "placeholder", "filter_items", "merge", "member", "append"}


def validate_event_operations(effect: str | None, operations: list[str]) -> None:
    if not operations:
        raise structural_error("validate_event_operations", "", "effect event must contain an atomic operation")
    primary = next((op for op, effects in INTERACTION_EFFECTS.items() if effect in effects), None)
    if primary is not None and primary not in operations:
        raise structural_error("validate_event_operations", "", f"effect event lacks its primary operation: {effect}/{primary}")
    if effect == "transform" and not TRANSFORM_OPERATIONS.intersection(operations):
        raise structural_error("validate_event_operations", "", "transform event lacks a data transformation")


def validate_operation_boundary(
    operation: str, effect: str | None, boundary_kind: str | None,
    *, dependencies: list[str] | None = None, input_count: int | None = None,
) -> None:
    """Check one operation; resolved records omit symbolic dependency lists.

    The symbolic specification additionally supplies compute dependency kinds.
    The standalone fact file still checks the same operation/boundary combination.
    """
    if effect is None:
        if operation == "compute":
            if dependencies is not None and any(value != "possible" for value in dependencies):
                raise structural_error("validate_operation_boundary", "", "effect-free compute only permits possible dependencies")
        elif operation in {"merge", "member", "branch", "append", "placeholder"}:
            pass
        elif operation not in {"receive", "deliver"}:
            raise structural_error("validate_operation_boundary", "", f"unsupported operation in an effect-free event: {operation}")
    elif operation in INTERACTION_EFFECTS and effect not in INTERACTION_EFFECTS[operation]:
        raise structural_error("validate_operation_boundary", "", f"atomic operation/effect mismatch: {operation}/{effect}")

    if operation in INTERACTION_EFFECTS:
        allowed = EFFECT_BOUNDARIES.get(effect, set())
        if effect is None:
            # An answer to a prompt is an acquisition from its recipient.
            # Only the outgoing prompt is a user_output.
            allowed = {"tool", "user"} if operation == "receive" else {"tool"}
        if boundary_kind not in allowed:
            raise structural_error("validate_operation_boundary", "",
                                   f"effect location kind mismatch: {operation}/{effect or 'effect-free'}/{boundary_kind}")
        if operation == "deliver" and input_count == 0 and boundary_kind not in {"tool", "remote"}:
            raise structural_error("validate_operation_boundary", "", "empty delivery inputs require an actual tool or remote request")
    elif boundary_kind is not None and operation != "placeholder":
        raise structural_error("validate_operation_boundary", "", "non-interaction operation must not declare a boundary")

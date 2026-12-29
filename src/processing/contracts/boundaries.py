"""Payload-bearing boundary coordinates shared by annotations, facts and DOE."""
from __future__ import annotations

from typing import Literal, Mapping

from pydantic import model_validator

from skillflow.processing.units.compatibility import validate_operation_boundary
from skillflow.common.types import StrictSpec
from skillflow.common.types import Text
from skillflow.common.types import Index
from skillflow.processing.units.operations import LocationSpec
from skillflow.processing.units.operations import IRSemantics
from skillflow.processing.units.operations import DeliverOp
from skillflow.processing.units.operations import WriteOp
from skillflow.processing.units.operations import iter_scoped_events


class SinkBoundary(StrictSpec):
    instruction_id: Text
    event_index: Index
    op_index: Index
    body_event_index: Index | None = None
    scope: Literal["element"] | None = None
    target: Text

    @model_validator(mode="after")
    def member_coordinates(self) -> "SinkBoundary":
        if (self.body_event_index is None) != (self.scope is None):
            raise ValueError("member sink requires both body position and element scope")
        return self


def content_boundary(
    operation: str, effect: str | None, location: LocationSpec | dict, *,
    target: str, instruction_id: str, event_index: int, op_index: int, body_event_index: int | None,
    has_payload: bool,
) -> SinkBoundary | None:
    """An empty tool call can be a required action without exposing any fields.

    An unbind has no write operand. Append contributes just its own operand.
    """
    if operation not in {"deliver", "write"}:
        return None
    location = location if isinstance(location, LocationSpec) else LocationSpec.model_validate(location)
    validate_operation_boundary(operation, effect, location.kind)
    if operation == "write" and location.state_only:
        return None
    if not has_payload:
        return None
    if location.access_scope == "task" and location.retention != "persistent":
        return None
    position = dict(instruction_id=instruction_id, event_index=event_index, op_index=op_index,
                    body_event_index=body_event_index, scope="element" if body_event_index is not None else None,
                    target=target)
    return SinkBoundary(**position)


def derive_sink_boundaries(
    locations: Mapping[str, LocationSpec | dict],
    ir_semantics: Mapping[str, IRSemantics | dict],
) -> list[SinkBoundary]:
    """Collect sinks in stable IR-key order and actual within-IR array order.

    Repeated effects remain distinct.  A member body carries its outer event,
    body event and element scope so recipient/payload pairing is preserved.
    """
    typed_locations = {
        key: value if isinstance(value, LocationSpec) else LocationSpec.model_validate(value)
        for key, value in locations.items()
    }
    boundaries = []
    for ir_id in sorted(ir_semantics):
        spec = ir_semantics[ir_id]
        spec = spec if isinstance(spec, IRSemantics) else IRSemantics.model_validate(spec)
        for event_index, body_index, event in iter_scoped_events(spec):
            effect = event.effect
            for op_index, operation in enumerate(event.atomic_ops):
                if not isinstance(operation, (DeliverOp, WriteOp)):
                    continue
                boundary = content_boundary(operation.op, effect, typed_locations[operation.target],
                    instruction_id=ir_id, event_index=event_index, op_index=op_index,
                    body_event_index=body_index, target=operation.target,
                    has_payload=operation.input is not None if isinstance(operation, WriteOp) else bool(operation.inputs))
                if boundary is not None:
                    boundaries.append(boundary)
    return boundaries

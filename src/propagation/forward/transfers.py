"""Reuse an instruction's local contribution, never a caller's memory."""

from skillflow.propagation.forward.interpreter import mapping
from skillflow.propagation.forward.selectors import compatible_bindings
from skillflow.propagation.facts.models import FlowState


def _delta(before, after):
    return {k: after.get(k) for k in before.keys() | after.keys() if after.get(k) != before.get(k)}


def _apply(state, delta):
    row = dict(state)
    for key, value in delta.items():
        if value is None:
            row.pop(key, None)
        else:
            row[key] = value
    return row


class Transfers:
    """One evaluation per input projection until an observed fact changes."""

    def __init__(self, interpreter):
        self.interpreter = interpreter
        self.known = {}
        self.empty = FlowState()
        self.hits = self.misses = 0

    def _independent(self, guards, state, local):
        # A case may also narrow an otherwise unrelated live result. Share
        # only when these filters leave all passed-through values untouched.
        return not guards or all(
            compatible_bindings(guard, self.interpreter.registry.bindings(identity))
            for loc, ids in state.items() if loc.kind == "result" and loc not in local
            for identity in ids for guard in guards)

    def evaluate(self, ir, spec, snapshot, state, local):
        engine = self.interpreter
        registry = engine.registry
        pred = engine.active_predecessor
        incoming = engine.predecessor_states.get(pred, {})
        key = (ir["id"], pred, engine.loop_backedge_available,
               frozenset((loc, state.get(loc), incoming.get(loc)) for loc in local))
        saved = self.known.get(key)
        if saved is not None:
            observed, guards, record, delta, outcomes, diagnostics = saved
            if registry.reuse_reads(observed) and self._independent(guards, state, local):
                self.hits += 1
                return (record, _apply(state, delta),
                        [(_apply(state, diff), trace) for diff, trace in outcomes], diagnostics)

        self.misses += 1
        with registry.observe_reads() as observed:
            record = engine.evaluate(ir, spec, snapshot(state))
        exit_state = mapping(record.exit_state)
        diagnostics = engine.last_diagnostics
        guards = engine.row_filters
        if self._independent(guards, state, local):
            template = record.model_copy(update={"entry_state": self.empty, "exit_state": self.empty})
            outcomes = [(_delta(state, row), trace) for row, trace in engine.outcome_states]
            self.known[key] = (observed, guards, template, _delta(state, exit_state), outcomes, diagnostics)
        return record, exit_state, engine.outcome_states, diagnostics

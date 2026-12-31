"""Unavailable values travel with execution rows, never as invented Data."""
from skillflow.propagation.facts.models import FlowLocation
from skillflow.processing.units.operations import iter_scoped_events, state_write_target
from skillflow.processing.units.uses import active_value_uses
from skillflow.propagation.forward.liveness import _ambient_locations, _operand_locations, _ref_locations


class FailureRow(dict):
    __slots__ = ("unavailable", "controls")

    def __init__(self, state=(), *, unavailable=None, controls=None):
        super().__init__(state)
        self.unavailable = dict(unavailable or {})
        self.controls = dict(controls or {})

    def __eq__(self, other):
        return (dict.__eq__(self, other) and self.unavailable == getattr(other, "unavailable", {})
                and self.controls == getattr(other, "controls", {}))

    def __ne__(self, other):
        return not self == other

    def project(self, keep):
        return FailureRow({loc: ids for loc, ids in self.items() if loc in keep and ids},
            unavailable={loc: causes for loc, causes in self.unavailable.items() if loc in keep},
            controls=self.controls)

    def with_state(self, state):
        return FailureRow(state, unavailable=self.unavailable, controls=self.controls)


def row_failure_key(state):
    return (tuple(sorted((loc.kind, loc.name, tuple(sorted(causes)))
                         for loc, causes in getattr(state, "unavailable", {}).items())),
            tuple(sorted((cause, join or "") for cause, join in getattr(state, "controls", {}).items())))


def dependencies(ir, spec, interpreter, block, predecessor, state):
    """Read actual declared uses; a strong overwrite does not read old content."""
    reads = set(_ambient_locations(ir, block, interpreter))
    writes, clears, state_evidence = set(), set(), set()
    controls = ir["opcode"] == "dispatch"
    def case_may_execute(case):
        """Exclude only an impossible typed selector on an available snapshot."""
        if case is None or case.guard is None:
            return True
        from skillflow.processing.units.literals import literal_choice
        from skillflow.propagation.forward.selectors import selector_outcomes
        guard = case.guard.model_dump(mode="json")
        ref = case.guard.reference
        if ref.kind == "literal":
            return literal_choice(ref.value, guard) == guard["outcome"]
        if ref.kind != "input":
            return True  # The producing operation has not run yet.
        operand = ir["inputs"][ref.index]
        if operand["type"] == "literal":
            return literal_choice(operand.get("literal_value"), guard) == guard["outcome"]
        locations = _operand_locations(ir, "input", ref.index, interpreter)
        if not locations or any(loc in state.unavailable for loc in locations):
            return True
        identities = set().union(*(state.get(loc, ()) for loc in locations))
        if not identities:
            return True
        outcomes = set().union(*(selector_outcomes(interpreter.registry, identity, guard)
                                 for identity in identities))
        return not outcomes or guard["outcome"] in outcomes

    scoped_events = list(iter_scoped_events(spec))
    active_cases = {event.case.id: case_may_execute(event.case)
                    for _, _, event in scoped_events if event.case is not None}
    def false_guard(ref):
        if ref is None:
            return False
        if ref.kind == "literal":
            return ref.value is False
        if ref.kind == "alternatives":
            return bool(ref.items) and all(false_guard(child) for child in ref.items)
        if ref.kind != "input":
            return False
        locations = _operand_locations(ir, "input", ref.index, interpreter)
        if not locations or any(loc in state.unavailable for loc in locations):
            return False
        ids = set().union(*(state.get(loc, ()) for loc in locations))
        if not ids:
            return False
        # Only direct concrete Boolean candidates establish absence of use.
        # Opaque values and relations are never evaluated as Python truthiness.
        contents = [interpreter.registry.get(identity).content for identity in ids]
        return all(content.form == "literal" and content.value is False for content in contents)
    for binding in spec.output_bindings:
        reads.update(_ref_locations(binding.value, ir, interpreter))
        operand = ir["outputs"][binding.output_index]
        location = FlowLocation(kind="result", name=operand["identifier"])
        writes.add(location)
        clears.add(location)
    for group in spec.outcome_bindings:
        for index in (group.completion_index, group.return_index, group.exception_index):
            if index is not None:
                locations = _operand_locations(ir, "output", index, interpreter)
                writes.update(locations)
                clears.update(locations)
        for case in group.cases:
            if case.value is not None and active_cases.get(case.case_id, True):
                reads.update(_ref_locations(case.value, ir, interpreter))
    for event in spec.events:
        if getattr(event, "kind", None) == "for_each":
            reads.update(_ref_locations(event.collection, ir, interpreter))
            if event.yield_value is not None:
                reads.update(_ref_locations(event.yield_value, ir, interpreter))
    for _, body, event in scoped_events:
        if event.case and event.case.guard:
            reads.update(_ref_locations(event.case.guard.reference, ir, interpreter))
        if event.case is not None and not active_cases[event.case.id]:
            continue
        for op in event.atomic_ops:
            if op.op == "merge" and predecessor is not None:
                for incoming in op.incoming:
                    if incoming.predecessor == predecessor:
                        reads.update(_ref_locations(incoming.value, ir, interpreter))
            else:
                for use in active_value_uses(op, ir):
                    if use.role != "control" and false_guard(use.when):
                        continue
                    reads.update(_ref_locations(use.value, ir, interpreter))
            if op.op == "read":
                reads.update(interpreter.aliases(interpreter.locations[op.location]))
            elif (target_id := state_write_target(op)) is not None:
                target = interpreter.locations[target_id]
                aliases = set(interpreter.aliases(target))
                writes.update(aliases)
                state_evidence.update(aliases)
                strong = (op.op == "write" and body is None and event.case is None and spec.order == "fixed"
                          and not op.may and not interpreter.is_unknown_address(target)
                          and op.mode in {"replace", "delete"})
                if strong:
                    clears.add(target)
                    reads.update(aliases - {target})
                else:
                    reads.update(aliases)
            elif op.op == "branch":
                controls = True
    return reads, writes, clears, state_evidence, controls


def poison(row, locations, causes):
    for loc in locations:
        row.pop(loc, None)
        row.unavailable[loc] = row.unavailable.get(loc, frozenset()) | frozenset(causes)


def reconvergences(successors):
    """Only a finite, common postdominator discharges unknown branch control.

    Cycles with no guaranteed finite exit have no discharge proof.
    """
    # Work backwards from exits. A cycle never becomes ready, preserving
    # the finite-exit requirement without a graph-wide fixed point.
    parents = {node: [] for node in successors}
    pending = {node: len(children) for node, children in successors.items()}
    for node, children in successors.items():
        for child in children:
            parents[child].append(node)
    ready = [node for node in successors if not pending[node]]
    post, result = {}, dict.fromkeys(successors)
    while ready:
        node = ready.pop()
        children = successors[node]
        common = set.intersection(*(post[child] for child in children)) if children else set()
        # Common postdominators form a chain. Its nearest member has all
        # the others as its own postdominators.
        result[node] = max(common, key=lambda item: len(post[item]), default=None)
        post[node] = common | {node}
        for parent in parents[node]:
            pending[parent] -= 1
            if not pending[parent]:
                ready.append(parent)
    return result

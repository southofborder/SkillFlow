"""Forward may propagation with finite loop equations and immutable publication."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from heapq import heappop, heappush
from itertools import count
from weakref import WeakValueDictionary
import json

from skillflow.propagation.data import DataRegistry
from skillflow.cfg.ir.cfg import ControlFlowGraph
from skillflow.cfg.ir.entries import entry_roots, initial_state_sources
from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import canonical_graph_sha256
from skillflow.propagation.data.summary import content_description
from skillflow.propagation.forward.selectors import compatible_bindings
from skillflow.propagation.forward.transfers import Transfers
from skillflow.processing.contracts.profiles import AnnotationPayload
from skillflow.processing.contracts.profiles import SCHEMA_VERSION as PROFILE_VERSION
from skillflow.propagation.forward.interpreter import PendingValue
from skillflow.propagation.forward.interpreter import PropagationLimitError
from skillflow.propagation.forward.interpreter import TransferInterpreter
from skillflow.propagation.forward.interpreter import forward_identity
from skillflow.propagation.forward.interpreter import join_versions
from skillflow.propagation.forward.interpreter import mapping
from skillflow.propagation.forward.interpreter import plain
from skillflow.propagation.forward.interpreter import static_key
from skillflow.propagation.facts.models import FlowState, FlowLocation, StateBinding
from skillflow.propagation.facts.models import IRFlowRecord, ForEachRecord, OutcomeRouteRecord
from skillflow.propagation.facts.records import PropagationRecords
from skillflow.processing.compiler.validation import validate_specs
from skillflow.processing.units.operations import state_write_target
from skillflow.processing.units.selectors import is_truth_test
from skillflow.processing.compiler.order import value_refs
from skillflow.processing.units.operations import iter_scoped_events
from skillflow.processing.compiler.order import precedence_closure
from skillflow.processing.contracts.limitations import unmodeled_ids, reachable_instructions
from skillflow.propagation.forward.execution_errors import OperationExecutionError
from skillflow.propagation.forward.failure_scope import (
    FailureRow, row_failure_key, dependencies, poison, reconvergences,
)


@dataclass
class PropagationResult:
    status: str
    registry: DataRegistry
    records: PropagationRecords
    coverage: dict[str, str]
    diagnostics: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    initial_data: dict = field(default_factory=dict)
    initial_state: dict = field(default_factory=dict)


class _Snapshots:
    """Share immutable bindings while their records are live in this solve."""

    def __init__(self):
        self.bindings = {}
        self.states = WeakValueDictionary()

    def cell(self, pair):
        cell = self.bindings.get(pair)
        if cell is None:
            loc, ids = pair
            cell = ((loc.kind, loc.name, tuple(sorted(ids))), StateBinding(location=loc, data_ids=ids))
            self.bindings[pair] = cell
        return cell

    def atoms(self, row):
        return tuple(self.cell(pair)[1] for pair in row.items() if pair[1])

    def key(self, row, skip=()):
        return (tuple(sorted(self.cell(p)[0] for p in row.items() if p[1] and p[0] not in skip)), *row_failure_key(row))

    def __call__(self, row):
        key = self.key(row)[0]
        snapshot = self.states.get(key)
        if snapshot is None:
            items = self.atoms(row)
            # Each pair was validated above. Revalidating the immutable
            # sequence here would duplicate every location and binding.
            snapshot = FlowState.model_construct(bindings=items).index_bindings()
            self.states[key] = snapshot
        return snapshot


def _join_ir_records(paths):
    """Join location sets only at publication. Keep operation alternatives paired."""
    variants, entries, exits = zip(*paths)

    def join(states):
        # A shared binding can occur on thousands of paths.
        unique = {id(b): b for row in states for b in row}
        return FlowState.from_mapping(join_versions((b.location, b.data_ids) for b in unique.values()))

    first = variants[0]
    if len(paths) == 1:
        return first.model_copy(update={"entry_state": join(entries), "exit_state": join(exits)})
    events = []
    for index, event in enumerate(first.events):
        # Reused transfers share the event, not the entry/exit states or
        # control routes. Join each event once, retaining every state below.
        items = {id(record.events[index]): record.events[index] for record in variants}.values()
        if isinstance(event, ForEachRecord):
            instances = {canonical_sha256(instance.model_dump(mode="json")): instance
                         for item in items for instance in item.instances}
            events.append(event.model_copy(update={
                "instances": [instances[key] for key in sorted(instances)],
                "collections": frozenset().union(*(item.collections for item in items)),
                "outputs": frozenset().union(*(item.outputs for item in items))}))
        else:
            events.append(event.model_copy(update={"atomic_ops": [TransferInterpreter._merge_operations(
                [item.atomic_ops[position] for item in items]) for position in range(len(event.atomic_ops))]}))
    traces = {canonical_sha256(plain(row)): row for record in variants for row in record.outcomes}
    routes = {(row.group, row.case_id, row.target): row for record in variants for row in record.outcome_routes}
    return IRFlowRecord(order=first.order, precedence=first.precedence,
        entry_state=join(entries), exit_state=join(exits), events=events,
        outcomes=[traces[key] for key in sorted(traces)], outcome_routes=[routes[key] for key in sorted(routes)])


def _guard_operand_origin(ir, spec, record, event_index, op_index):
    """Prove a local field guard reads a particular immutable result version."""
    ref = plain(spec.events[event_index].atomic_ops[op_index])["input"]
    if ref["kind"] != "local":
        return None
    # A condition can alias an unrelated Data object with the same content.
    # Follow the typed producer and its recorded paired inputs, not content.
    preceding = [(e, o, plain(op)) for e, event in enumerate(spec.events[:event_index+1])
                 for o, op in enumerate(getattr(event, "atomic_ops", [])) if (e, o) < (event_index, op_index)]
    for e, index, producer in reversed(preceding):
        if producer.get("output") != ref["name"]:
            continue
        if producer["op"] != "select_part" or producer["input"]["kind"] != "input":
            return None
        operand = ir["inputs"][producer["input"]["index"]]
        if operand["type"] != "result":
            return None
        actual = record.events[e].atomic_ops[index]
        return FlowLocation(kind="result", name=operand["identifier"]), actual.alternatives
    return None


def _comparison_route(raw, alternative, target, registry, comparisons):
    """Project a Boolean decision onto the subject of its equality test."""
    if not comparisons or raw["true_target"] == raw["false_target"] or len(alternative.inputs[0]) != 1:
        return None, None
    identity, = alternative.inputs[0]
    test = comparisons.get(identity)
    if not test:
        return None, None
    fact = registry.facts.get(identity)
    if fact and (len(fact["variants"]) != 1 or fact["scope"] in registry.scopes.values()):
        return None, None
    truth = target == raw["true_target"]
    selector = raw.get("selector")
    if selector and not selector["path"] and is_truth_test(selector["tests"]):
        truth = truth == (selector["outcome"] == 0)
    elif raw["predicate"] != "truthy":
        return None, None
    return test.subject, test.binding(truth)


def _guarded_outgoing(state, successors, decisions, registry, max_variants, comparisons=None):
    """Route only the member/operand candidates admitted by each typed guard."""
    routes = [(target, state) for target in successors]
    for ir, spec, record, event_index, op_index, operation in decisions:
        raw = plain(spec.events[event_index].atomic_ops[op_index])
        ref, condition_location = raw["input"], None
        if ref["kind"] == "input":
            operand = ir["inputs"][ref["index"]]
            # A context operand can alias several runtime locations and was
            # evaluated at IR entry. It does not prove a block-exit version.
            if operand["type"] == "result":
                condition_location = FlowLocation(kind="result", name=operand["identifier"])
        elif ref["kind"] == "local":
            for binding in spec.output_bindings:
                if plain(binding.value) == ref:
                    condition_location = FlowLocation(kind="result", name=ir["outputs"][binding.output_index]["identifier"])
        origin = _guard_operand_origin(ir, spec, record, event_index, op_index)
        selected = {}
        for target, before in routes:
            for alternative in operation.alternatives:
                if target not in alternative.branch_targets:
                    continue
                subject, proof = _comparison_route(raw, alternative, target, registry, comparisons)
                roots_by_origin = None
                if origin is not None:
                    pairs = [row for row in origin[1] if row.outputs[0] & alternative.inputs[0]
                             and compatible_bindings(alternative.bindings, row.bindings)]
                    # The producing result may be dead on this edge; absence
                    # is no reason to reject a route.
                    if pairs and origin[0] in before:
                        roots_by_origin = frozenset(identity for row in pairs for identity in row.inputs[0])
                after = {}
                for location, values in before.items():
                    # Stored versions survive other members. Their creation
                    # context is preserved by a read/use alias, not a filter.
                    compatible = (values if location.kind != "result" else frozenset(
                        identity for identity in values if compatible_bindings(alternative.bindings, registry.bindings(identity))))
                    if compatible == values:
                        compatible = values
                    if location == condition_location:
                        roots = set()
                        pending = list(alternative.inputs[0])
                        while pending:
                            identity = pending.pop()
                            if identity in roots:
                                continue
                            roots.add(identity)
                            content = content_description(registry, identity)
                            options = ([item["content"] for item in content["variants"]]
                                       if content["form"] == "loop_summary" else [content])
                            pending.extend(item["base"] for item in options
                                           if item["form"] == "selection" and not item["path"])
                        compatible &= roots
                    if roots_by_origin is not None and location == origin[0]:
                        compatible &= roots_by_origin
                    if location.kind == "result" and subject in compatible:
                        from skillflow.propagation.forward.selectors import routed_identity
                        compatible = (compatible - {subject}) | {routed_identity(registry, subject, proof)}
                    if raw.get("selector") and location.kind == "result" and any(
                            axis.startswith(("selector:", "python-handler:")) for axis in alternative.bindings):
                        from skillflow.propagation.forward.selectors import routed_identity
                        compatible = frozenset(routed_identity(registry, identity, alternative.bindings)
                            if identity in alternative.inputs[0] or (
                                roots_by_origin is not None and location == origin[0] and identity in roots_by_origin)
                            else identity for identity in compatible)
                    if compatible:
                        after[location] = compatible
                # Each row describes one simultaneous assignment. Narrow a
                # result to its compatible versions or discard the entire row.
                if any(loc.kind == "result" and loc not in after for loc in before):
                    continue
                key = (target, tuple(sorted((location.kind, location.name, tuple(sorted(values))) for location, values in after.items())))
                selected[key] = (target, after)
        routes = list(selected.values())
        if len(routes) > max_variants:
            raise PropagationLimitError("typed guard route count exceeds the relation budget")
    return routes


def _scc(nodes, adjacency):
    """Iterative Kosaraju, also safe for large straight-line generated graphs."""
    seen, order = set(), []
    for start in sorted(nodes):
        if start in seen:
            continue
        stack = [(start, False)]
        while stack:
            node, finish = stack.pop()
            if finish:
                order.append(node)
            elif node not in seen:
                seen.add(node)
                stack.append((node, True))
                stack.extend((child, False) for child in sorted(adjacency.get(node, ()), reverse=True)
                             if child not in seen)
    reverse = {node: set() for node in nodes}
    for node, children in adjacency.items():
        for child in children:
            reverse.setdefault(child, set()).add(node)
    seen = set()
    result = []
    for start in reversed(order):
        if start in seen:
            continue
        component, stack = set(), [start]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            component.add(node)
            stack.extend(reverse.get(node, ()))
        result.append(component)
    return result


def _loop_order(components, successors, regions):
    """Schedule a loop body (including inner loops) before its next turn.

    Use the existing natural header when there is one. Multiple-entry
    components remain ordinary worklists. No edge or exit is removed.
    """
    todo = list(reversed(components))
    rank = {}
    while todo:
        group = todo.pop()
        head = next((b for b in group if group <= regions.get(b, set())), None) if len(group) > 1 else None
        if head is None:
            order = len(rank)
            rank.update(dict.fromkeys(group, order))
        else:
            body = group - {head}
            todo.append({head})
            todo.extend(reversed(_scc(body, {b: successors[b] & body for b in body})))
    return rank


def _graph(cfg):
    predecessors = {block: set() for block in cfg["blocks"]}
    successors = {block: set() for block in cfg["blocks"]}
    for edge in cfg["edges"]:
        a, b = edge["source_block_id"], edge["target_block_id"]
        successors[a].add(b)
        predecessors[b].add(a)
    roots = entry_roots(cfg)
    reachable, pending = set(), list(roots)
    while pending:
        node = pending.pop()
        if node not in reachable:
            reachable.add(node)
            pending.extend(successors[node])
    return roots, reachable, predecessors, successors


def _references(ref, ir, local_nodes, interpreter, memory):
    ref = plain(ref)
    if ref["kind"] == "literal":
        return set()
    if ref["kind"] == "local":
        return {local_nodes[(ir["id"], ref["name"])]}
    if ref["kind"] == "alternatives":
        return set().union(*(_references(r, ir, local_nodes, interpreter, memory) for r in ref["items"]))
    operand = ir.get("inputs", [])[ref["index"]]
    if operand["type"] == "result":
        return {"result:" + operand["identifier"]}
    if operand["type"] == "context_key":
        locs = interpreter.context_locations(ir, ref["index"])
        return set().union(*(memory.get(loc, set())
                             for location in locs for loc in interpreter.aliases(location)))
    return set()


def _reaching_memory(cfg, annotation, interpreter, reachable, roots, predecessors, successors):
    """Finite reaching definitions, retaining definite overwrite/deletion kills.

    A shared location is not one timeless node: resets before reads can break a
    data feedback cycle even while the control-flow loop remains present.
    """
    locations = interpreter.initial_locations()
    seed = {loc: {"initial:" + static_key(loc.kind, loc.name)} for loc in locations}
    out, snapshots, evaluated = {}, {}, set()
    queue, queued = deque(sorted(roots)), set(roots)
    unmodeled = unmodeled_ids(annotation)
    while queue:
        block = queue.popleft()
        queued.remove(block)
        incoming = [out[p] for p in predecessors[block] if p in out]
        if block in roots:
            incoming.append(seed)
        state = {}
        for prior in incoming:
            for loc, definitions in prior.items():
                state.setdefault(loc, set()).update(definitions)
        complete = True
        for ir in cfg["blocks"][block]["instructions"]:
            if ir["id"] in unmodeled:
                complete = False
                break
            ops = [(e, b, o, op) for e, b, event in iter_scoped_events(annotation.ir_semantics[ir["id"]])
                   for o, op in enumerate(event.atomic_ops)]
            spec = annotation.ir_semantics[ir["id"]]
            uncertain = spec.order == "partial"
            base_state = {loc: set(defs) for loc, defs in state.items()}
            snapshots[(ir["id"], "entry")] = base_state
            closure = precedence_closure(spec)
            seen_events = set()
            for e, b, o, op in ops:
                if uncertain:
                    # Weak partial-order memory retains entry candidates and
                    # only writes that can precede this operation. The same
                    # compiled constraints drive concrete candidate scheduling.
                    visible = {loc: set(defs) for loc, defs in base_state.items()}
                    for we, wb, wo, write in ops:
                        target_id = state_write_target(write)
                        if target_id and getattr(write, "mode", None) != "delete" and (we, wb, wo) != (e, b, o) and (we, wb, wo) not in closure[(e, b, o)]:
                            for loc in interpreter.aliases(interpreter.locations[target_id]):
                                visible.setdefault(loc, set()).add(static_key(ir["id"], we, wb, wo))
                else:
                    visible = {loc: set(defs) for loc, defs in state.items()}
                snapshots[(ir["id"], e, b, o)] = visible
                if e not in seen_events:
                    snapshots[(ir["id"], e, None, -1)] = visible
                    seen_events.add(e)
                target_id = state_write_target(op)
                if target_id:
                    target = interpreter.locations[target_id]
                    for loc in interpreter.aliases(target):
                        weak = uncertain or op.op == "placeholder" or op.may or loc != target or interpreter.is_unknown_address(target)
                        if getattr(op, "mode", None) == "delete":
                            if not weak:
                                state.pop(loc, None)
                        elif weak:
                            state.setdefault(loc, set()).add(static_key(ir["id"], e, b, o))
                        else:
                            state[loc] = {static_key(ir["id"], e, b, o)}
            snapshots[(ir["id"], -1, -1)] = {loc: set(defs) for loc, defs in state.items()}
        if not complete:
            continue
        changed = block not in evaluated or out.get(block) != state
        evaluated.add(block)
        out[block] = state
        if changed:
            for nxt in sorted(successors[block] & reachable):
                if nxt not in queued:
                    queued.add(nxt)
                    queue.append(nxt)
    return snapshots


def _generation_feedback(cfg, annotation, interpreter, reachable, roots, predecessors, successors):
    """Find generation on value-feedback cycles inside CFG cycles.

    Shared-state dependencies include possible aliases; a straight-line read /
    write is never rejected solely because it has a memory dependence.
    """
    findings = []
    memory_inputs = _reaching_memory(cfg, annotation, interpreter, reachable, roots, predecessors, successors)
    for blocks in _scc(reachable, {b: successors[b] & reachable for b in reachable}):
        if len(blocks) == 1 and next(iter(blocks)) not in successors[next(iter(blocks))]:
            continue
        instructions = [ir for b in sorted(blocks) for ir in cfg["blocks"][b]["instructions"]
                        if (ir["id"], "entry") in memory_inputs]
        nodes, edges, generators, positions, locals_ = set(), {}, set(), {}, {}

        def edge(a, b):
            nodes.update([a, b])
            edges.setdefault(a, set()).add(b)

        scoped_locals = {}
        for ir in instructions:
            spec = annotation.ir_semantics[ir["id"]]
            for e, b, event in iter_scoped_events(spec):
                for o, operation in enumerate(event.atomic_ops):
                    if getattr(operation, "output", None) is not None:
                        target_map = locals_ if b is None else scoped_locals.setdefault((ir["id"], e), {})
                        target_map[(ir["id"], operation.output)] = static_key(ir["id"], e, b, o)
            for e, event in enumerate(spec.events):
                if getattr(event, "kind", None) == "for_each":
                    scoped_locals.setdefault((ir["id"], e), {})[(ir["id"], event.item)] = static_key(ir["id"], e, "element")
                    if event.output is not None:
                        locals_[(ir["id"], event.output)] = static_key(ir["id"], e, "collection")
        for ir in instructions:
            spec = annotation.ir_semantics[ir["id"]]
            for e, event in enumerate(spec.events):
                if getattr(event, "kind", None) == "for_each":
                    node = static_key(ir["id"], e, "element")
                    nodes.add(node)
                    generators.add(node)
                    positions[node] = {"instruction_id": ir["id"], "event_index": e, "scope": "element"}
                    memory = memory_inputs[(ir["id"], e, None, -1)]
                    for source in _references(event.collection, ir, locals_, interpreter, memory_inputs[(ir["id"], "entry")]):
                        edge(source, node)
                    if event.output is not None:
                        collected = locals_[(ir["id"], event.output)]
                        generators.add(collected)
                        positions[collected] = {"instruction_id": ir["id"], "event_index": e, "scope": "element"}
                        edge(node, collected)
                        active = {**locals_, **scoped_locals[(ir["id"], e)]}
                        for source in _references(event.yield_value, ir, active, interpreter,
                                                  memory_inputs[(ir["id"], "entry")]):
                            edge(source, collected)
            for e, b, event in iter_scoped_events(spec):
                active_locals = locals_ if b is None else {**locals_, **scoped_locals[(ir["id"], e)]}
                for o, operation in enumerate(event.atomic_ops):
                    op = plain(operation)
                    node = static_key(ir["id"], e, b, o)
                    nodes.add(node)
                    positions[node] = {"instruction_id": ir["id"], "event_index": e, "op_index": o}
                    if b is not None:
                        positions[node]["body_event_index"] = b
                    memory = memory_inputs[(ir["id"], e, b, o)]
                    from skillflow.processing.units.uses import active_value_uses
                    dependencies = set().union(*(_references(use.value, ir, active_locals, interpreter, memory_inputs[(ir["id"], "entry")])
                                                  for use in active_value_uses(operation, ir)))
                    if op["op"] == "read":
                        dependencies.update(set().union(*(memory.get(loc, set())
                                            for loc in interpreter.aliases(interpreter.locations[op["location"]]))))
                    if op["op"] == "write" and op["mode"] == "append":
                        dependencies.update(set().union(*(memory.get(loc, set())
                                            for loc in interpreter.aliases(interpreter.locations[op["target"]]))))
                        generators.add(node)
                    if op["op"] in {"receive", "select_part", "exclude_parts", "update_fields", "build", "compute", "filter_items", "placeholder"}:
                        generators.add(node)
                    for source in dependencies:
                        edge(source, node)
            for binding in spec.output_bindings:
                target = "result:" + ir["outputs"][binding.output_index]["identifier"]
                for source in _references(binding.value, ir, locals_, interpreter, memory_inputs[(ir["id"], "entry")]):
                    edge(source, target)
        for component in _scc(nodes, edges):
            if (len(component) > 1 or any(n in edges.get(n, ()) for n in component)) and component & generators:
                findings.append({
                    "code": "unsupported_feedback", "blocks": sorted(blocks),
                    "operations": [positions[n] for n in sorted(component) if n in positions],
                    "reason": "The loop contains feedback dependencies that generate data; this version does not collapse infinitely many versions into one identity.",
                })
    return findings


def _seed_state(cfg, annotation, interpreter, registry, supplied):
    state = mapping(supplied) if supplied is not None else {}
    locations = interpreter.initial_locations()
    optional = set()
    if supplied is None:
        for block in cfg["blocks"].values():
            if block.get("data_source_kind") == "context":
                ir = block["instructions"][0]
                for index in ir.get("metadata", {}).get("optional_context_inputs", []):
                    optional.update(interpreter.context_locations(ir, index))
    for location in sorted(locations, key=lambda loc: (loc.kind, loc.name)):
        # An explicitly supplied full seed state is authoritative, including absence.
        if supplied is not None or location in state:
            continue
        at = static_key("optional entry", location.kind, location.name) if location in optional else None
        data = registry.register_source(static_key("initial", location.kind, location.name),
                                        acquired_from=f"{location.kind}:{location.name}", at=at)
        state[location] = frozenset([data.id])
    known = {item["data"]["id"] for item in registry.to_dict()["records"]}
    for ids in state.values():
        if not ids <= known:
            raise ValueError("initial state references unknown Data")
    return FlowState.from_mapping(state)


def propagate(cfg, annotation, *, initial_registry=None, initial_state=None,
              schedule="fifo", max_variants=100000):
    """Compute static may-records. Invalid inputs raise; solve limitations are results.

    No online clients are imported. Source Data is cloned and never mutated.
    ``complete`` means convergence within this domain, not semantic correctness.
    """
    if schedule not in {"fifo", "lifo"}:
        raise ValueError("schedule must be fifo or lifo")
    if type(max_variants) is not int or max_variants < 1:
        raise ValueError("max_variants must be a positive integer")
    if isinstance(cfg, ControlFlowGraph):
        cfg.validate_integrity()
        cfg = json.loads(cfg.to_json())
    else:
        graph = ControlFlowGraph.model_validate(cfg)
        graph.validate_integrity()
        cfg = json.loads(graph.to_json())
    annotation = AnnotationPayload.model_validate(plain(annotation))
    validate_specs(cfg, annotation)
    payload = annotation.model_dump(mode="json")
    registry = (DataRegistry.from_dict(initial_registry.to_dict()) if initial_registry is not None
                else DataRegistry("propagation:" + forward_identity(cfg, payload)))
    if initial_state is not None:
        initial_state = FlowState.model_validate(plain(initial_state))
    roots, reachable, predecessors, successors = _graph(cfg)
    loop_scopes = {}
    for component in _scc(reachable, successors):
        if len(component) > 1 or any(node in successors[node] for node in component):
            scope = "loop:" + canonical_sha256(sorted(component))
            loop_scopes.update({ir["id"]: scope for node in component for ir in cfg["blocks"][node]["instructions"]})
    correlated = any(op.op in {"merge", "member", "branch", "append"} or getattr(op, "receiver", None) is not None
        for spec in annotation.ir_semantics.values() for _, _, event in iter_scoped_events(spec) for op in event.atomic_ops)
    guarded_cases = any(event.case and event.case.guard for spec in annotation.ir_semantics.values()
                        for _, _, event in iter_scoped_events(spec))
    optional_arguments = any(ir.get("metadata", {}).get("optional_context_inputs")
                             for block in cfg["blocks"].values() for ir in block["instructions"])
    if loop_scopes or correlated or guarded_cases or optional_arguments:
        from skillflow.propagation.forward.loop_domain import LoopFactRegistry
        registry = LoopFactRegistry(registry, loop_scopes)
        registry.max_facts = max_variants
    registry.enable_computation()
    interpreter = TransferInterpreter(cfg, payload, registry, max_variants=max_variants,
                                      typed_specs=annotation.ir_semantics)
    seed = _seed_state(cfg, annotation, interpreter, registry, initial_state)
    initial = mapping(seed)
    if initial_state is not None:
        # A possible alias is not transitive. Expand caller facts once, just
        # as writes update all possible destinations once. Keep the raw seed.
        initial = {loc: values for loc in initial.keys() | interpreter.initial_locations()
                   if (values := interpreter.read_location(loc, initial))}
    initial_data = registry.to_dict()
    # An unseen predecessor contributes the universal set until its first
    # path arrives. Revisit only successors of a changing dominator set.
    dominators = {node: {node} for node in roots}
    work = deque(roots)
    while work:
        for node in successors[work.popleft()] - roots:
            prior = set.intersection(*(dominators[p] for p in predecessors[node] if p in dominators))
            prior.add(node)
            if prior != dominators.get(node):
                dominators[node] = prior
                work.append(node)
    if hasattr(registry, "regions"):
        regions = {}
        for source in reachable:
            for header in successors[source]:
                if header not in dominators[source]:
                    continue
                nodes, pending = {header, source}, ([] if source == header else [source])
                while pending:
                    node = pending.pop()
                    for prior in predecessors[node]:
                        if prior not in nodes:
                            nodes.add(prior)
                            pending.append(prior)
                regions.setdefault(header, set()).update(nodes)
        for block in reachable:
            owners = [(len(nodes), header) for header, nodes in regions.items() if block in nodes]
            if owners:
                owner = min(owners)[1]
                registry.regions.update({ir["id"]: owner for ir in cfg["blocks"][block]["instructions"]})
        registry.region_blocks = regions
        registry.dominators = dominators
        registry.ir_blocks = {ir["id"]: block for block, value in cfg["blocks"].items() for ir in value["instructions"]}
        registry.ir_orders = {ir["id"]: index for value in cfg["blocks"].values() for index, ir in enumerate(value["instructions"])}
    interpreter.prepare_member_metadata()
    from skillflow.propagation.forward.liveness import calculate_liveness
    initializers = initial_state_sources(cfg)
    live = calculate_liveness(cfg, annotation, interpreter, successors, initializers=initializers)
    return _solve_relations(cfg, annotation, interpreter, registry, initial_data, seed,
                            roots, predecessors, successors, dominators, live,
                            initial=initial, initializers=initializers, schedule=schedule, max_variants=max_variants)


def _row_key(state):
    return _Snapshots().key(state)


def _factor_rows(rows, registry, evidence_only):
    """Factor one varying value at a time. Never take a product of two columns."""
    rows = list(rows)
    if len(rows) < 2:
        return rows
    # A write-only address contributes before/after evidence, never an input
    # to execution. The public change already uses precisely this union.
    if evidence_only:
        observed = {}
        for row in rows:
            key = (frozenset((k, v) for k, v in row.items() if k not in evidence_only), row_failure_key(row))
            if key not in observed:
                observed[key] = row.with_state(row)
            else:
                for k in evidence_only & row.keys():
                    observed[key][k] = observed[key].get(k, frozenset()) | row[k]
        rows = list(observed.values())
    if len(rows) < 2 or not hasattr(registry, "bindings"):
        return rows
    # A set of mutually exclusive alternatives remains correlated even when
    # an operation uses the return value twice: the ordinary tuple join checks
    # the same bindings. Untagged branch values stay in separate rows.
    common = set.intersection(*(set(r) for r in rows))
    for slot in sorted((k for k in common if k.kind == "result"), key=lambda k: k.name):
        if all(row[slot] == rows[0][slot] for row in rows):
            continue
        groups = {}
        others = []
        for row in rows:
            key = (frozenset((k, v) for k, v in row.items() if k != slot and k not in evidence_only), row_failure_key(row))
            prev = groups.get(key)
            if prev is None:
                groups[key] = row.with_state(row)
            elif all(not compatible_bindings(registry.bindings(a), registry.bindings(b))
                     for a in prev[slot] for b in row[slot] if a != b):
                for k in (evidence_only & row.keys()) | {slot}:
                    prev[k] = prev.get(k, frozenset()) | row[k]
            else:
                others.append(row)
        rows = [*groups.values(), *others]
    return rows


def _loses_support(previous, lost, rows):
    """Each old tuple needs a single covering row with the same control.
    Independent unions per column would invent cross-branch combinations.
    """
    for key in lost:
        old = previous[key]
        if not any(key[1:] == other[1:] and old.keys() == row.keys()
                   and all(ids <= row[loc] for loc, ids in old.items())
                   for other, row in rows.items()):
            return True
    return False


def _solve_relations(cfg, annotation, interpreter, registry, initial_data, seed,
                     roots, predecessors, successors, dominators, live, *,
                     initial, initializers, schedule, max_variants):
    """Solve current edge relations using read-dependent partition work items.

    Facts are shared by static identity; execution rows retain tuple relations.
    A partition owns only its current records and outgoing contribution. Replacing
    that contribution also retracts obsolete routes, without deleting Data history.
    """
    instructions = {ir["id"]: ir for b in cfg["blocks"].values() for ir in b["instructions"]}
    unmodeled = unmodeled_ids(annotation)
    snapshot = _Snapshots()
    transfers = Transfers(interpreter)
    inputs, outcomes, subscriptions = {}, {}, {}
    frames = {}
    block_parts, readers = defaultdict(set), defaultdict(set)
    edge_out = {}
    starts_after = defaultdict(set)
    for entry, source in initializers.items():
        starts_after[source].add(entry)
    queue, queued = [], set()
    sequence = count(step=1 if schedule == "fifo" else -1)
    pending = defaultdict(dict)
    republish = set()
    refresh_queue = {}
    # Only cyclic components need to discard self-supported old rows when a
    # contribution shrinks, including an internal gate. This is reconstruction;
    # immutable Data and the finite family history remain untouched.
    # Finish predecessor components before evaluating their joins. Initializer
    # order affects scheduling only, never the CFG or the entry snapshots.
    components = _scc(set(cfg["blocks"]), {b: targets | starts_after[b] for b, targets in successors.items()})
    rank = _loop_order(components, successors, getattr(registry, "region_blocks", {}))
    cyclic_components = {min(component): frozenset(component)
        for component in components
        if len(component) > 1 or any(block in successors[block] for block in component)}
    cyclic_owner = {block: owner for owner, component in cyclic_components.items() for block in component}
    rebuild_queue = {}
    fault_evidence = {}
    control_joins = reconvergences(successors)
    stats = dict(block_evaluations=0, partition_evaluations=0, data_count=len(registry),
                 max_active_relation_rows=0, max_partition_rows=0,
                 max_edge_relation_rows=0, max_block_relation_rows=0,
                 block_relation_row_maxima={}, projected_locations_removed=0,
                 dependency_wakeups=0, edge_wakeups=0, removed_partitions=0,
                 scc_rebuilds=0, registry_changed_keys=0, block_evaluation_counts={})

    def project(state, keep):
        value = (state if isinstance(state, FailureRow) else FailureRow(state)).project(keep)
        stats["projected_locations_removed"] += len(state) - len(value)
        return value

    def schedule_block(block):
        if block not in queued:
            queued.add(block)
            heappush(queue, (rank[block], next(sequence), block))

    def enqueue(part, reason):
        block = part[0]
        if part in inputs and part not in pending[block]:
            pending[block][part] = None
            schedule_block(block)
            stats[reason] += 1

    def detach(part):
        for key in subscriptions.pop(part, {}):
            readers[key].discard(part)
            if not readers[key]:
                del readers[key]

    def remove(part):
        frames.pop(part, None)
        inputs.pop(part)
        outcomes.pop(part, None)
        pending[part[0]].pop(part, None)
        detach(part)
        stats["removed_partitions"] += 1

    def offer(block, predecessor, key, row):
        # Factor only storage this block cannot inspect or change. Keep each
        # *tuple* of versions, never an independent choice for each address.
        idle = live.passthrough[block] & row.keys() if block in cyclic_owner else ()
        if idle:
            idle = tuple(sorted(idle, key=lambda loc: loc.name))
            key = (*snapshot.key(row, idle), idle)
        part = (block, predecessor if interpreter.merges[block] else None,
                predecessor is not None and block in dominators[predecessor], key)
        if idle:
            frame = tuple(snapshot.cell((k, row[k]))[1] for k in idle)
            group = frames.setdefault(part, set())
            if frame in group:
                return part
            if group:
                # Entry and exit evidence includes all versions seen. None
                # of these cells is an operand or an observable write here.
                prior = inputs[part]
                row = row.with_state({**row, **{k: prior[k] if row[k] <= prior[k] else prior[k] | row[k] for k in idle}})
            group.add(frame)
            if part in inputs:
                inputs[part] = row
                enqueue(part, "edge_wakeups")
        if part not in inputs:
            inputs[part] = row
            block_parts[block].add(part)
            enqueue(part, "edge_wakeups")
        return part

    def refresh(block):
        # Replacement is atomic at a block. Keep the previous outgoing
        # contribution until all newly admitted inputs have been evaluated.
        for item in block_parts[block]:
            frames.pop(item, None)
        keep = set()
        for predecessor in sorted(predecessors[block]):
            incoming = edge_out.get((predecessor, block), {})
            values = (incoming[k] for k in sorted(incoming))
            if block not in cyclic_owner:
                values = _factor_rows(values, registry, live.evidence_only[block])
            for row in values:
                keep.add(offer(block, predecessor, snapshot.key(row), row))
        if block in roots:
            row = project(initial, live.block_in[block])
            keep.add(offer(block, None, snapshot.key(row), row))
            for key, cold in edge_out.get((initializers.get(block), block), {}).items():
                keep.add(offer(block, None, key, cold))
        removed = block_parts[block] - keep
        if removed:
            for part in removed:
                remove(part)
            block_parts[block] = keep
            republish.add(block)
            schedule_block(block)

    def send(source, target, rows, replace):
        edge = (source, target)
        previous = edge_out.get(edge, {})
        lost = previous.keys() - rows.keys() if replace else ()
        added = {k: row for k, row in rows.items() if k not in previous}
        if not lost and not added:
            return
        if lost:
            combined = rows
        else:
            previous.update(added)
            combined = previous
        if len(combined) > max_variants:
            raise PropagationLimitError("incoming state relation exceeds configured resource budget")
        stats["max_edge_relation_rows"] = max(stats["max_edge_relation_rows"], len(combined))
        edge_out[edge] = combined
        owner = cyclic_owner.get(target)
        if owner is not None and lost and _loses_support(previous, lost, combined):
            rebuild_queue[owner] = None
        elif lost or owner is None or source in starts_after and target in starts_after[source]:
            refresh_queue[target] = None
        else:
            for key, row in added.items():
                offer(target, source, key, row)

    def rebuild_component(owner):
        component = cyclic_components[owner]
        stats["scc_rebuilds"] += 1
        for block in sorted(component):
            for part in block_parts[block]:
                remove(part)
            block_parts[block].clear()
            republish.discard(block)
            for target in sorted(successors[block] | starts_after[block]):
                if target in component:
                    edge_out.pop((block, target), None)
                else:
                    send(block, target, {}, True)
            refresh_queue[block] = None

    def publish(block, batch, replace):
        combined = defaultdict(dict)
        for part in block_parts[block] if replace else batch:
            for target, rows in outcomes.get(part, {}).get("outgoing", {}).items():
                if len(frames.get(part, ())) <= 1:
                    combined[target].update(rows)
                    continue
                # Restore the exact co-occurring storage versions on exit.
                for row in rows.values():
                    for frame in frames[part]:
                        exact = row.with_state({**row, **{b.location: b.data_ids for b in frame if b.location in row}})
                        combined[target][snapshot.key(exact)] = exact
        for target in sorted(successors[block] | starts_after[block]):
            send(block, target, combined[target], replace)

    def evaluate(part):
        block, predecessor, backedge, _ = part
        row = inputs[part]
        # A partition keeps the current contributions. Joining them here
        # would copy all immutable bindings on every intermediate update.
        current = {"records": defaultdict(list), "outgoing": defaultdict(dict), "failed": {},
                   "attempted": set(), "unmodeled": set(), "diagnostics": [],
                   "errors": set(), "blocked": defaultdict(set)}
        with registry.observe_reads() as observed:
            try:
                interpreter.current_block = block
                instructions = cfg["blocks"][block]["instructions"]
                dispatch = instructions[-1].get("metadata", {}).get("outcome_dispatch") if instructions else None
                paths = deque([(0, row, FailureRow(row, unavailable=row.unavailable,
                    controls={cause: join for cause, join in row.controls.items() if join != block}),
                    set(successors[block]), [], None)])
                while paths:
                    start, incoming, state, allowed, decisions, selected_route = paths.popleft()
                    # Only merge uses predecessor snapshots. Its selected row is
                    # authoritative; no joined sibling row may replace it.
                    interpreter.predecessor_states = ({predecessor: incoming}
                                                       if predecessor is not None else {})
                    interpreter.active_predecessor = predecessor
                    interpreter.loop_backedge_available = backedge
                    complete = True
                    for index in range(start, len(instructions)):
                        ir = instructions[index]
                        identity = ir["id"]
                        current["attempted"].add(identity)
                        if identity in unmodeled:
                            current["unmodeled"].add(identity)
                            complete = False
                            break
                        evaluated = False
                        attempt_diagnostics = None
                        try:
                            if dispatch is not None and index == len(instructions) - 1 and selected_route is None:
                                raise PendingValue(f"{identity}: its protected producer has no established outcome")
                            state = project(state, live.before[identity])
                            spec = annotation.ir_semantics[identity]
                            reads, writes, clears, evidence_reads, controls = dependencies(
                                ir, spec, interpreter, block, predecessor, state)
                            causes = set(state.controls) | set().union(
                                *(state.unavailable.get(loc, ()) for loc in reads))
                            if causes:
                                current["blocked"][identity].update(causes)
                                poison(state, writes, causes)
                                if controls:
                                    for cause in causes:
                                        state.controls.setdefault(cause, control_joins[block])
                                state = project(state, live.after[identity])
                                continue
                            # Old state is evidence even when a definite overwrite
                            # does not consume it. Keep that limitation local while
                            # allowing the new independently known value onward.
                            evidence_causes = set().union(*(state.unavailable.get(loc, ()) for loc in evidence_reads))
                            entry = snapshot.atoms(state)
                            with registry._transaction():
                                evaluated = True
                                try:
                                    if block in cyclic_owner:
                                        record, after, branches, attempt_diagnostics = transfers.evaluate(
                                            ir, spec, snapshot, state, reads | writes | evidence_reads)
                                    else:
                                        record = interpreter.evaluate(ir, spec, snapshot(state))
                                        after, branches = mapping(record.exit_state), interpreter.outcome_states
                                except (PendingValue, OperationExecutionError, PropagationLimitError):
                                    attempt_diagnostics = interpreter.last_diagnostics
                                    for diagnostic in attempt_diagnostics:
                                        if diagnostic["code"] == "missing_part":
                                            diagnostic["observed_data"] = plain(registry.get(diagnostic["data_id"]))
                                    raise
                            if evidence_causes:
                                current["blocked"][identity].update(evidence_causes)
                            state = state.with_state(after)
                            for loc in clears:
                                state.unavailable.pop(loc, None)
                            state = project(state, live.after[identity])
                            if selected_route is not None and index == len(instructions) - 1:
                                record = record.model_copy(update={"outcome_routes": [selected_route]})
                                allowed &= {selected_route.target}
                            current["records"][identity].append((record, entry, snapshot.atoms(state)))
                            for event_index, event in enumerate(record.events):
                                if hasattr(event, "atomic_ops"):
                                    for op_index, op in enumerate(event.atomic_ops):
                                        if op.op == "branch" and not op.skipped_case_inputs:
                                            allowed &= set(op.branch_targets)
                                            decisions.append((ir, annotation.ir_semantics[identity], record,
                                                              event_index, op_index, op))
                            if record.outcomes:
                                # Only the public record is joined. The next IR
                                # runs with the full memory of one outcome.
                                next_rows = {}
                                cases = {case.case_id: (case.disposition, binding.return_index)
                                         for binding in spec.outcome_bindings for case in binding.cases}
                                for exit_row, trace in branches:
                                    row = project(state.with_state(exit_row), live.after[identity])
                                    disposition, index_out = cases[trace.case_id]
                                    route = None
                                    if dispatch is not None and dispatch["producer"] == identity:
                                        target = dispatch["on_" + disposition]
                                        route = OutcomeRouteRecord(group=trace.group, case_id=trace.case_id, target=target)
                                    # A normal return is a single value slot. Retain its
                                    # version set just like an ordinary result when all
                                    # other live values and this outcome agree. The public
                                    # record still contains each individual alternative.
                                    if disposition == "return" and index_out is not None and trace.values:
                                        slot = FlowLocation(kind="result", name=ir["outputs"][index_out]["identifier"])
                                        if slot in row and hasattr(registry, "bindings") and all(registry.bindings(v) for v in trace.values):
                                            ids = row.pop(slot)
                                            key = (snapshot.key(row), trace.case_id, slot)
                                            previous = next_rows.get(key)
                                            row[slot] = ids | previous[0][slot] if previous else ids
                                        else:
                                            key = (snapshot.key(row), trace.case_id)
                                    else:
                                        key = (snapshot.key(row), trace.case_id if route is not None else None)
                                    next_rows[key] = row, route
                                if len(paths) + len(next_rows) > max_variants:
                                    raise PropagationLimitError("outcome state relation exceeds configured resource budget")
                                for row, route in next_rows.values():
                                    paths.append((index + 1, incoming, row, set(allowed), list(decisions), route))
                                complete = False
                                break
                        except OperationExecutionError as error:
                            diagnostic = error.diagnostic
                            cause = canonical_sha256(diagnostic)
                            fault_evidence[cause] = diagnostic
                            current["errors"].add(cause)
                            current["blocked"][identity].add(cause)
                            poison(state, writes, {cause})
                            if controls:
                                state.controls[cause] = control_joins[block]
                            state = project(state, live.after[identity])
                        except PendingValue as error:
                            current["failed"][identity] = str(error)
                            complete = False
                            break
                        finally:
                            if evaluated:
                                current["diagnostics"].extend(interpreter.last_diagnostics
                                    if attempt_diagnostics is None else attempt_diagnostics)
                    if complete:
                        if not state.controls and (dispatch is None or dispatch["on_return"] in allowed):
                            for root in starts_after[block]:
                                shared = live.shared_at_entry[root]
                                cold = project(state, shared)
                                cold.update(project(initial, live.block_in[root] - shared))
                                current["outgoing"][root][snapshot.key(cold)] = cold
                        for target, guarded in _guarded_outgoing(state, allowed, decisions, registry, max_variants,
                                                                interpreter.comparisons):
                            projected = project(state.with_state(guarded), live.edge_in[block, target])
                            current["outgoing"][target][snapshot.key(projected)] = projected
            finally:
                outcomes[part] = current
                detach(part)
                subscriptions[part] = dict(observed)
                for key in observed:
                    readers[key].add(part)
                stats["partition_evaluations"] += 1
                stats["block_evaluations"] += 1
                counts = stats["block_evaluation_counts"]
                counts[block] = counts.get(block, 0) + 1

    def solve_block(block):
        batch = pending.pop(block, {})
        replace = block in republish
        republish.discard(block)
        size = len(block_parts[block])
        stats["max_active_relation_rows"] = max(stats["max_active_relation_rows"], len(inputs))
        stats["max_block_relation_rows"] = max(stats["max_block_relation_rows"], size)
        stats["max_partition_rows"] = max(stats["max_partition_rows"], int(size > 0))
        maxima = stats["block_relation_row_maxima"]
        maxima[block] = max(maxima.get(block, 0), size)
        for part in batch:
            prior = outcomes.get(part)
            evaluate(part)
            if prior and not replace:
                current = outcomes[part]["outgoing"]
                replace = any(rows.keys() - current.get(target, {}).keys()
                              for target, rows in prior["outgoing"].items())
        # One read invalidation and publication pass per batch, including
        # changes to descriptors observed earlier in this very batch.
        changed = registry.take_changes()
        stats["registry_changed_keys"] += len(changed)
        for key in changed:
            for consumer in tuple(readers.get(key, ())):
                if subscriptions[consumer][key] != registry.key_version(key):
                    enqueue(consumer, "dependency_wakeups")
        publish(block, batch, replace)

    registry.take_changes()
    status, diagnostics = "complete", []
    coverage = {ir_id: "not_reached" for ir_id in instructions}
    refresh_queue.update(dict.fromkeys(sorted(roots)))
    try:
        while queue or refresh_queue or rebuild_queue:
            while rebuild_queue:
                owner, _ = rebuild_queue.popitem()
                rebuild_component(owner)
            while refresh_queue:
                block, _ = refresh_queue.popitem()
                refresh(block)
            if queue:
                _, _, block = heappop(queue)
                queued.remove(block)
                solve_block(block)
    except PropagationLimitError as error:
        status = "resource_limit"
        diagnostics.append({"code": "resource_limit", "reason": str(error)})
    transfers.known.clear()
    # No subsequent transfer needs the worklist's private execution states.
    inputs.clear()
    frames.clear()
    edge_out.clear()
    subscriptions.clear()
    readers.clear()
    candidates, failures, stopped = defaultdict(list), {}, set()
    error_scopes = defaultdict(set)
    # Preserve stable alternative order without holding rendered keys for the whole graph.
    ordered = (part for block in sorted(block_parts) for part in sorted(block_parts[block], key=repr))
    for part in ordered:
        item = outcomes.pop(part, None)
        if item is None:  # A resource stop may have left queued rows unevaluated.
            continue
        for ir in item["attempted"]:
            coverage[ir] = "not_solved"
        for ir, records in item["records"].items():
            candidates[ir].extend(records)
        failures.update(item["failed"])
        stopped.update(item["unmodeled"])
        for cause in item["errors"]:
            error_scopes[cause].add(fault_evidence[cause]["instruction_id"])
        for ir, causes in item["blocked"].items():
            for cause in causes:
                error_scopes[cause].add(ir)
        diagnostics.extend(item["diagnostics"])
    for ir, variants in candidates.items():
        placeholder = any(record.used_placeholder() for record, _, _ in variants)
        coverage[ir] = "processed_with_placeholder" if placeholder else "processed"
    for cause, affected in sorted(error_scopes.items()):
        diagnostic = fault_evidence[cause]
        diagnostics.append({**diagnostic, "affected_instruction_ids": sorted(affected)})
        for ir in affected - candidates.keys():
            coverage[ir] = ("execution_error" if ir == diagnostic["instruction_id"] else "blocked")
    for ir, error in sorted(failures.items()):
        code = "unresolved_path" if ir in candidates else "unresolved_binding"
        if ir not in candidates:
            coverage[ir] = "unresolved_binding"
        diagnostics.append({"code": code, "instruction_id": ir,
            "reason": "A predecessor path could not resolve its inputs: " + error})
    for ir in sorted(stopped):
        coverage[ir] = "unmodeled"
        diagnostics.append({"code": "unmodeled_processing", "instruction_id": ir,
            "reason": "Explicitly unmodeled processing stops this block before evaluation and OUT publication; prior records remain available."})
    for source in stopped | failures.keys():
        for ir in reachable_instructions(cfg, source):
            if coverage[ir] in {"not_reached", "not_solved"}:
                coverage[ir] = "blocked"
    if status == "complete" and (failures or stopped or error_scopes or "processed_with_placeholder" in coverage.values() or any(
            item["code"] == "unresolved_path" for item in diagnostics)):
        status = "incomplete"
    stats["compatible_candidates"] = getattr(interpreter, "compatible_candidates", 0)
    stats["transfer_hits"], stats["transfer_misses"] = transfers.hits, transfers.misses
    return _finish(cfg, interpreter.annotation, registry, initial_data, seed, candidates, coverage,
                   status, diagnostics, stats, set().union(*error_scopes.values()) | failures.keys())


def _finish(cfg, annotation, registry, initial_data, seed, candidates, coverage,
            status, diagnostics, stats, uncertain):
    # Absence of a worklist visit is not a path exclusion proof. Recompute
    # admitted paths from the actual successful guard records, even on abort.
    from skillflow.propagation.forward.loop_guards import admitted_instructions
    uncertain.update(item["instruction_id"] for item in diagnostics if item["code"] == "unresolved_path")
    joined = {ir: _join_ir_records(values) for ir, values in candidates.items()}
    admitted = admitted_instructions(cfg, annotation,
        {ir: record for ir, record in joined.items() if ir not in uncertain}, registry)
    for ir, state in coverage.items():
        # A failure may have marked all static descendants blocked. A
        # successful guard can still rule out a descendant on every path.
        if state in {"not_reached", "blocked"} and ir not in admitted:
            coverage[ir] = "infeasible"
        elif state == "not_reached":
            coverage[ir] = "not_solved"
    stats["description_revision"] = registry.revision
    if hasattr(registry, "seal"):
        stats["loop_families"] = len(registry.facts)
        stats["loop_relation_facts"] = sum(len(item["variants"]) for item in registry.facts.values())
        registry = registry.seal()
    # Bind the final registry once, after any loop families have been sealed.
    records = PropagationRecords.from_computation(cfg, annotation, registry,
        profile_schema_version=PROFILE_VERSION, annotation_cfg_sha256=canonical_graph_sha256(cfg),
        initial_data=initial_data, initial_state=seed)
    for ir, record in sorted(joined.items()):
        records.put_computed(ir, record)
    stats["data_count"] = len(registry)
    stats["record_count"] = len(records)
    records.check_references()
    return PropagationResult(status, registry, records, coverage, diagnostics, stats,
                             initial_data, seed.model_dump(mode="json"))

"""Deterministic abstract operations, never execution of Skill code or opcodes."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from itertools import product
import json

from skillflow.propagation.data import DataPart
from skillflow.propagation.data import DataRegistry
from skillflow.propagation.data import DataConflictError
from skillflow.propagation.data import Dependency
from skillflow.propagation.data import FieldUpdatesContent
from skillflow.propagation.data import KnownPartsContent
from skillflow.propagation.data import LiteralContent
from skillflow.propagation.data import OpaqueContent
from skillflow.propagation.data import Origin
from skillflow.propagation.data import WholeExceptContent
from skillflow.propagation.data import SubsetViewContent
from skillflow.propagation.data import MappedCollectionContent, MappedMember
from skillflow.propagation.data import SelectionContent, AccumulatedCollectionContent, LoopSummaryContent
from skillflow.propagation.data.registry import DataReferenceError
from skillflow.propagation.data.registry import DataDomainError
from skillflow.common.llm.recording import canonical_sha256
from skillflow.propagation.forward.selectors import (
    compatible_bindings, consistent_bindings, scalar_projection,
)
from skillflow.propagation.facts.models import AtomicOpRecord
from skillflow.propagation.facts.models import EffectEvent
from skillflow.propagation.facts.models import FlowLocation
from skillflow.propagation.facts.models import FlowState
from skillflow.propagation.facts.models import IRFlowRecord
from skillflow.propagation.facts.models import CaseOutcomeRecord
from skillflow.propagation.facts.models import StateChange
from skillflow.propagation.facts.models import ForEachRecord
from skillflow.propagation.facts.models import ForEachInstance
from skillflow.propagation.facts.models import BuildMemberRecord
from skillflow.propagation.facts.models import OperationAlternative
from skillflow.processing.units.operations import IRSemantics
from skillflow.processing.units.selectors import guard_operand
from skillflow.processing.compiler.order import value_refs
from skillflow.processing.units.operations import iter_effect_events
from skillflow.processing.units.operations import iter_scoped_events
from skillflow.propagation.forward.conditions import guard_truths, ConditionDomainError
from skillflow.propagation.forward.expressions import compute_with_guard
from skillflow.processing.units.expressions import operation_expressions
from skillflow.processing.units.uses import active_value_uses
from skillflow.propagation.forward.execution_errors import OperandDomainError, OperationExecutionError
from skillflow.processing.units.locations import address_is_unknown, locations_may_alias

class PendingValue(ValueError):
    """No current candidate, not an unknown external source or an empty value."""


class UnsupportedLoopDomain(PendingValue):
    """A typed loop operand cannot be represented; only this path is cut."""


class PropagationLimitError(RuntimeError):
    """Explicit resource failure, never a successful truncated solution."""


def plain(value):
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


def mapping(state: FlowState) -> dict[FlowLocation, frozenset[str]]:
    return {b.location: b.data_ids for b in state.bindings}


def join_versions(bindings):
    """Accumulate each location once, then freeze its versions for publication."""
    joined = defaultdict(set)
    for location, ids in bindings:
        joined[location].update(ids)
    return {loc: frozenset(ids) for loc, ids in joined.items() if ids}


def join_states(states):
    return join_versions(pair for state in states for pair in state.items())


def static_key(*parts):
    return "transfer:" + json.dumps(parts, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def forward_identity(cfg, annotation):
    """Keep version IDs stable when only the business obligations change."""
    rules = {k: v for k, v in annotation.items() if k not in {"task_ref", "realizations", "demands"}}
    return canonical_sha256({"cfg": cfg, "annotation": rules})


class TransferInterpreter:
    def __init__(self, cfg, annotation, registry: DataRegistry, *, max_variants=100000, typed_specs=None):
        self.cfg = cfg
        self.annotation = annotation
        self.registry = registry
        self.max_variants = max_variants
        self.compatible_candidates = 0
        self._last_diagnostics = []
        self._step_diagnostics = []
        self._request_pairs = {}
        self.predecessor_states = {}
        self.current_block = None
        self.active_predecessor = None
        self.loop_backedge_available = False
        self.case_contexts = None
        self.case_operand = None
        self.receiver_uses = Counter()
        self.paired = set()
        self.inspected = set()
        self.merges = Counter()
        self.row_filters = []
        # The solver supplies its already validated specifications. Direct
        # interpreter callers cross this boundary once, never once per value.
        self.specs = (dict(typed_specs) if typed_specs is not None else {
            identity: spec if isinstance(spec, IRSemantics) else IRSemantics.model_validate(spec)
            for identity, spec in annotation["ir_semantics"].items()
        })
        self.expressions = operation_expressions(annotation)
        self.comparisons = {}
        # A caller may intentionally reuse a registry namespace across runs.
        # Different frozen rules must still never refine an older result ID.
        self.rule_identity = forward_identity(cfg, annotation)
        self.locations = {
            name: FlowLocation(kind=loc["kind"], name=loc["name"])
            for name, loc in annotation["locations"].items()
        }
        self.address_policies = {
            self.locations[name]: loc for name, loc in annotation["locations"].items()
        }
        # Implicit context-key slots are identified locations too. A genuinely
        # unknown runtime address must retain them in its conservative domain.
        for block in cfg["blocks"].values():
            for ir in block["instructions"]:
                for operand in ir.get("inputs", []):
                    if operand["type"] == "context_key":
                        location = FlowLocation(kind="runtime_context", name=operand["identifier"])
                        self.address_policies.setdefault(location, {
                            "kind": location.kind, "name": location.name, "address_kind": "identified"})
        self.operand_locations = {}
        for name, loc in annotation["locations"].items():
            for ref in loc["operand_refs"]:
                key = (ref["instruction_id"], ref["side"], ref["index"])
                self.operand_locations.setdefault(key, set()).add(self.locations[name])

    def prepare_member_metadata(self):
        """Prepare the finite member inventory before descriptor reads begin.

        Region/dominator metadata is assigned by the solver first. Operations
        never change this inventory during a worklist pass, so a new member
        fact cannot silently introduce a previously unobserved control source.
        """
        registry = self.registry
        if not hasattr(registry, "member_sources"):
            return
        scopes, sources = {}, {}
        self.receiver_uses.clear()
        self.paired.clear()
        self.inspected.clear()
        copies = {}
        self.merges.clear()
        for block_id, block in self.cfg["blocks"].items():
            for ir in block["instructions"]:
                spec = self.specs.get(ir["id"])
                if spec is None:
                    continue
                for binding in spec.output_bindings:
                    ref = binding.value
                    if ref.kind == "input" and ir["inputs"][ref.index]["type"] == "result":
                        copies[ir["outputs"][binding.output_index]["identifier"]] = ir["inputs"][ref.index]["identifier"]
                if ir.get("opcode") == "return":
                    self.inspected.update(v["identifier"] for v in ir.get("inputs", ()) if v["type"] == "result")
                for event_index, body_index, event in iter_scoped_events(spec):
                    for op_index, operation in enumerate(event.atomic_ops):
                        ref = getattr(operation, "receiver", None)
                        if ref and ref.kind == "input":
                            operand = ir["inputs"][ref.index]
                            if operand["type"] == "result":
                                self.receiver_uses[operand["identifier"]] += 1
                        if operation.op == "merge":
                            self.merges[block_id] += 1
                        paired = operation.op in {"select_part", "deliver", "write"}
                        position = ir["id"], event_index, body_index, op_index
                        if paired or operation.op in {"branch", "member"} or position in self.expressions:
                            uses = self.paired if paired else self.inspected
                            for use in active_value_uses(operation, ir):
                                if use.value.kind == "input":
                                    operand = ir["inputs"][use.value.index]
                                    if operand["type"] == "result":
                                        uses.add(operand["identifier"])
                        if operation.op != "member":
                            continue
                        scope = static_key(self.rule_identity, ir["id"], event_index, op_index, "member")
                        scopes[scope] = registry.regions.get(ir["id"], ir["id"])
                        sources[scope] = {"ir": ir["id"], "local": operation.output, "results": [
                            ir["outputs"][binding.output_index]["identifier"] for binding in spec.output_bindings
                            if plain(binding.value) == {"kind": "local", "name": operation.output}]}
        # A direct copy does not hide a later use of the same version.
        self.paired.update(self.receiver_uses)
        for uses in (self.paired, self.inspected):
            pending = list(uses)
            while pending:
                source = copies.get(pending.pop())
                if source is not None and source not in uses:
                    uses.add(source)
                    pending.append(source)
        registry.member_scopes = scopes
        registry.member_sources = sources

    @property
    def last_diagnostics(self):
        """Detached diagnostics for the latest IR evaluation, never an iteration log."""
        return deepcopy(self._last_diagnostics)

    def aliases(self, location):
        policy = self.address_policies.get(location, {
            "kind": location.kind, "name": location.name, "address_kind": "identified"})
        return sorted({location, *(
            loc for loc, other in self.address_policies.items()
            if locations_may_alias(policy, other)
        )}, key=lambda loc: (loc.kind, loc.name))

    def is_unknown_address(self, location):
        policy = self.address_policies.get(location, {
            "kind": location.kind, "name": location.name, "address_kind": "identified"})
        return address_is_unknown(policy)

    def read_location(self, location, state):
        """Resolve a caller-supplied snapshot once, before applying any writes."""
        return frozenset().union(*(state.get(loc, ()) for loc in self.aliases(location)))

    def context_locations(self, ir, index):
        """Resolve the same declared value locations for seeds, reads and cycles.

        A location anchor associates the operand's value, not a containing
        object's provenance. Container reads instead name the location directly.
        """
        operand = ir.get("inputs", [])[index]
        if operand["type"] != "context_key":
            return set()
        return set(self.operand_locations.get((ir["id"], "input", index), {
            FlowLocation(kind="runtime_context", name=operand["identifier"])
        }))

    def referenced_context_locations(self, ir, ref):
        ref = plain(ref)
        if ref["kind"] == "input":
            return self.context_locations(ir, ref["index"])
        if ref["kind"] == "alternatives":
            locations = set().union(*(self.referenced_context_locations(ir, child) for child in ref["items"]))
            if ref.get("guard"):
                locations.update(self.referenced_context_locations(ir, guard_operand(ref["guard"])))
            return locations
        return set()

    def omitted_argument(self, ir, index):
        """Use an absent member of this empty argument packet as the omission value.

        This internal result has no external source, unlike a supplied null.
        The existing missing-field selector can inspect it after forwarding.
        """
        key = ir["inputs"][index]["identifier"]
        site = ["omitted_argument", key]
        packet = self.literal({}, site)
        return self.registry.create_result(static_key(self.rule_identity, site),
            content=SelectionContent(base=packet, path=[key]), origin=Origin(at=str(site), inputs=[packet])).id

    def optional_snapshot(self, ir, index, ids):
        from skillflow.propagation.forward.selectors import (
            routed_identity, selector_binding, selector_outcomes,
        )
        if not ids:
            return frozenset([self.omitted_argument(ir, index)])
        if not hasattr(self.registry, "facts"):
            return ids
        # The unspecialized solver seed represents an unknown invocation.
        # Keep omission on its result alternatives only: the input location
        # must never report a missing marker as externally acquired data.
        implicit = {static_key("optional entry", loc.kind, loc.name) for loc in self.context_locations(ir, index)}
        omitted = None
        if any(self.registry.get(i).origin.at in implicit for i in ids):
            omitted = self.omitted_argument(ir, index)
            ids = ids | {omitted}
        selector = {"path": [], "tests": [{"kind": "missing"}]}
        presence = "argument-presence:" + canonical_sha256(ir["inputs"][index]["identifier"])
        versions = set()
        for identity in ids:
            absent = identity == omitted
            choices = selector_binding(self.registry, identity, selector, 0 if absent else 1)
            # A concrete supplied value needs no wrapper when it is already
            # known to be present. An opaque supplied value still excludes
            # omission, even though its content (including null) is unknown.
            if len(ids) == 1 and (absent or selector_outcomes(self.registry, identity, selector) == {1}):
                versions.add(identity)
                continue
            versions.add(routed_identity(self.registry, identity, {presence: str(int(not absent)), **choices}))
        return frozenset(versions)

    def initial_locations(self):
        """Only explicit reads/appends and actually used context values seed Data.

        Declaring an operand or a tool boundary alone never allocates content.
        """
        locations = set()
        from skillflow.processing.contracts.limitations import unmodeled_ids
        unmodeled = unmodeled_ids(self.annotation)
        for block in self.cfg["blocks"].values():
            for ir in block["instructions"]:
                if ir["id"] in unmodeled:
                    continue
                typed_spec = self.specs[ir["id"]]
                for event in typed_spec.events:
                    if getattr(event, "kind", None) == "for_each":
                        locations.update(self.referenced_context_locations(ir, event.collection))
                for event in iter_effect_events(typed_spec):
                    if event.case and event.case.guard:
                        locations.update(self.referenced_context_locations(ir, guard_operand(event.case.guard)))
                    for operation in event.atomic_ops:
                        op = plain(operation)
                        if op["op"] == "read":
                            locations.add(self.locations[op["location"]])
                        elif op["op"] == "write" and op["mode"] == "append":
                            locations.add(self.locations[op["target"]])
                        for use in active_value_uses(operation, ir):
                            locations.update(self.referenced_context_locations(ir, use.value))
                for binding in typed_spec.output_bindings:
                    locations.update(self.referenced_context_locations(ir, binding.value))
                for group in typed_spec.outcome_bindings:
                    for case in group.cases:
                        if case.value is not None:
                            locations.update(self.referenced_context_locations(ir, case.value))
        return locations

    def literal(self, value, position):
        return self.registry.create_result(
            static_key(self.rule_identity, "literal", position), content=LiteralContent(value=value),
            origin=Origin(at=str(position)),
        ).id

    def resolve(self, ref, ir, state, locals_, position):
        ref = plain(ref)
        if self.case_contexts is not None and ref == self.case_operand:
            return frozenset(identity for identity, _ in self.case_contexts)
        kind = ref["kind"]
        if kind == "literal":
            return frozenset([self.literal(ref["value"], position)])
        if kind == "local":
            return locals_.get(ref["name"], frozenset())
        if kind == "alternatives":
            if ref.get("guard"):
                guard = ref["guard"]
                _, contexts = self._case_choices(guard, ir, state, locals_, position,
                    project=all(item["kind"] == "literal" for item in ref["items"]))
                aliases = set()
                for i, item in enumerate(ref["items"]):
                    if item == guard_operand(guard):
                        for source, decision in contexts:
                            aliases.update(self._guarded_aliases([source], [(source, decision)], position))
                    else:
                        ids = self.resolve(item, ir, state, locals_, [position, i])
                        aliases.update(self._guarded_aliases(ids, contexts, position))
                return frozenset(aliases)
            return frozenset().union(*(self.resolve(item, ir, state, locals_, [position, i])
                                       for i, item in enumerate(ref["items"])))
        # IR operands denote entry values. A later shared-state read must be
        # an explicit read operation; re-resolving input(context_key) against
        # mutable stage state would silently change versions under one symbol.
        index = ref["index"]
        if self._entry_instruction != ir["id"]:
            raise ValueError("input references require the current IR entry snapshot")
        if index not in self._entry_inputs:
            operand = ir.get("inputs", [])[index]
            if operand["type"] == "literal":
                ids = frozenset([self.literal(operand.get("literal_value"), [ir["id"], "input", index])])
            elif operand["type"] == "result":
                ids = self._entry_state.get(FlowLocation(kind="result", name=operand["identifier"]), frozenset())
            elif operand["type"] == "external_resource":
                raise ValueError("resource identity is not a data payload; use an evidenced literal or read")
            else:
                ids = frozenset().union(*(self._entry_state.get(loc, ())
                                         for loc in self.context_locations(ir, index)))
                if index in ir.get("metadata", {}).get("optional_context_inputs", []):
                    ids = self.optional_snapshot(ir, index, ids)
                ids = self._use_aliases(ids, ir, self._entry_state, locals_, [ir["id"], "input-use", index])
            self._entry_inputs[index] = ids
        return self._entry_inputs[index]

    def _case_choices(self, guard, ir, state, locals_, position, *, project=False, bind=False):
        from skillflow.propagation.forward.selectors import (
            routed_identity, selector_binding, selector_outcomes,
        )
        subject = guard_operand(guard)
        selectors = self.resolve(subject, ir, state, locals_,
                                 [ir["id"], "selector", canonical_sha256(subject)] if subject["kind"] == "alternatives" else position)
        if not selectors:
            raise PendingValue(f"{position}: case selector input is unavailable")
        if project and len(selectors) == 1 and guard["path"] and hasattr(self.registry, "member_version"):
            # A constant selected by obj.x needs the tested member, not the
            # independent choices used to construct obj.y.
            leaves = self.registry.member_version(next(iter(selectors)), guard["path"])
            if leaves:
                selectors = leaves
                guard = {**guard, "path": []}
        # Field tests on a single value may choose different branches but
        # must agree on which version of the value was read. Loop families
        # already use the member/predecessor coordinates of the iteration.
        version = ("snapshot:" + canonical_sha256(sorted(selectors))
                   if len(selectors) > 1 and subject["kind"] in {"input", "local"}
                   and hasattr(self.registry, "facts") and not any(
                       self.registry.facts.get(i, {}).get("scope") in self.registry.scopes.values()
                       for i in selectors) else None)
        choices = []
        for source in sorted(selectors):
            if guard["outcome"] not in selector_outcomes(self.registry, source, guard):
                continue
            bindings = self.registry.bindings(source) if hasattr(self.registry, "bindings") else {}
            choice = selector_binding(self.registry, source, guard, guard["outcome"])
            if version:
                choice[version] = source
            if compatible_bindings(bindings, choice):
                if version and bind:
                    source = routed_identity(self.registry, source, {**bindings, version: source})
                choices.append((source, {**bindings, **choice}))
        return selectors, choices

    def _guarded_aliases(self, ids, choices, position):
        aliases = set()
        for identity in ids:
            fact = getattr(self.registry, "facts", {}).get(identity)
            for source, decision in choices:
                for context in self._contexts_for([identity, source], [decision]):
                    if (fact and fact["bindings"] == context and all(
                            source in v.inputs and v.content.form == "selection" and not v.content.path
                            for v in fact["variants"].values())):
                        aliases.add(identity)
                        continue
                    producer = self.registry.family_producer(identity) if hasattr(self.registry, "family_producer") else identity
                    aliases.add(self._result([position, "guarded-use", producer], [identity, source],
                        SelectionContent(base=identity, path=[]), relations=["derived", "possible"], bindings=context))
        return frozenset(aliases)

    def _use_aliases(self, identities, ir, state, locals_, position):
        """A stored value keeps its creation provenance in a current-use view.

        Creation member A does not prohibit using the same handle in member B.
        This view is not a new acquisition, copy of credentials, or cache model.
        """
        if not hasattr(self.registry, "facts"):
            return identities
        contexts = self._ambient_bindings(ir, state, locals_)
        values = set()
        for identity in identities:
            creation = self.registry.bindings(identity)
            if not creation:
                values.add(identity)
                continue
            for context in contexts:
                carried = self.registry.carried_bindings(identity)
                if not compatible_bindings({k: v for k, v in carried.items() if k.startswith("selector:")},
                                           {k: v for k, v in context.items() if k.startswith("selector:")}):
                    continue
                for key, value in context.items():
                    if key in carried and carried[key] != value:
                        carried["unresolved:" + key.removeprefix("incoming:")] = "multiple_generations"
                    else:
                        carried[key] = value
                values.add(self._result([position, "stored-use"], [identity], SelectionContent(base=identity, path=[]), bindings=carried))
        return frozenset(values)

    def _tuples(self, inputs):
        """Join compatible candidates before applying the relation budget.

        The slot order and repeated references remain intact. A raw Cartesian
        product is neither materialized nor charged before member/predecessor
        constraints remove impossible combinations.
        """
        groups = [frozenset(ids) for ids in inputs]
        if any(not group for group in groups):
            return iter(())
        identities = set().union(*groups) if groups else set()
        bindings = {identity: dict(self.registry.bindings(identity))
                    if hasattr(self.registry, "bindings") else {} for identity in identities}
        indexes = []
        for group in groups:
            axes = {}
            for identity in group:
                for axis, selector in bindings[identity].items():
                    axes.setdefault(axis, {}).setdefault(selector, set()).add(identity)
            indexes.append({axis: (group - set().union(*choices.values()), choices)
                            for axis, choices in axes.items()})
        order = sorted(range(len(groups)), key=lambda index: (len(groups[index]), index))
        selected, results = [None] * len(groups), []

        def compatible(index, context):
            allowed = groups[index]
            for axis, selector in context.items():
                if axis in indexes[index]:
                    unbound, choices = indexes[index][axis]
                    allowed = allowed & (unbound | choices.get(selector, set()))
                    if not allowed:
                        break
            return allowed

        def visit(depth, context):
            if depth == len(order):
                args = tuple(selected)
                choices = {identity: bindings[identity] for identity in args}
                for identity, bound in choices.items():
                    for axis in (key.removeprefix("unresolved:") for key in bound if key.startswith("unresolved:")):
                        # Check only complete compatible tuples: an impossible
                        # later operand must not turn a discarded prefix into
                        # a spurious unsupported-correlation diagnostic.
                        if any(other != identity and ("incoming:" + axis in values or "unresolved:" + axis in values)
                               for other, values in choices.items()):
                            raise UnsupportedLoopDomain("Unresolved carried-value correlation across multiple generations; no input tuple was guessed")
                results.append(args)
                self.compatible_candidates += 1
                if len(results) > self.max_variants:
                    raise PropagationLimitError(f"compatible candidate relation exceeds {self.max_variants}")
                return
            index = order[depth]
            for identity in sorted(compatible(index, context)):
                combined = {**context, **bindings[identity]}
                if consistent_bindings(combined) and all(compatible(later, combined) for later in order[depth + 1:]):
                    selected[index] = identity
                    visit(depth + 1, combined)

        visit(0, {})
        return iter(sorted(results))

    def _ambient_bindings(self, ir, state, locals_):
        """Control occurrence is not a request argument or plaintext source."""
        if not hasattr(self.registry, "member_sources"):
            return [{}]
        registry = self.registry
        contexts = [{}]
        current = self.current_block
        for scope, source in sorted(registry.member_sources.items()):
            owner = registry.member_scopes.get(scope)
            if owner in registry.region_blocks and current not in registry.region_blocks[owner]:
                continue
            source_block = registry.ir_blocks.get(source["ir"])
            if source_block not in registry.dominators.get(current, {current}):
                continue
            if source["ir"] == ir["id"]:
                values = locals_.get(source["local"], frozenset())
            else:
                if source_block == current and registry.ir_orders[source["ir"]] >= registry.ir_orders[ir["id"]]:
                    continue
                values = frozenset().union(*(state.get(FlowLocation(kind="result", name=name), frozenset()) for name in source["results"]))
            if not values:
                continue
            candidates = []
            for context in contexts:
                for identity in sorted(values):
                    binding = registry.bindings(identity)
                    if compatible_bindings(context, binding):
                        candidates.append({**context, **binding})
            unique = {canonical_sha256(value): value for value in candidates}
            contexts = [unique[key] for key in sorted(unique)]
            if len(contexts) > self.max_variants:
                raise PropagationLimitError("member control contexts exceed configured resource budget")
        return contexts

    def _contexts_for(self, args, ambient):
        bindings = self.registry.combine_bindings(args) if hasattr(self.registry, "combine_bindings") else {}
        if bindings is None:
            return []
        return [{**context, **bindings} for context in ambient
                if compatible_bindings(context, bindings)]

    def _result(self, position, inputs, content, *, relations=None, acquired_from=None, bindings=None, expression=False):
        if hasattr(self.registry, "facts") and isinstance(position, list) and len(position) == 4 and position[2] == "collect":
            # Collection candidates are equation inputs, never dynamic sites.
            position = position[:3]
        relations = relations if relations is not None else ["derived"] * len(inputs)
        deps = []
        for data_id, relation in zip(inputs, relations):
            if not any(d.data == data_id and d.relation == relation for d in deps):
                deps.append(Dependency(data=data_id, relation=relation))
        origin = Origin(at=str(position), acquired_from=acquired_from, inputs=list(inputs), dependencies=deps)
        if hasattr(self.registry, "scope_for"):
            scope = self.registry.scope_for(position, inputs)
            if scope is not None or bindings:
                return self.registry.family_id(scope or "correlated:" + str(self.current_block),
                    position, inputs, content, origin, bindings=bindings, expression=expression)
        return self.registry.create_result(
            static_key(self.rule_identity, position, list(inputs)), content=content,
            origin=origin,
        ).id

    def _append_result(self, pos, args, content, *, target=None):
        # A list and an append-only store both outlive the choice that
        # contributed the last item. Keep that choice on the item itself.
        bindings = self.registry.aggregate_bindings(pos, args) if hasattr(self.registry, "aggregate_bindings") else None
        site = [pos, "append", target.kind, target.name] if target is not None else pos
        return self._result(site, args, content, bindings=bindings)

    def _require_collection_operand(self, identity, seen=frozenset()):
        """Reject known noncollections without demanding a known member set.

        This is filter semantics formerly checked by the whole registry audit.
        Query only the selected descriptor and its structural bases; opaque or
        recursive summaries remain unknown, not an empty or invalid collection.
        """
        if identity in seen:
            return
        from skillflow.propagation.data.summary import content_options
        values = content_options(self.registry, identity, seen)
        for content in values:
            form = content["form"]
            invalid = ((form == "literal" and type(content["value"]) is not list)
                or (form == "known_parts" and any(type(part["path"][0]) is str for part in content["parts"]))
                or (form == "field_updates" and any(type(part["path"][0]) is str for part in content["updates"])))
            if invalid:
                raise OperandDomainError("subset_view requires a collection, not a known object or scalar")
            if form in {"whole_except", "subset_view", "field_updates"}:
                self._require_collection_operand(content["base"], seen | {identity})

    def _build_candidates(self, ir, op, state, locals_, pos):
        """Resolve controls first and retain correlated inclusion shapes."""
        inputs, members, groups, slots = [], [], [], []
        guard_values = {}
        for i, member in enumerate(op["parts"]):
            guard = member.get("when")
            guard_index = None
            group = None
            if guard is not None:
                guard_key = canonical_sha256(guard)
                if guard_key not in guard_values:
                    # A repeated symbolic condition is evaluated once for this
                    # construction, including alternatives containing literals.
                    # Parameter slots still repeat its same candidate set.
                    guard_values[guard_key] = self.resolve(guard, ir, state, locals_, [pos, "condition", guard_key])
                ids = guard_values[guard_key]
                if not ids:
                    raise PendingValue(f"{pos}: member[{i}] condition has no candidates")
                self._active_operation_inputs = [*inputs, ids]
                truths = guard_truths(self.registry, ids)
                guard_index = len(inputs)
                inputs.append(ids)
                if ids not in groups:
                    groups.append(ids)
                group = groups.index(ids)
            else:
                truths = frozenset([True])
            value_index = None
            if True in truths:
                ids = self.resolve(member["value"], ir, state, locals_, [pos, "member", i, "value"])
                if not ids:
                    raise PendingValue(f"{pos}: possibly included member[{i}] has no value candidates")
                value_index = len(inputs)
                inputs.append(ids)
            members.append(BuildMemberRecord(path=member["path"], value_input_index=value_index,
                                             when_input_index=guard_index))
            slots.append(group)
        if not groups and hasattr(self.registry, "field_choices"):
            inputs = self.registry.field_choices(pos, inputs, enumerate(part["value"] for part in op["parts"]))
        options = [[(data_id, truth) for data_id in sorted(ids)
                    for truth in sorted(guard_truths(self.registry, [data_id]))] for ids in groups]
        count = 1
        for choices in options:
            count *= len(choices)
        if count > self.max_variants:
            raise PropagationLimitError(f"condition candidate product {count} exceeds {self.max_variants}")
        variants = []
        for assignment in product(*options):
            chosen_truths = {}
            for data_id, truth in assignment:
                if data_id in chosen_truths and chosen_truths[data_id] != truth:
                    break
                chosen_truths[data_id] = truth
            else:
                selected = [i for i, group in enumerate(slots)
                            if group is None or assignment[group][1]]
                value_slots = [members[i].value_input_index for i in selected]
                # A guard selects a predecessor even when its field is omitted.
                guards = [(identity,) for identity in chosen_truths]
                for row in self._tuples(guards + [inputs[index] for index in value_slots]):
                    chosen_values = dict(zip(selected, row[len(guards):]))
                    args = []
                    for i, member in enumerate(members):
                        if slots[i] is not None:
                            args.append(assignment[slots[i]][0])
                        if i in chosen_values:
                            args.append(chosen_values[i])
                    content = (KnownPartsContent(parts=[DataPart(path=op["parts"][i]["path"], data=chosen_values[i])
                                                        for i in selected], parts_complete=True)
                               if selected else LiteralContent(value=[] if op["container"] == "list" else {}))
                    shape = [op["parts"][i]["path"] for i in selected]
                    variants.append((args, content, shape))
                    if len(variants) > self.max_variants:
                        raise PropagationLimitError("conditional build variants exceed configured resource limit")
        return inputs, members, variants

    def execute(self, ir, event_index, op_index, operation, state, locals_, *, uncertain=False, body_event_index=None, request_record=None, member_token=None):
        position = {"instruction_id": ir["id"], "event_index": event_index, "op_index": op_index}
        if body_event_index is not None:
            position["body_event_index"] = body_event_index
        self._active_operation_inputs = []
        try:
            record = self._execute(ir, event_index, op_index, operation, state, locals_,
                uncertain=uncertain, body_event_index=body_event_index,
                request_record=request_record, member_token=member_token)
        except (OperandDomainError, DataDomainError, ConditionDomainError) as error:
            raise self._execution_error(error, position, self._active_operation_inputs) from error
        if hasattr(self, "_operation_observations"):
            self._operation_observations.append({"position": position, "record": plain(record)})
        return record

    def _execution_error(self, error, position, inputs):
        # Capture before the solver rolls back the enclosing IR transaction.
        # These are failed-attempt observations, never committed output facts.
        observations = getattr(self, "_operation_observations", [])
        input_ids = {identity for slot in inputs for identity in slot}
        identities = set(input_ids)
        for observation in observations:
            record = observation["record"]
            identities.update(record.get("receiver", ()))
            identities.update(identity for side in ("inputs", "outputs")
                              for slot in record[side] for identity in slot)
            identities.update(identity for change in record["changes"]
                              for side in ("before", "after") for identity in change[side])
        data = {identity: plain(self.registry.get(identity)) for identity in sorted(identities)}
        return OperationExecutionError(error, position=position, input_data_ids=input_ids, input_data=data,
                                       observed_operations=observations)

    def _execute(self, ir, event_index, op_index, operation, state, locals_, *, uncertain=False, body_event_index=None, request_record=None, member_token=None):
        self._step_diagnostics = []
        op = plain(operation)
        pos = ([ir["id"], event_index, op_index] if body_event_index is None
               else [ir["id"], event_index, "body", body_event_index, op_index])
        if member_token is not None:
            pos = [*pos, "member", member_token]
        kind = op["op"]
        ambient = self._ambient_bindings(ir, state, locals_)
        if self.case_contexts is not None:
            ambient = [{**base, **choice} for base in ambient for _, choice in self.case_contexts
                       if all(axis not in base or base[axis] == value for axis, value in choice.items())]
        if hasattr(self.registry, "current_position"):
            self.registry.current_position = pos
        members, when_input_index, build_variants = None, None, None
        active_delivery = True
        if kind == "merge":
            inputs = []
            saved_entry, saved_inputs = self._entry_state, self._entry_inputs
            for item in op["incoming"]:
                incoming = (self.predecessor_states.get(item["predecessor"])
                            if self.active_predecessor is None or self.active_predecessor == item["predecessor"] else None)
                if incoming is None:
                    inputs.append(frozenset())
                    continue
                self._entry_state, self._entry_inputs = incoming, {}
                inputs.append(self.resolve(item["value"], ir, incoming, locals_, [pos, item["predecessor"]]))
            self._entry_state, self._entry_inputs = saved_entry, saved_inputs
        elif kind == "build":
            inputs, members, build_variants = self._build_candidates(ir, op, state, locals_, pos)
        elif kind == "deliver" and op.get("when") is not None:
            guard = self.resolve(op["when"], ir, state, locals_, [pos, "when"])
            if not guard:
                raise PendingValue(f"{pos}: observation condition has no candidates")
            self._active_operation_inputs = [guard]
            active_delivery = True in guard_truths(self.registry, guard)
            inputs = ([self.resolve(ref, ir, state, locals_, [pos, "input", i])
                       for i, ref in enumerate(op["inputs"])] if active_delivery else [])
            when_input_index = len(inputs)
            inputs.append(guard)
        elif kind == "receive" and request_record is not None:
            # These are the actual previously delivered versions, not a second
            # symbolic read or a newly allocated literal at the receive site.
            inputs = list(request_record.inputs)
        else:
            refs = [plain(r) for r in value_refs(operation)]
            inputs = [self.resolve(r, ir, state, locals_, [pos, "input", i]) for i, r in enumerate(refs)]
        if kind != "merge" and any(not ids for ids in inputs):
            raise PendingValue(f"{pos}: input has no available data candidates")
        self._active_operation_inputs = inputs
        outputs = set()
        output_inputs = {}

        def add_output(identity, selected_inputs):
            outputs.add(identity)
            output_inputs.setdefault(identity, set()).add(tuple(sorted(selected_inputs.items())))

        endpoints, changes, alternatives, branch_targets = [], [], [], []
        receiver = frozenset()
        possible_writes = set()
        if kind == "merge":
            for index, values in enumerate(inputs):
                for identity in sorted(values):
                    block = self.current_block
                    predecessor = {"predecessor:" + str(block): op["incoming"][index]["predecessor"]}
                    loop = ir["id"] in getattr(self.registry, "scopes", ())
                    carried = loop and self.registry.regions.get(ir["id"]) == block
                    if carried:
                        bindings = self.registry.carried_bindings(identity, region=block, single=self.merges[block] == 1)
                    else:
                        bindings = self.registry.bindings(identity) if hasattr(self.registry, "bindings") else {}
                    # Paired uses share an incoming-edge coordinate. A test
                    # only needs distinct values (e.g. initial vs appended),
                    # not an extra choice inherited by every later operation.
                    site = [pos, "carried-use"] if carried else pos
                    results = {item["identifier"] for item in ir["outputs"]}
                    if not loop or self.merges[block] > 1 or results & self.paired:
                        bindings.update(predecessor)
                    elif results & self.inspected:
                        site = [site, index]
                    if loop and len(ambient) == 1 and compatible_bindings(bindings, ambient[0]):
                        bindings.update(ambient[0])
                    value = self._result(site, [identity], SelectionContent(base=identity, path=[]),
                                         bindings=bindings)
                    outputs.add(value)
                    slots = [frozenset([identity]) if i == index else frozenset() for i in range(len(inputs))]
                    alternatives.append(OperationAlternative(inputs=slots, outputs=[frozenset([value])],
                                                             bindings={**bindings, **predecessor}))
        elif kind == "member":
            scope = static_key(self.rule_identity, ir["id"], event_index, op_index, "member")
            for collection in sorted(inputs[0]):
                self._require_collection_operand(collection)
                entries = self.registry.resolve_iteration_entries(collection, scope)
                for entry in entries:
                    selector = plain(entry.selector)
                    source_key = (self.registry.family_producer(collection)
                                  if hasattr(self.registry, "family_producer") else collection)
                    token = static_key(source_key, selector)
                    if isinstance(selector, dict) and hasattr(self.registry, "symbolic_members"):
                        self.registry.symbolic_members.add((scope, token))
                    for context in self._contexts_for([collection], ambient):
                        bindings = {**context, scope: token}
                        value = self._result(pos, [entry.element.id], SelectionContent(base=collection, path=[entry.selector]), bindings=bindings)
                        outputs.add(value)
                        alternatives.append(OperationAlternative(inputs=[frozenset([collection])], outputs=[frozenset([value])], bindings=bindings))
        elif kind == "branch":
            from skillflow.propagation.forward.loop_guards import guard_values
            valid, invalid = set(), []
            for identity in sorted(inputs[0]):
                try:
                    truths = guard_values(self.registry, [identity], op["predicate"], selector=op.get("selector"),
                                          traversal_exit=self.loop_backedge_available)
                except ValueError as error:
                    invalid.append(str(error))
                    continue
                targets = sorted({op["true_target"] if truth else op["false_target"] for truth in truths})
                for bindings in self._contexts_for([identity], ambient):
                    if op.get("selector") and len(truths) > 1:
                        from skillflow.propagation.forward.selectors import (
                            selector_outcomes, selector_binding, routed_identity,
                        )
                        selector = op["selector"]
                        choices = selector_outcomes(self.registry, identity, selector)
                        admitted = {}
                        for outcome in sorted(choices):
                            choice = selector_binding(self.registry, identity, selector, outcome)
                            if compatible_bindings(bindings, choice) and self._coexists(state, choice):
                                admitted[outcome] = choice
                        for outcome, choice in admitted.items():
                            # Re-reading an immutable version may revisit a
                            # decision already made on this path. Record that
                            # refinement on the operand, never on shared memory.
                            selected = (identity if len(admitted) == len(choices) else
                                        routed_identity(self.registry, identity, choice))
                            valid.add(selected)
                            target = op["true_target"] if outcome == selector["outcome"] else op["false_target"]
                            alternatives.append(OperationAlternative(inputs=[frozenset([selected])],
                                bindings={**bindings, **choice}, branch_targets=[target]))
                    else:
                        valid.add(identity)
                        alternatives.append(OperationAlternative(inputs=[frozenset([identity])], bindings=bindings, branch_targets=targets))
            if not valid:
                raise OperandDomainError("Unsupported typed guard domain: " + "; ".join(sorted(set(invalid))))
            if invalid:
                self._step_diagnostics.append({"code": "unresolved_path", "instruction_id": ir["id"],
                    "reason": "Unsupported typed guard candidates were not routed: " + "; ".join(sorted(set(invalid)))})
            inputs = [frozenset(valid)]
            branch_targets = sorted({target for candidate in alternatives for target in candidate.branch_targets})
        elif kind == "append":
            for args in self._tuples(inputs):
                value = self._append_result(pos, args, AccumulatedCollectionContent(
                    base=args[0], added=args[1], mode=op["mode"]))
                outputs.add(value)
                bindings = self.registry.combine_bindings(args) if hasattr(self.registry, "combine_bindings") else {}
                alternatives.append(OperationAlternative(inputs=[frozenset([a]) for a in args], outputs=[frozenset([value])], bindings=bindings))
        elif kind == "read":
            location = self.locations[op["location"]]
            endpoints.append(location)
            outputs.update(self._use_aliases(state.get(location, frozenset()), ir, state, locals_, [pos, "read-use"]))
        elif kind in {"receive", "placeholder"}:
            location = self.locations[op["location"]] if op.get("location") else None
            if location is not None:
                endpoints.append(location)
            acquired_from = f"{location.kind}:{location.name}" if kind == "receive" else None
            constructed = kind == "receive" and ir.get("metadata", {}).get("constructed_object")
            content = OpaqueContent(known_object=True) if constructed else OpaqueContent()
            if request_record is not None and request_record.receiver:
                # Preserve the request's feasible occurrences. Only arguments
                # contribute possible content to the opaque return value.
                for choice in request_record.alternatives:
                    args = [next(iter(slot)) for slot in choice.inputs]
                    # A single opaque acquisition has one symbolic response per
                    # receiver. Keep the exact request tuples on the alternatives
                    # and all possible content origins on the response. A payload
                    # predicate is not a predicate on the returned object.
                    if (not constructed and hasattr(self.registry, "facts") and ir["id"] not in self.registry.scopes
                            and body_event_index is None and self.case_contexts is None):
                        value = self.registry.family_id("response:" + choice.receiver, pos, args,
                            content, Origin(at=str(pos), acquired_from=acquired_from, inputs=args,
                                            dependencies=[Dependency(data=a, relation="possible") for a in dict.fromkeys(args)]),
                            bindings=self.registry.bindings(choice.receiver))
                    else:
                        value = self._result(pos, args, content, relations=["possible"] * len(args),
                                             acquired_from=acquired_from, bindings=choice.bindings)
                    outputs.add(value)
                    alternatives.append(OperationAlternative(inputs=choice.inputs, bindings=choice.bindings,
                                                              outputs=[frozenset([value])]))
            elif "output" in op or op.get("may_write"):
                for args in self._tuples(inputs):
                    for context in self._contexts_for(args, ambient):
                        value = self._result(pos, args, content, relations=["possible"] * len(args),
                                             acquired_from=acquired_from, bindings=context)
                        if "output" in op:
                            add_output(value, dict(enumerate(args)))
                        else:
                            possible_writes.add(value)
            if op.get("may_write"):
                if not possible_writes:
                    raise PendingValue(f"{pos}: no compatible candidates for the possible write")
                for target in self.aliases(location):
                    before = state.get(target, frozenset())
                    state[target] = before.union(possible_writes)
                    changes.append(StateChange(location=target, before=before, after=state[target], update="weak"))
        elif kind == "deliver":
            endpoints.append(self.locations[op["target"]])
            if op.get("receiver") is not None and active_delivery:
                handles = self.resolve(op["receiver"], ir, state, locals_, [pos, "receiver"])
                # Reusing a selected handle also selects its own reply. Two
                # independent selections can have exactly the same candidates.
                ref = op["receiver"]
                if len(handles) > 1 and ref["kind"] == "input" and ir["id"] not in getattr(self.registry, "scopes", {}):
                    operand = ir["inputs"][ref["index"]]
                    if operand["type"] == "result" and self.receiver_uses[operand["identifier"]] > 1:
                        from skillflow.propagation.forward.selectors import routed_identity
                        axis = "receiver:" + operand["identifier"]
                        handles = frozenset(routed_identity(self.registry, h, {axis: h}) for h in handles)
                for args in self._tuples([*inputs, handles]):
                    for context in self._contexts_for(args, ambient):
                        alternatives.append(OperationAlternative(
                            inputs=[frozenset([value]) for value in args[:-1]],
                            receiver=args[-1], bindings=context))
                if not alternatives:
                    raise PendingValue(f"{pos}: no compatible receiver for this delivery")
                receiver = frozenset(row.receiver for row in alternatives)
                inputs = [frozenset().union(*(row.inputs[i] for row in alternatives)) for i in range(len(inputs))]
        elif kind == "write":
            location = self.locations[op["target"]]
            endpoints.append(location)
            targets = self.aliases(location)
            for target in targets:
                before = state.get(target, frozenset())
                weak = op.get("may", False) or uncertain or target != location or self.is_unknown_address(location)
                if op["mode"] == "delete":
                    after = before if weak else frozenset()
                elif op["mode"] == "replace":
                    replacement = (self._guarded_aliases(inputs[0], self.case_contexts, [pos, "write"])
                                   if self.case_contexts is not None else inputs[0])
                    after = replacement | before if weak else replacement
                else:
                    old = before
                    if not old:
                        # Initial sources are seeded once. Absence after an explicit
                        # seed/deletion cannot resurrect a hypothetical old file.
                        raise PendingValue(f"{pos}: append target has no prior content candidates")
                    appended = frozenset(self._append_result(pos, args, OpaqueContent(), target=target)
                                         for args in self._tuples([old, inputs[0]]))
                    after = appended | before if weak else appended
                if after:
                    state[target] = after
                else:
                    state.pop(target, None)
                changes.append(StateChange(location=target, before=before, after=after,
                                           update="weak" if weak else ("delete" if op["mode"] == "delete" else "strong")))
        elif kind == "select_part":
            for base in sorted(inputs[0]):
                if op.get("on_missing") is not None:
                    from skillflow.propagation.forward.selectors import selector_outcomes
                    selector = {"tests": [{"kind": "missing"}], "path": op["path"]}
                    if selector_outcomes(self.registry, base, selector) == {0}:
                        fallback = op["on_missing"]
                        value = (self._result(pos, [base], SelectionContent(base=base, path=op["path"]))
                                 if fallback == "absent" else self.literal(fallback["value"], [pos, "default"]))
                        add_output(value, {0: base})
                        continue
                try:
                    candidates = (self.registry.project(base, op["path"], pos)
                                  if hasattr(self.registry, "project") else self.registry.resolve_part_candidates(base, op["path"]))
                    for value in candidates:
                        selected = scalar_projection(self.registry, value.id) if op.get("scalar") else value.id
                        add_output(selected, {0: base})
                except DataReferenceError as error:
                    self._step_diagnostics.append({
                        "code": "missing_part", "instruction_id": ir["id"],
                        "event_index": event_index, "op_index": op_index,
                        "data_id": base, "reason": str(error),
                    })
                    if body_event_index is not None:
                        self._step_diagnostics[-1]["body_event_index"] = body_event_index
        elif kind == "filter_items":
            for args in self._tuples(inputs):
                self._require_collection_operand(args[0])
                add_output(self._result(pos, args, SubsetViewContent(base=args[0], predicate=op["predicate"])), dict(enumerate(args)))
        elif kind == "exclude_parts":
            for args in self._tuples(inputs):
                add_output(self._result(pos, args, WholeExceptContent(base=args[0], excluded_parts=op["paths"])), dict(enumerate(args)))
        elif kind == "update_fields":
            if hasattr(self.registry, "field_choices"):
                inputs = self.registry.field_choices(pos, inputs, enumerate((u["value"] for u in op["updates"]), 1))
            for args in self._tuples(inputs):
                updates = [DataPart(path=item["path"], data=data_id)
                           for item, data_id in zip(op["updates"], args[1:])]
                add_output(self._result(pos, args, FieldUpdatesContent(base=args[0], updates=updates)), dict(enumerate(args)))
        elif kind == "build":
            for args, content, shape in build_variants:
                selected, cursor = {}, 0
                for index, member in enumerate(members):
                    if member.when_input_index is not None:
                        selected[member.when_input_index] = args[cursor]
                        cursor += 1
                    if op["parts"][index]["path"] in shape:
                        selected[member.value_input_index] = args[cursor]
                        cursor += 1
                add_output(self._result([pos, "members", shape], args, content), selected)
        elif kind == "compute":
            expression = self.expressions.get((ir["id"], event_index, body_event_index, op_index))
            for args in self._tuples(inputs):
                content, test = ((OpaqueContent(), None) if expression is None else
                                 compute_with_guard(expression, self.registry, op["inputs"], args))
                value = self._result(pos, args, content, relations=op["dependencies"],
                                     expression=expression is not None)
                if test is not None:
                    self.comparisons[value] = test
                add_output(value, dict(enumerate(args)))
        else:
            raise ValueError(f"unsupported abstract operation: {kind}")
        resolved_outputs = []
        if outputs and self.case_contexts is not None:
            guarded, paired_inputs = set(), {}
            output_aliases = {}
            for identity in outputs:
                output_aliases[identity] = self._guarded_aliases([identity], self.case_contexts, pos)
                for alias in output_aliases[identity]:
                    guarded.add(alias)
                    if identity in output_inputs:
                        paired_inputs.setdefault(alias, set()).update(output_inputs[identity])
            outputs, output_inputs = guarded, paired_inputs
            if alternatives:
                alternatives = [item.model_copy(update={"bindings": {**item.bindings, **context},
                    "outputs": [frozenset(alias for source in slot for alias in output_aliases[source]
                                         if compatible_bindings(self.registry.bindings(alias), context)) for slot in item.outputs]})
                    for item in alternatives for _, context in self.case_contexts
                    if compatible_bindings(item.bindings, context)]
        if "output" in op:
            if not outputs:
                raise PendingValue(f"{pos}: output has no candidates (not an opaque source)")
            locals_[op["output"]] = frozenset(outputs)
            resolved_outputs = [frozenset(outputs)]
        if not alternatives and kind != "branch":
            # Index witnesses by the slots actually consumed. Omitted members
            # in a conditional build do not participate in the match.
            paired_by = {}
            for identity, relations in output_inputs.items():
                for relation in relations:
                    slots, values = zip(*relation) if relation else ((), ())
                    paired_by.setdefault(slots, {}).setdefault(values, set()).add(identity)
            independent = outputs - output_inputs.keys()
            for args in self._tuples(inputs):
                candidates = independent.copy()
                for slots, lookup in paired_by.items():
                    candidates.update(lookup.get(tuple(args[i] for i in slots), ()))
                for bindings in self._contexts_for(args, ambient):
                    paired = frozenset(identity for identity in candidates
                        if not hasattr(self.registry, "bindings") or
                           compatible_bindings(self.registry.bindings(identity), bindings))
                    alternatives.append(OperationAlternative(inputs=[frozenset([item]) for item in args],
                        outputs=[paired] if "output" in op else [], bindings=bindings))
        if hasattr(self.registry, "facts") and kind != "branch" and not alternatives:
            raise PendingValue(f"{pos}: no compatible loop occurrence supplies this operation")
        return AtomicOpRecord(op=kind, inputs=inputs, receiver=receiver, outputs=resolved_outputs,
                              endpoints=endpoints, changes=changes,
                              write_control_count=len(op.get("controls", ())),
                              members=members, when_input_index=when_input_index, may_state=op.get("may", op.get("may_write", False)),
                              placeholder_kind=op["kind"] if kind == "placeholder" else None,
                              possible_writes=frozenset(possible_writes),
                              alternatives=alternatives, branch_targets=branch_targets)

    def _coexists(self, state, choice):
        if not choice or not hasattr(self.registry, "bindings"):
            return True
        self.row_filters.append(choice)
        return all(any(compatible_bindings(choice, self.registry.bindings(value)) for value in ids)
                   for loc, ids in state.items() if loc.kind == "result")

    def bind_outputs(self, ir, spec, state, locals_):
        defaults = {row["output_index"]: row for row in ir.get("metadata", {}).get("python_argument_defaults", [])}
        for binding in spec["output_bindings"]:
            index = binding["output_index"]
            ids = self.resolve(binding["value"], ir, state, locals_, [ir["id"], "output", index])
            if index in defaults:
                from skillflow.propagation.forward.selectors import selector_outcomes, routed_identity
                row = defaults[index]
                if binding["value"] != {"kind": "input", "index": row["input_index"]}:
                    raise ValueError("A Python parameter default must bind the invocation's actual input snapshot")
                bound = set()
                for identity in ids:
                    if selector_outcomes(self.registry, identity, {"path": [], "tests": [{"kind": "missing"}]}) == {0}:
                        value = self.literal(row["value"], [ir["id"], "parameter_default", index])
                        # Carry the invocation's presence decision. The missing selector itself
                        # describes the raw argument, so it must not constrain the default value.
                        choices = {k: v for k, v in self.registry.bindings(identity).items()
                                   if k.startswith("argument-presence:")}
                        bound.add(routed_identity(self.registry, value, choices) if choices else value)
                    else:
                        bound.add(identity)
                ids = frozenset(bound)
            if not ids:
                raise PendingValue(f"{ir['id']}: output[{index}] has no available data candidates")
            operand = ir["outputs"][index]
            # Public result registration is not a shared-context write.
            if operand["type"] != "result":
                raise ValueError("output_bindings only registers actual result operands")
            state[FlowLocation(kind="result", name=operand["identifier"])] = ids

    def _effect_record(self, ir, event, operations):
        return EffectEvent(effect=event.effect, atomic_ops=operations, case=event.case,
                           requires_completion=event.requires_completion)

    def _publish_case(self, ir, group, case, label, state, locals_):
        """Bind only the slots available on this invocation's selected path."""
        base = dict(state)
        def slot(index):
            return FlowLocation(kind="result", name=ir["outputs"][index]["identifier"])

        # A previous iteration may have defined the opposite slot.
        for index in (group.return_index, group.exception_index, group.completion_index):
            if index is not None:
                base.pop(slot(index), None)
        pos = [ir["id"], group.group, case.case_id]
        normal = case.disposition == "return"
        index = group.return_index if normal else group.exception_index
        ambient = self._ambient_bindings(ir, state, locals_)
        choices = [(None, {})] if label.guard is None else self._case_choices(
            plain(label.guard), ir, state, locals_, pos)[1]
        intrinsic = case.value is not None and plain(case.value) == {"kind": "local", "name": "__raised__"}
        if index is not None and not intrinsic:
            versions = ({source for source, _ in choices}
                        if label.guard and plain(case.value) == guard_operand(label.guard)
                        else self.resolve(case.value, ir, state, locals_, pos))
            if not versions:
                self._failed_diagnostics.append({"code": "unresolved_path", "instruction_id": ir["id"],
                    "reason": f"The selected {case.case_id} has no available value for its public outcome slot."})
                return
        else:
            versions = [None]

        # Include the input versions in the occurrence identifier, not the
        # contents of the exception. Loop producer sites have finite identities.
        activation = []
        if ir["id"] not in getattr(self.registry, "scopes", {}):
            for i, operand in enumerate(ir.get("inputs", [])):
                if operand["type"] == "result":
                    loc = FlowLocation(kind="result", name=operand["identifier"])
                    activation.append(sorted(self._entry_state.get(loc, ())))
                elif operand["type"] == "context_key":
                    ids = set().union(*(self._entry_state.get(loc, ())
                                       for loc in self.context_locations(ir, i)))
                    activation.append(sorted(ids))
        occurrence = canonical_sha256(activation)
        for source, decision in choices:
            selectors = frozenset([source]) if source is not None else frozenset()
            for value in sorted(versions):
                if (source is not None and case.value is not None and
                        plain(case.value) == guard_operand(label.guard) and value != source):
                    continue
                actual = [*selectors, *([value] if value is not None else [])]
                for context in self._contexts_for(actual, ambient):
                    if not compatible_bindings(context, decision):
                        continue
                    context = {**context, **decision}
                    row = dict(base)
                    if context and hasattr(self.registry, "bindings"):
                        self.row_filters.append(context)
                        for location, ids in base.items():
                            if location.kind == "result":
                                kept = frozenset(n for n in ids if compatible_bindings(
                                    context, self.registry.bindings(n)))
                                row[location] = kept
                        # A selected outcome must coexist with every live result
                        # of this row. Never send a partial row to its consumer.
                        if any(not row[loc] for loc in base if loc.kind == "result"):
                            continue
                    completion = frozenset()
                    if group.completion_index is not None:
                        flag = self._result([*pos, "completion", occurrence], [], LiteralContent(value=normal), bindings=context)
                        completion = frozenset([flag])
                        row[slot(group.completion_index)] = completion
                    if (source is not None and decision and hasattr(self.registry, "bindings")
                            and label.guard.reference.kind == "input"):
                        from skillflow.propagation.forward.selectors import routed_identity
                        operand = ir["inputs"][label.guard.reference.index]
                        if operand["type"] == "result":
                            selected = FlowLocation(kind="result", name=operand["identifier"])
                            row[selected] = frozenset([routed_identity(self.registry, source, decision)])
                    values = frozenset()
                    if index is not None:
                        if intrinsic:
                            content = OpaqueContent(python_exception_type=ir.get("metadata", {}).get("python_raised_class"))
                            value_id = self._result([*pos, "raised", occurrence], [], content, bindings=context)
                        else:
                            value_id = value
                        values = frozenset([value_id])
                        row[slot(index)] = values
                    yield row, CaseOutcomeRecord(group=group.group, case_id=case.case_id,
                        completion=completion, values=values, selectors=selectors)

    def _for_each(self, ir, event_index, event, state, locals_, *, uncertain):
        collections = self.resolve(event.collection, ir, state, locals_,
                                   [ir["id"], event_index, "collection"])
        if not collections:
            raise PendingValue(f"{ir['id']}/{event_index}: collection has no available candidates")
        instances, diagnostics, output_ids, state_candidates = [], [], set(), []
        scope = static_key(self.rule_identity, ir["id"], event_index, "element")
        for collection in sorted(collections):
            members = {}
            # Unknown collections have one scoped representative. Known finite
            # lists retain each real member; an explicit empty list has none.
            try:
                self._require_collection_operand(collection)
                entries = self.registry.resolve_iteration_entries(collection, scope)
            except (OperandDomainError, DataDomainError) as error:
                raise self._execution_error(error,
                    {"instruction_id": ir["id"], "event_index": event_index, "scope": "element"},
                    [collections]) from error
            repeated = len({entry.element.id for entry in entries}) != len(entries)
            for entry in entries:
                element = entry.element
                scoped_locals = {**locals_, event.item: frozenset([element.id])}
                selector = (entry.selector.model_dump(mode="json")
                            if hasattr(entry.selector, "model_dump") else entry.selector)
                collection_site = (self.registry.family_producer(collection)
                    if hasattr(self.registry, "family_producer") else collection)
                member_token = static_key(scope, collection_site, selector)
                outcomes = self._arrangements(ir, event.body, dict(state), scoped_locals,
                                              uncertain=uncertain, outer_event=event_index,
                                              member_token=member_token)
                if not outcomes:
                    raise PendingValue(f"{ir['id']}/{event_index}: member scope cannot resolve its body")
                for final_state, final_locals, records, found, _ in outcomes:
                    if final_state != state:
                        writes = [op for op in records.values() if op.changes]
                        if any(not op.may_state for op in writes):
                            raise ValueError("for_each body must not update shared state outside a may summary")
                        state_candidates.append(final_state)
                    body = [self._effect_record(ir, body_event,
                            [records[(b, o)] for o in range(len(body_event.atomic_ops))])
                            for b, body_event in enumerate(event.body)]
                    yielded = frozenset()
                    if event.yield_value is not None:
                        yielded = self.resolve(event.yield_value, ir, final_state, final_locals,
                                               [ir["id"], event_index, "yield", member_token])
                        if not yielded:
                            raise PendingValue("for_each yield has no available member candidates")
                        identity = (entry.selector, element.id)
                        members.setdefault(identity, set()).update(yielded)
                    instances.append(ForEachInstance(collection=collection, element=element.id, body=body,
                        **({"selector": entry.selector} if event.output is not None or repeated else {}),
                        **({"yielded": yielded} if event.output is not None else {})))
                    diagnostics.extend(found)
            if event.output is not None:
                content = MappedCollectionContent(base=collection, scope=scope, members=[
                    MappedMember(selector=selector, element=element, values=sorted(values))
                    for (selector, element), values in members.items()])
                # The source collection controls membership, not copied payload.
                yielded_ids = sorted({value for member in content.members for value in member.values})
                # Each member keeps its alternatives. Only the source context is
                # shared by the collection as a whole.
                bindings = self.registry.bindings(collection) if hasattr(self.registry, "bindings") else None
                output_ids.add(self._result([ir["id"], event_index, "collect", collection],
                                            yielded_ids, content, bindings=bindings))
        if event.output is not None:
            locals_[event.output] = frozenset(output_ids)
        # Join possible local effects only after the scope. Members do not read
        # a previous member's abstract post-state, and empty scopes have none.
        if state_candidates:
            state.update(join_states([dict(state), *state_candidates]))
        # Keep each complete scoped arrangement. Unioning each argument across
        # members would fabricate cross-member recipient/payload combinations.
        unique = {canonical_sha256(item.model_dump(mode="json")): item for item in instances}
        return ForEachRecord(kind="for_each", collections=collections,
                             instances=[unique[key] for key in sorted(unique)], outputs=frozenset(output_ids),
                             completion_groups=event.completion_groups,
                             requires_completion=event.requires_completion), diagnostics

    def _arrangements(self, ir, events, state, locals_, *, uncertain, outer_event=None, member_token=None):
        from skillflow.processing.compiler.order import schedule_dependencies
        dependencies = schedule_dependencies(self._current_spec, outer_event=outer_event)
        atoms = [(e, -1, event) if getattr(event, "kind", None) == "for_each" else (e, o, op)
                 for e, event in enumerate(events)
                 for o, op in ([(-1, event)] if getattr(event, "kind", None) == "for_each"
                               else enumerate(event.atomic_ops) if event.atomic_ops else [(-2, event)])]
        outcomes = []
        group_atoms, returning_cases, labels = {}, {}, {}
        protected = ({item.group: item for item in self._current_spec.outcome_bindings}
                     if outer_event is None else {})
        for e, o, _ in atoms:
            case = getattr(events[e], "case", None)
            if case is not None:
                labels[case.id] = case
                group_atoms.setdefault(case.group, set()).add((e, o))
                if case.disposition == "return":
                    returning_cases.setdefault(case.group, set()).add(case.id)

        def visit(current, local_values, done, records, diagnostics, case_bases, case_states):
            self._attempts += 1
            if self._attempts > self.max_variants:
                raise PropagationLimitError("partial-order arrangements exceed configured resource limit")
            if len(done) == len(atoms):
                if protected:
                    # A protected group is the terminal case summary. Every
                    # alternative retains its own memory up to the next CFG edge.
                    for group in protected.values():
                        for case in group.cases:
                            if case.case_id in case_states:
                                for row, trace in self._publish_case(ir, group, case, labels[case.case_id],
                                        case_states[case.case_id], local_values):
                                    outcomes.append((row, local_values, records, diagnostics, trace))
                else:
                    outcomes.append((current, local_values, records, diagnostics, None))
                return
            for ordinal, (e, o, op) in enumerate(atoms):
                if (e, o) in done or not dependencies.get((e, o), set()) <= done:
                    continue
                if not uncertain and len(done) != ordinal:
                    continue
                next_state, next_locals = dict(current), dict(local_values)
                bases, branch_states = dict(case_bases), dict(case_states)
                case = getattr(events[e], "case", None)
                if case is not None:
                    bases.setdefault(case.group, dict(current))
                    next_state = dict(branch_states.get(case.id, bases[case.group]))
                try:
                    choices = None
                    if case is not None and case.guard is not None:
                        selectors, choices = self._case_choices(plain(case.guard), ir, next_state, next_locals, (e, o), bind=True)
                    if o == -2:
                        rec, found = None, []
                    elif choices == []:
                        rec = AtomicOpRecord(op=op.op, skipped_case_inputs=sorted(selectors),
                                             may_state=getattr(op, "may", getattr(op, "may_write", False)))
                        found = []
                    elif o == -1:
                        rec, found = self._for_each(ir, e, op, next_state, next_locals, uncertain=uncertain)
                    else:
                        coordinate = (e, None, o) if outer_event is None else (outer_event, e, o)
                        request = self._request_pairs.get(coordinate)
                        request_record = None
                        if request is not None:
                            key = (request[0], request[2]) if outer_event is None else (request[1], request[2])
                            if key not in records:
                                raise PendingValue("matched request delivery has not been evaluated")
                            request_record = records[key]
                        prior_contexts, self.case_contexts = self.case_contexts, choices
                        prior_operand, self.case_operand = self.case_operand, (guard_operand(case.guard)
                            if case is not None and case.guard is not None else None)
                        try:
                            rec = self.execute(ir, e if outer_event is None else outer_event, o, op,
                                               next_state, next_locals, uncertain=uncertain,
                                               body_event_index=e if outer_event is not None else None,
                                               request_record=request_record, member_token=member_token)
                        finally:
                            self.case_contexts = prior_contexts
                            self.case_operand = prior_operand
                        found = self._step_diagnostics
                    if case is not None:
                        if choices != []:
                            branch_states[case.id] = dict(next_state)
                        next_state = join_states([current, next_state])
                        if case.group not in protected and group_atoms[case.group] <= done | {(e, o)}:
                            # Retain failure-prefix records, but never publish
                            # thrown-only changes as a normal continuation.
                            feasible = sorted(returning_cases[case.group] & branch_states.keys())
                            if not feasible:
                                raise PendingValue(f"{ir['id']}: no case with a feasible selector returns normally")
                            next_state = join_states(branch_states[identity] for identity in feasible)
                    visit(next_state, next_locals, done | {(e, o)},
                          {**records, (e, o): rec}, [*diagnostics, *found], bases, branch_states)
                except PendingValue as error:
                    if isinstance(error, UnsupportedLoopDomain):
                        self._unsupported_loop = error
                    self._failed_diagnostics.extend([*diagnostics, *self._step_diagnostics])
                if not uncertain:
                    break
        visit(state, locals_, set(), {}, [], {}, {})
        return outcomes

    @staticmethod
    def _merge_operations(variants):
        feasible = [item for item in variants if not item.skipped_case_inputs]
        if not feasible:
            return variants[0].model_copy(update={"skipped_case_inputs": sorted(
                {identity for item in variants for identity in item.skipped_case_inputs})})
        variants = feasible
        if len(variants) == 1:
            return variants[0]
        data = variants[0].model_dump(mode="python")
        data["receiver"] = frozenset().union(*(v.receiver for v in variants))
        if data["op"] == "placeholder":
            data["possible_writes"] = frozenset().union(*(v.possible_writes for v in variants))
        data["branch_targets"] = sorted({target for item in variants for target in item.branch_targets})
        if data["op"] == "build":
            merged_inputs, merged_members = [], []
            for index, member in enumerate(variants[0].members):
                row = {"path": member.path, "when_input_index": None, "value_input_index": None}
                for field in ("when_input_index", "value_input_index"):
                    values = [variant.inputs[slot] for variant in variants
                              for slot in [getattr(variant.members[index], field)] if slot is not None]
                    if values:
                        row[field] = len(merged_inputs)
                        merged_inputs.append(frozenset().union(*values))
                merged_members.append(row)
            data["inputs"], data["members"] = merged_inputs, merged_members
        elif any(variant.when_input_index is not None for variant in variants):
            payload_count = max(len(v.inputs) - 1 for v in variants)
            data["inputs"] = [frozenset().union(*(v.inputs[index] for v in variants if index < len(v.inputs) - 1))
                              for index in range(payload_count)]
            data["when_input_index"] = payload_count
            data["inputs"].append(frozenset().union(*(v.inputs[v.when_input_index] for v in variants)))
        else:
            data["inputs"] = [frozenset().union(*(v.inputs[index] for v in variants))
                              for index in range(len(data["inputs"]))]
        # Match by member and slot role, not by the old ordinal. An omitted
        # member has no value witness on this path, even if a sibling has one.
        alternatives = {}
        for variant in variants:
            slots = None
            if len(variant.inputs) != len(data["inputs"]):
                if data["op"] == "build":
                    slots = [getattr(old, role) for old, new in zip(variant.members, data["members"])
                             for role in ("when_input_index", "value_input_index") if new[role] is not None]
                elif variant.when_input_index is not None:
                    slots = [*range(variant.when_input_index),
                             *([None] * (data["when_input_index"] - variant.when_input_index)), variant.when_input_index]
            for item in variant.alternatives:
                if slots is not None:
                    item = item.model_copy(update={"inputs": [
                        item.inputs[i] if i is not None else frozenset() for i in slots]})
                alternatives[canonical_sha256(item.model_dump(mode="json"))] = item
        data["alternatives"] = [alternatives[item] for item in sorted(alternatives)]
        for side in ("outputs",):
            data[side] = [frozenset().union(*(getattr(v, side)[i] for v in variants))
                          for i in range(len(data[side]))]
        for i, change in enumerate(data["changes"]):
            for side in ("before", "after"):
                change[side] = frozenset().union(*(getattr(v.changes[i], side) for v in variants))
        return AtomicOpRecord.model_validate(data)

    def evaluate(self, ir, typed_spec, entry_state):
        self.row_filters = []
        self._operation_observations = []
        self._last_diagnostics = []
        self._failed_diagnostics = []
        self._attempts = 0
        self._unsupported_loop = None
        spec = plain(typed_spec)
        self._current_spec = typed_spec
        from skillflow.processing.units.uses import request_pairs
        self._request_pairs = request_pairs(typed_spec)
        self._entry_instruction = ir["id"]
        self._entry_state = mapping(entry_state)
        self._entry_inputs = {}
        uncertain = typed_spec.order == "partial"
        outcomes = []
        # A protected action can produce several normal results.
        # They all belong to this occurrence, including when the loop re-enters it.
        failed_values = {c.case_id for group in typed_spec.outcome_bindings
                         for c in group.cases if c.disposition == "throw"} if (
            ir.get("metadata", {}).get("protected_action")) else set()
        try:
            arrangements = self._arrangements(ir, typed_spec.events, mapping(entry_state), {}, uncertain=uncertain)
            for state, locals_, records, diagnostics, trace in arrangements:
                try:
                    if trace is not None and trace.case_id in failed_values:
                        for binding in spec["output_bindings"]:
                            slot = ir["outputs"][binding["output_index"]]
                            state.pop(FlowLocation(kind="result", name=slot["identifier"]), None)
                    else:
                        self.bind_outputs(ir, spec, state, locals_)
                except PendingValue:
                    self._failed_diagnostics.extend(diagnostics)
                else:
                    outcomes.append((state, records, diagnostics, trace))
        finally:
            findings = ([item for outcome in outcomes for item in outcome[2]]
                        if outcomes else self._failed_diagnostics)
            if outcomes and typed_spec.outcome_bindings:
                findings.extend(item for item in self._failed_diagnostics if item["code"] == "unresolved_path")
            unique = {json.dumps(item, ensure_ascii=True, sort_keys=True): item for item in findings}
            self._last_diagnostics = [unique[key] for key in sorted(unique)]
        if not outcomes:
            if self._unsupported_loop is not None:
                raise self._unsupported_loop
            raise PendingValue(f"{ir['id']}: references cannot be resolved in any supported ordering")
        result_events = []
        for e, event in enumerate(typed_spec.events):
            if getattr(event, "kind", None) == "for_each":
                unique = {canonical_sha256(instance.model_dump(mode="json")): instance
                          for outcome in outcomes for instance in outcome[1][(e, -1)].instances}
                collections = frozenset().union(*(outcome[1][(e, -1)].collections for outcome in outcomes))
                result_events.append(ForEachRecord(kind="for_each", collections=collections,
                                                  instances=[unique[key] for key in sorted(unique)],
                    completion_groups=event.completion_groups, requires_completion=event.requires_completion,
                    outputs=frozenset().union(*(outcome[1][(e, -1)].outputs for outcome in outcomes))))
            else:
                records = [self._merge_operations([out[1][(e, o)] for out in outcomes])
                           for o in range(len(event.atomic_ops))]
                result_events.append(self._effect_record(ir, event, records))
        self.outcome_states = [(out[0], out[3]) for out in outcomes if out[3] is not None]
        traces = {canonical_sha256(plain(out[3])): out[3] for out in outcomes if out[3] is not None}
        return IRFlowRecord(order=typed_spec.order, precedence=typed_spec.precedence, entry_state=entry_state,
                            exit_state=FlowState.from_mapping(join_states(out[0] for out in outcomes)),
                            events=result_events, outcomes=[traces[key] for key in sorted(traces)])

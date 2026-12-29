"""Read-only forward effects of a boundary-local input reduction.

The worklist describes possible change, not hypothetical replacement Data or
positive preservation demands. An intersecting influence is not necessity.
"""
from __future__ import annotations

from collections import defaultdict, deque
from copy import deepcopy

from skillflow.propagation.facts.index import _id
from skillflow.propagation.backward.constraints.results import ConstraintSupport
from skillflow.propagation.facts.ranges import prefix as _prefix, covers
from skillflow.propagation.backward.overlap import unstable_collection_offsets
from skillflow.common.source.evidence import resolve_pointer
from skillflow.cfg.ir.references import target_key
from skillflow.processing.contracts.limitations import processing_impacts
from skillflow.propagation.backward.selectors import shifts_tested_index


def _overlap(a, b):
    return _prefix(a, b) or _prefix(b, a)


def _changes_selector(changed, subject, prop):
    return (_prefix(changed, subject) or shifts_tested_index(changed, subject)
            or prop == "cardinality" and len(changed) == len(subject) + 1 and _prefix(subject, changed))


class ForwardInfluence:
    """Follow symbolic uses, compiler observation links and reaching writes."""
    def __init__(self, engine):
        self.engine = engine
        self.edges = defaultdict(set)
        self.receivers = defaultdict(set)
        self.member_sources = defaultdict(set)
        self.map_edges = defaultdict(list)
        self.selector_edges = defaultdict(set)
        self.outcome_gaps = defaultdict(set)
        self.unknown_dispatches = defaultdict(set)
        self.typed_dispatches = {info["position"]["instruction_id"] for info in engine.ops.values()
                                 if info["spec"]["op"] == "branch" and info["spec"].get("selector")}
        self.typed_dispatches.difference_update(info["position"]["instruction_id"] for info in engine.ops.values()
            if info["spec"]["op"] == "branch" and not info["spec"].get("selector"))
        self.typed_dispatches.difference_update(ir for ir, path in engine.expressions if path and path[0] != "events")
        self.gaps = defaultdict(set)
        from skillflow.propagation.backward.constraints.limits import value_gaps
        local = value_gaps(engine)
        self.limited_instructions = {ir for key, scope in processing_impacts(engine.index.cfg, engine.compiled).items()
                                     for ir in ([local[key]["instruction_id"]] if key in local else scope)}
        self._setup()

    def _resolve(self, ref, ir, scope=None):
        # Resolution may register a literal node, but never creates Data.
        if self.engine.index.coverage.get(ir) == "infeasible":
            return []
        before = len(self.engine.diagnostics)
        result = self.engine.resolve(ref, ir, scope)
        if not result or len(self.engine.diagnostics) != before:
            self.gaps[ir].add(f"Unresolved symbolic reference at instruction {ir}, scope {scope}: {ref}.")
        return result

    def _setup(self):
        e = self.engine
        from skillflow.processing.units.selectors import guard_operand
        def selector_edges(guard, ir, kind, target, scope=None):
            if guard:
                operand = guard_operand(guard)
                for source in self._resolve(operand, ir, scope):
                    self.selector_edges[source].add((tuple(guard["path"]), guard.get("property"), kind, target))
                yield_edges(operand, ir, target, kind, scope)
        def yield_edges(ref, ir, target, kind="value", scope=None):
            if ref["kind"] == "alternatives":
                selector_edges(ref.get("guard"), ir, kind, target, scope)
                for item in ref["items"]:
                    yield_edges(item, ir, target, kind, scope)
        for key, info in e.ops.items():
            ir = info["position"]["instruction_id"]
            selector_edges((info.get("case") or {}).get("guard"), ir, "operation", key, info["scope"])
            receiver = info.get("receiver")
            if receiver is not None:
                yield_edges(receiver, ir, key, "receiver", info["scope"])
                for source in self._resolve(receiver, ir, info["scope"]):
                    self.receivers[source].add(key)
            for slot, (ref, _) in e.slots(key).items():
                target = e.node_at("op_input", ir, key, slot)
                yield_edges(ref, ir, target, scope=info["scope"])
                for source in self._resolve(ref, ir, info["scope"]):
                    self.edges[source].add(target)
        for ir, spec in e.compiled["ir_semantics"].items():
            for binding in spec["output_bindings"]:
                target = e.node_at("ir_output", ir, slot=binding["output_index"])
                yield_edges(binding["value"], ir, target)
                for source in self._resolve(binding["value"], ir):
                    self.edges[source].add(target)
        outcomes = getattr(e, "outcomes", None)
        if outcomes is not None:
            from skillflow.propagation.backward.outcomes import intrinsic_exception
            for (ir, slot), (binding, role) in outcomes.slots.items():
                target = e.node_at("ir_output", ir, slot=slot)
                for declaration in binding["cases"]:
                    if role != "completion" and role != declaration["disposition"]:
                        continue
                    coordinate = (ir, binding["group"], declaration["case_id"])
                    guard = outcomes.cases[coordinate].get("guard")
                    selector_edges(guard, ir, "value", target)
                    if (not guard and (role == "completion" or len(binding["cases"]) > 1)
                            or role == "throw" and intrinsic_exception(declaration.get("value"))):
                        for source in outcomes.possible_inputs(coordinate):
                            self.outcome_gaps[source].add(target)
                if role == "completion":
                    continue
                for _, declaration, versions in outcomes.candidates(ir, slot):
                    value = declaration["value"]
                    if intrinsic_exception(value):
                        continue
                    yield_edges(value, ir, target)
                    for source in self._resolve(value, ir):
                        if set(e.nodes[source]["data_ids"]).intersection(versions):
                            self.edges[source].add(target)
        for ir, record in e.index.records.items():
            for i, event in enumerate(record.get("events", [])):
                if event.get("kind") == "for_each":
                    events = ((f"{i}/instances/{j}/body/{k}", child, (i, j))
                              for j, member in enumerate(event["instances"]) for k, child in enumerate(member["body"]))
                else:
                    events = [(str(i), event, None)]
                for coordinate, child, scope in events:
                    for o, operation in enumerate(child.get("atomic_ops", [])):
                        if operation.get("skipped_case_inputs"):
                            selector_edges(child["case"]["guard"], ir, "skipped",
                                           f"{ir}/events/{coordinate}/atomic_ops/{o}", scope)
        # Raw templates exist even when the current collection has no instance.
        # A changed collection can create occurrences absent from actual records.
        for ir, spec in e.raw["ir_semantics"].items():
            for index, event in enumerate(spec["events"]):
                if event.get("kind") == "for_each":
                    for source in self._resolve(event["collection"], ir):
                        self.member_sources[source].add((ir, index))
        for ir, instruction in e.index.instructions.items():
            dispatch = instruction.get("metadata", {}).get("outcome_dispatch")
            if dispatch is not None and outcomes is not None:
                self.typed_dispatches.add(ir)
                producer = dispatch["producer"]
                for coordinate, case in outcomes.cases.items():
                    if coordinate[0] != producer:
                        continue
                    if case.get("guard"):
                        selector_edges(case["guard"], producer, "dispatch", ir)
                    else:
                        for source in outcomes.possible_inputs(coordinate):
                            self.unknown_dispatches[source].add(ir)
            for slot, operand in enumerate(instruction["inputs"]):
                if operand["type"] == "result":
                    producer, output = e.definitions[operand["identifier"]]
                    source = e.node_at("ir_output", producer, slot=output)
                    self.edges[source].add(e.node_at("ir_input", ir, slot=slot))
        for (_, _, _), node in e.elements.items():
            meta = e.nodes[node]
            for source in self._resolve(meta["reference"], meta["instruction_id"]):
                self.edges[source].add(node)
        for target, meta in list(e.nodes.items()):
            if meta["kind"] != "collection_output":
                continue
            ir, event_index = meta["instruction_id"], meta["event_index"]
            events = e.index.records.get(ir, {}).get("events", [])
            if event_index >= len(events):
                self.gaps[ir].add(f"Collection output at {ir}/events/{event_index} has no evaluated yield record.")
                continue
            record = events[event_index]
            for number, instance in enumerate(record.get("instances", [])):
                scope = (event_index, number)
                yield_edges(meta["yield_reference"], ir, target, scope=scope)
                yielded = e.yield_versions(instance)
                for source in self._resolve(meta["yield_reference"], ir, scope):
                    if not e.nodes[source]["data_ids"] or yielded.intersection(e.nodes[source]["data_ids"]):
                        selector = ({"kind": "each"} if unstable_collection_offsets(e.index.data, instance["collection"])
                                    else deepcopy(instance["selector"]))
                        self.map_edges[source].append((target, [selector]))

    def run(self, operation, slot, path, *, queue_order="fifo"):
        e, rows, queue = self.engine, {}, deque()
        affected, instructions, behavior, control_instructions, missing = set(), set(), set(), set(), False
        gaps = set()
        changed_scopes = set()
        ir = e.ops[operation]["position"]["instruction_id"]
        initial = e.node_at("op_input", ir, operation, slot)

        def emit(node, changed, rule, parent=None):
            nonlocal missing
            if node is None:
                missing = True
                gaps.add(f"Change rule {rule} has no bound value node for input {operation}/{slot} at path {changed}.")
                return
            # Finite static paths; widen rather than truncate an unbounded path.
            if len(changed) > e.path_budget:
                changed, rule = [], "range_widening"
            identity = _id("change_", [operation, slot, path, node, changed])
            if identity not in rows:
                rows[identity] = {"node": node, "path": deepcopy(changed), "rule": rule, "parents": []}
                queue.append(identity)
            else:
                rows[identity]["rule"] = min(rows[identity]["rule"], rule)
            if parent is not None and parent != identity:
                rows[identity]["parents"] = sorted(set(rows[identity]["parents"]) | {parent})

        def output(key, changed, parent, rule):
            info = e.ops[key]
            if "output" in info["spec"]:
                emit(e.node_at("op_output", info["position"]["instruction_id"], key, 0), changed, rule, parent)

        def contract_outputs(key, input_slot, changed):
            """Only the reviewed inverse contract may narrow an opaque change.

            An empty list establishes independence. None retains the existing
            conservative relation; absence of a contract never proves absence
            of influence. The resolver owns review and exact range checks.
            """
            # Use the same bound field selectors as the backward transfer.
            # A change outside a computation's expression cannot change its result.
            info = e.ops[key]
            expression = e.expressions.get((info["position"]["instruction_id"], info["raw_op"]))
            if expression and info["spec"]["op"] == "compute":
                from skillflow.processing.units.expressions import expression_slots
                from skillflow.propagation.facts.fields import _expression_uses
                operands = {i: ref for i, (ref, _) in e.slots(key).items()}
                for ref, subject in _expression_uses(expression):
                    if ref["kind"] == "literal":
                        continue
                    slots = expression_slots(ref, operands, include_alternatives=True)
                    if not slots or input_slot in slots and _overlap(changed, subject["path"]):
                        return None
                return []
            contracts = getattr(e, "contracts", None)
            return (contracts.influenced_outputs(key, input_slot, changed)
                    if contracts is not None else None)

        def whole_operation(key, parent, rule):
            affected.add(key)
            behavior.add(key)
            for position in e.slots(key):
                emit(e.node_at("op_input", e.ops[key]["position"]["instruction_id"], key, position), [], rule, parent)
            output(key, [], parent, rule)

        def paired_response(key, parent):
            paired = [e.index.links[link]["target"] for link in e.index.outgoing[key]
                      if e.index.links[link]["kind"] == "request_response"]
            for receipt in paired:
                affected.add(receipt)
                output(receipt, [], parent, "request_response_change")
            return paired

        emit(initial, list(path), "boundary_input_change")
        def dispatch_change(current_ir, parent):
            descendants = e.index.reachable[e.index.ir_block[current_ir]]
            control_instructions.update(i for i, b in e.index.ir_block.items() if b in descendants)
            for other, info in e.ops.items():
                if e.index.ir_block[info["position"]["instruction_id"]] in descendants:
                    whole_operation(other, parent, "changed_control")

        while queue:
            identity = queue.popleft() if queue_order == "fifo" else queue.pop()
            row = rows[identity]
            node, changed = e.nodes[row["node"]], row["path"]
            if row["node"] in self.member_sources:
                changed_scopes.update(self.member_sources[row["node"]])
                # V1 cannot reconstruct changed member identities or lengths
                # from the baseline instances. Preserve this explicit gap.
                missing = True
                gaps.add(f"Changed collection can alter member occurrences at {sorted(self.member_sources[row['node']])}.")
            for target in sorted(self.edges.get(row["node"], ())):
                emit(target, changed, "symbolic_use", identity)
            # A different receiver can affect call behavior and the response
            # without changing any of the data sent in the request.
            receivers = set(self.receivers.get(row["node"], ()))
            for target in sorted(self.outcome_gaps.get(row["node"], ())):
                info = e.nodes[target]
                missing = True
                gaps.add(f"The change can affect an unresolved protected outcome at "
                         f"{info['instruction_id']} output {info['slot']}.")
                emit(target, [], "unknown_outcome_change", identity)
            for dispatch in sorted(self.unknown_dispatches.get(row["node"], ())):
                missing = True
                gaps.add(f"The change can affect a protected call's unresolved selection at {dispatch}.")
                dispatch_change(dispatch, identity)
            for path_, prop, target_kind, target in self.selector_edges.get(row["node"], ()):
                if _changes_selector(changed, list(path_), prop):
                    if target_kind == "dispatch":
                        dispatch_change(target, identity)
                    elif target_kind == "operation":
                        whole_operation(target, identity, "changed_case_selection")
                    elif target_kind == "receiver":
                        receivers.add(target)
                    elif target_kind == "skipped":
                        missing = True
                        gaps.add(f"Changing selector {list(path_)} may enable the previously infeasible operation {target}.")
                    else:
                        emit(target, [], "changed_case_selection", identity)
            for target in sorted(receivers):
                affected.add(target)
                behavior.add(target)
                paired_response(target, identity)
            for target, prefix in self.map_edges.get(row["node"], ()):
                emit(target, [*prefix, *changed], "map_yield_change", identity)
            kind, key, current_ir = node["kind"], node["operation_id"], node["instruction_id"]
            if current_ir is not None:
                instructions.add(current_ir)
                if current_ir in self.limited_instructions:
                    missing = True
                    gaps.add(f"Changed instruction {current_ir} is inside a recorded processing-gap impact range.")
            if kind == "element":
                # Membership/shape can change. Never pair this with another element.
                for other, info in e.ops.items():
                    if info["position"]["instruction_id"] == current_ir and info["scope"] == tuple(node["scope"]):
                        whole_operation(other, identity, "element_membership")
            if kind == "ir_input":
                instruction = e.index.instructions[current_ir]
                if instruction["opcode"] == "dispatch" and current_ir not in self.typed_dispatches:
                    dispatch_change(current_ir, identity)
            if kind != "op_input":
                continue
            affected.add(key)
            info, input_slot = e.ops[key], node["slot"]
            if e.slots(key).get(input_slot, (None, None))[1] == "control" and not info["spec"].get("selector"):
                behavior.add(key)
                if info["spec"]["op"] == "write":
                    continue
            spec, record = info["spec"], info["record"]
            op = spec["op"]
            if op == "select_part":
                selected = spec["path"]
                if _overlap(changed, selected):
                    output(key, changed[len(selected):] if _prefix(selected, changed) else [], identity, "selected_change")
            elif op == "exclude_parts":
                if not any(covers(p, changed) for p in spec["paths"]):
                    output(key, changed, identity, "remaining_change")
            elif op == "update_fields":
                if input_slot == 0:
                    if not any(covers(u["path"], changed) for u in spec["updates"]):
                        output(key, changed, identity, "unchanged_fields")
                else:
                    output(key, spec["updates"][input_slot - 1]["path"] + changed, identity, "replacement_change")
            elif op == "build":
                for member in record["members"]:
                    if member["value_input_index"] == input_slot:
                        output(key, member["path"] + changed, identity, "member_change")
                    if member["when_input_index"] == input_slot:
                        output(key, member["path"], identity, "member_presence_change")
            elif op == "merge":
                output(key, changed, identity, "incoming_value_change")
            elif op == "member":
                if not changed:
                    # A changed collection can create or remove occurrences;
                    # baseline finite members do not establish a new count.
                    changed_scopes.add((current_ir, -1))
                    missing = True
                    gaps.add(f"Whole collection change at {key} can create member occurrences absent from the baseline record.")
                output(key, changed[1:] if changed and type(changed[0]) is not str else [],
                       identity, "explicit_member_change")
            elif op == "append":
                if input_slot == 0:
                    output(key, changed, identity, "accumulated_prefix_change")
                else:
                    from skillflow.propagation.backward.constraints.control import collection_size
                    sizes = {collection_size(e.index.data, data) for data in record["inputs"][0]}
                    size = next(iter(sizes)) if len(sizes) == 1 else None
                    if spec["mode"] == "item":
                        output(key, [size if size is not None else {"kind": "each"}, *changed],
                               identity, "accumulated_item_change")
                    else:
                        projected = deepcopy(changed)
                        if projected and type(projected[0]) is int:
                            projected[0] = projected[0] + size if size is not None else {"kind": "each"}
                        output(key, projected, identity, "accumulated_items_change")
            elif op == "branch":
                test = spec.get("selector")
                if not test or _changes_selector(changed, test["path"], test.get("property")):
                    behavior.add(key)
                    if current_ir in self.typed_dispatches:
                        dispatch_change(current_ir, identity)
            elif op in {"compute", "receive"}:
                selectors = contract_outputs(key, input_slot, changed)
                if selectors is None:
                    output(key, [], identity, "conservative_processing_change")
                else:
                    for selector in selectors:
                        output(key, selector["path"], identity, "reviewed_input_contract_change")
            elif op == "filter_items":
                output(key, [], identity, "conservative_processing_change")
            elif op == "read":
                output(key, changed, identity, "read_change")
            elif op == "placeholder" and spec["kind"] == "value":
                output(key, [], identity, "possible_placeholder_change")
            elif op == "write" or op == "placeholder":
                if op == "placeholder":
                    behavior.add(key)
                stored_path = changed if spec.get("mode") == "replace" else []
                for link in e.index.links.values():
                    if link["kind"] == "saved_read" and link["source"] == key:
                        affected.add(link["target"])
                        output(link["target"], stored_path, identity, "reaching_write_change")
                for change in record["changes"]:
                    address = change["location"]
                    location = (address["kind"], address["name"])
                    for target_ir, reaching in e.index.entry_writes.items():
                        if key not in reaching.get(location, set()):
                            continue
                        for slot in range(len(e.index.instructions[target_ir]["inputs"])):
                            if location not in e._operand_locations.get((target_ir, "input", slot), ()):
                                continue
                            target = e.node_at("ir_input", target_ir, slot=slot)
                            if (op != "placeholder" or e.index.written_values(key, location)
                                    .intersection(e.nodes[target]["data_ids"])):
                                emit(target, stored_path, "saved_operand_change", identity)
            elif op == "deliver" and info["generated"]:
                ref = e.slots(key).get(input_slot)
                source_nodes = set(self._resolve(ref[0], current_ir, info["scope"])) if ref else set()
                for other, consumer in e.ops.items():
                    if (consumer["generated"] or consumer["mode"] == "local"
                        or consumer["position"]["instruction_id"] != current_ir
                        or consumer["scope"] != info["scope"] or consumer["segment"] != info["segment"]):
                        continue
                    for consumer_slot, (value, _) in e.slots(other).items():
                        if source_nodes.intersection(self._resolve(value, current_ir, consumer["scope"])):
                            emit(e.node_at("op_input", current_ir, other, consumer_slot), changed,
                                 "model_processing_change", identity)
                if info["return_observation"]:
                    for binding in e.compiled["ir_semantics"][current_ir]["output_bindings"]:
                        if source_nodes.intersection(self._resolve(binding["value"], current_ir)):
                            emit(e.node_at("ir_output", current_ir, slot=binding["output_index"]), changed,
                                 "returned_observation_change", identity)
            elif op == "deliver":
                selectors = contract_outputs(key, input_slot, changed)
                if selectors == []:
                    # The real request still contained this input. Its reviewed
                    # interface contract establishes that removing this range
                    # cannot change the response or call behavior.
                    continue
                paired = paired_response(key, identity)
                target = e.compiled["locations"][spec["target"]]
                # No response record does not certify isolation of an opaque boundary.
                if not paired and target["kind"] in {"tool", "remote"}:
                    missing = True
                    gaps.add(f"Delivery {key} to {target['name']} has no recorded response pairing; its response effect cannot be followed.")
            if len(rows) > 100000:
                missing = True
                gaps.add(f"Input change at {operation}/{slot} exceeded the 100000-step influence budget.")
                break
        # Missing bindings only limit a change reaching that use, including
        # uses whose execution could change via a dispatch.
        for ir in instructions | control_instructions:
            gaps.update(self.gaps.get(ir, ()))
        return {"steps": {k: rows[k] for k in sorted(rows)}, "affected": affected, "instructions": instructions,
                "behavior": behavior, "control_instructions": control_instructions,
                "changed_scopes": changed_scopes,
                "review_validation_barriers": [],
                "limitations": sorted(gaps),
                "complete": not (missing or gaps), "root": initial}


class ConstraintAnalysis:
    def __init__(self, engine):
        from skillflow.propagation.backward.constraints.engine import ConstraintEngine
        self.engine = engine
        self.checker = ConstraintEngine(engine)
        self.checks = self.checker.check()
        self.preservation, self.influence, self.cache = {}, {}, {}
        self.forward = None

    def evaluate(self, operation, slot, data_id, path):
        """Return references and a gate, never alter a positive task demand."""
        if not self.checks:
            return [], True
        # The reachability query starts at a port and field. Only the
        # preservation evidence below is specific to a data version.
        cache_key = _id("candidate_", [operation, slot, path])
        if cache_key not in self.cache:
            if self.forward is None:
                self.forward = ForwardInfluence(self.engine)
            self.cache[cache_key] = self.forward.run(operation, slot, path)
        closure = self.cache[cache_key]
        self.influence.update(closure["steps"])
        refs = []
        for constraint_id, check in sorted(self.checks.items()):
            preserved, rule = False, "not_established"
            reason = ""
            complete_scope = self.checker.complete_scope(constraint_id)
            info = self.engine.ops[operation]
            declaration = resolve_pointer(self.engine.raw, check["raw_pointer"])
            protected_ir = set()
            conditions = set()
            if check["kind"] != "forbid_information":
                for field in ("events", "before", "after", "triggers"):
                    protected_ir.update(ref["instruction_id"] for ref in declaration.get(field, [])
                                        if "operation_path" not in ref)
                for field in ("condition", "success"):
                    ref = declaration.get(field)
                    if ref:
                        entry = self.engine.targets.get(target_key(ref), {})
                        owner = entry.get("instruction_id")
                        if owner is not None:
                            conditions.add(owner)
            # Structural checks quantify over all controls, not just baseline values.
            if (complete_scope and check["structural"] and info["scope"] is None
                    and not closure["changed_scopes"]):
                preserved, rule = True, "structural"
                reason = "The complete structural check is independent of affected value and guard choices; event identity and task scope remain fixed."
            elif complete_scope and closure["complete"]:
                relevant = set(check["operations"])
                other = closure["affected"] - {operation}
                if (check["kind"] == "forbid_information" and not other
                    and info["spec"]["op"] == "deliver" and not info["generated"]):
                    preserved, rule = True, "terminal_subset"
                    reason = "This terminal delivery only loses content; its complete modeled effects introduce no later content or behavior change. Baseline findings remain visible."
                elif (check["kind"] == "forbid_information" and info["spec"]["op"] == "deliver"
                    and not other.intersection(relevant) and not closure["behavior"].intersection(relevant)
                    and not closure["changed_scopes"]):
                    preserved, rule = True, "receiver_subset"
                    reason = ("This receiving input only loses content; the complete change closure reaches no other "
                              "protected receiver or behavior. Local processing may be affected, but its reviewed "
                              "or explicit relations stop every route to another protected input. Baseline findings remain visible.")
                elif check["kind"] != "forbid_information" and (
                    not closure["behavior"].intersection(relevant)
                    and not closure["control_instructions"].intersection(protected_ir)
                    and not closure["instructions"].intersection(conditions)):
                    preserved, rule = True, "no_influence"
                    reason = "The complete change closure cannot alter relevant event occurrence, ordering, scope or evaluated condition. Payload changes are not automatically event changes."
                elif check["kind"] == "forbid_information" and not closure["affected"].intersection(relevant):
                    preserved, rule = True, "no_influence"
                    reason = "The complete forward influence closure is disjoint from the constraint's applicable events and checked observations."
            if not preserved and closure["changed_scopes"]:
                reason += " The changed collection may create or change member occurrences; baseline instances do not certify their absence or identity."
            if not preserved:
                if not complete_scope:
                    reason = (f"Constraint {check['raw_pointer']} has an incomplete checked scope: "
                              + "; ".join(check["reasons"]) + reason)
                elif not closure["complete"]:
                    reason = (f"The change to {operation}/input/{slot} at {path} cannot be closed for "
                              f"constraint {check['raw_pointer']}: " + "; ".join(closure["limitations"]) + reason)
                else:
                    witnesses = sorted(closure["affected"].intersection(check["operations"]))
                    condition_witnesses = sorted(closure["instructions"].intersection(conditions)
                                                 | closure["control_instructions"].intersection(protected_ir))
                    reason = (f"The change to {operation}/input/{slot} at {path} reaches protected information or "
                              f"behavior for {check['raw_pointer']}; affected operations={witnesses}, "
                              f"condition/control instructions={condition_witnesses}. "
                              "The recorded relationships do not establish preservation of this specific restriction." + reason)
            row = {"constraint_id": constraint_id, "operation_id": operation, "input_index": slot,
                "data_id": data_id, "path": deepcopy(path), "preserved": preserved, "rule": rule,
                "reason": reason, "influence_refs": sorted(closure["steps"]) if rule != "structural" else []}
            identity = _id("preservation_", [constraint_id, operation, slot, data_id, path])
            self.preservation[identity] = row
            refs.append(identity)
        return refs, all(self.preservation[key]["preserved"] for key in refs)

    def to_dict(self):
        used = {i for row in self.preservation.values() for i in row["influence_refs"]}
        return ConstraintSupport.model_validate({"checks": self.checks,
            "preservation": {k: self.preservation[k] for k in sorted(self.preservation)},
            "influence": {k: {**self.influence[k], "node": deepcopy(self.engine.nodes[self.influence[k]["node"]])}
                          for k in sorted(used)}}).model_dump(mode="json")

"""Finite backward demands over verified operations, not global Data reachability.

The receiver of a value matters. Provenance is explanatory and never provides
an additional input channel. Rules preserve current supported relationships;
they neither execute a reduced Skill nor establish global irreplacability.
"""
from __future__ import annotations

from skillflow.propagation.facts.coverage import RECORDED_COVERAGE
from bisect import bisect_left
from collections import defaultdict, deque
from copy import deepcopy

from pydantic import TypeAdapter

from skillflow.cfg.ir.references import target_key
from skillflow.common.llm.recording import canonical_sha256
from skillflow.processing.units.operations import AtomicOp
from skillflow.processing.units.selectors import guard_operand
from skillflow.processing.units.paths import split_semantics_path, processing_segment_path
from skillflow.processing.units.uses import value_uses
from skillflow.propagation.forward.conditions import (
    payload_input_indices, payload_inputs, guard_truths, validate_record_consumption,
)
from skillflow.processing.contracts.limitations import processing_impacts
from skillflow.propagation.backward.contracts import field_limit
from skillflow.processing.units.expressions import expression_path_steps, expression_slots
from skillflow.propagation.facts.index import _Index, _id, payload_alternatives
from skillflow.propagation.facts.ranges import cut
from skillflow.propagation.backward import selectors as selector_demands

EXACT_INFORMATION_BOUND_RULES = selector_demands.EXACT_COPIES | {
    "reviewed_input_contract", "reviewed_optional_input_presence",
}


def _merge_sources(record, incoming, block, selected=None):
    """Return precision by incoming slot for the consumed merge versions."""
    routes = defaultdict(set)
    ambiguous = set()
    if not record.get("alternatives"):
        return {}
    for row in record.get("alternatives", ()):
        bindings = row["bindings"]
        predecessor = bindings.get("predecessor:" + block)
        for slot, versions in enumerate(row["inputs"]):
            if not versions:
                continue
            if (predecessor != incoming[slot]["predecessor"]
                    or any(axis.startswith("unresolved:") for axis in bindings)):
                ambiguous.add(slot)
            for output in row["outputs"][0]:
                routes[output].update((slot, source) for source in versions)
    # Demand nodes cover a whole operand slot. A collapsed output or a missing
    # source witness weakens only the affected slots, not other predecessors.
    covered = defaultdict(set)
    for output, choices in routes.items():
        if selected is not None and output not in selected:
            continue
        if len(choices) != 1:
            ambiguous.update(slot for slot, _ in choices)
        for slot, source in choices:
            covered[slot].add(source)
    return {slot: slot not in ambiguous and versions == set(record["inputs"][slot])
            for slot, versions in covered.items()}


def _walk(value, path):
    for part in path:
        value = value[part]
    return value


def _add_sorted(values, value):
    """Merge one evidence reference without sorting all prior parents again."""
    i = bisect_left(values, value)
    if i == len(values) or values[i] != value:
        values.insert(i, value)


def _literal_relation(value, path):
    """Compare typed JSON values. Missing and unknown children never equal null."""
    for step in path:
        if isinstance(value, dict) and isinstance(step, str) and step in value:
            value = value[step]
        elif isinstance(value, list) and type(step) is int and 0 <= step < len(value):
            value = value[step]
        else:
            return set()
    return {("literal", canonical_sha256(value))}


def _prefix(a, b):
    return len(a) <= len(b) and a == b[:len(a)]


def _may_prefix(a, b):
    """Each member marker overlaps the corresponding numeric coordinate."""
    marker = {"kind": "each"}
    return len(a) <= len(b) and all(x == y or (x == marker and type(y) is int)
        or (y == marker and type(x) is int) for x, y in zip(a, b))


def _covers_prefix(a, b):
    marker = {"kind": "each"}
    return len(a) <= len(b) and all(x == y or (x == marker and type(y) is int)
                                   for x, y in zip(a, b))


def _closed_children(path, closed):
    """A strict subtree can be excluded. Equal or overlapping scopes cannot."""
    return [p for p in closed if p != path and _covers_prefix(path, p)]


def need(property="value", path=(), *, each=False, excluded=()):
    exclusions = {canonical_sha256(p): list(p) for p in excluded}
    return {"property": property, "path": list(path), "each": each,
            "excluded_paths": [exclusions[k] for k in sorted(exclusions)]}


def _full_path(n):
    return ([{"kind": "each"}] if n["each"] else []) + list(n["path"])


def _canonical_need(n):
    """Keep legacy root-each records while retaining a real field prefix."""
    n = deepcopy(n)
    if (not n["each"] and n["path"] and n["path"][0] == {"kind": "each"}
            and all(p and p[0] == {"kind": "each"} for p in n["excluded_paths"])):
        n["each"], n["path"] = True, n["path"][1:]
        n["excluded_paths"] = [p[1:] for p in n["excluded_paths"]]
    return n


def _prepend_need(n, path):
    prefix = list(path)
    marker = [{"kind": "each"}] if n["each"] else []
    return _canonical_need({**n, "path": prefix + marker + n["path"], "each": False,
        "excluded_paths": [prefix + marker + p for p in n["excluded_paths"]]})


def _expanded_need(n):
    """Use one current-root coordinate frame during transfer rules."""
    marker = [{"kind": "each"}] if n["each"] else []
    return {**n, "path": marker + n["path"], "each": False,
            "excluded_paths": [marker + p for p in n["excluded_paths"]]}


def _below(exclusions, path):
    """Exclusions use the current node's root, never a mix of two frames."""
    return [p[len(path):] for p in exclusions if _may_prefix(path, p)]


def _expression_inputs(expr, n):
    """A bare ref/field preserves the requested selector. Operators specify a new property."""
    from skillflow.propagation.facts.fields import _expression_uses
    for ref, use in _expression_uses(expr, property=None):
        if ref["kind"] != "literal":
            yield ref, (_prepend_need(n, use["path"]) if use["property"] is None
                        else need(use["property"], use["path"]))


def _presence_witness(expr, operands, record, data):
    """A sufficient choice for a disjunction of presence tests (or its dual).

    All arguments still execute. Removing a different object member leaves
    the chosen test and the totality of every other presence test intact.
    Never use the first possible version as proof across all alternatives.
    """
    if expr["op"] not in {"and", "or"}:
        return None
    choices = []
    for term in expr["args"]:
        test = term["arg"] if term["op"] == "not" else term
        if test["op"] != "present":
            return None
        arg = test["arg"]
        if (arg["op"] != "field" or len(arg["path"]) != 1 or type(arg["path"][0]) is not str
                or arg["arg"]["op"] != "ref"):
            return None
        slots = expression_slots(arg["arg"]["value"], operands)
        if len(slots) != 1:
            return None
        versions = record["inputs"][slots[0]]
        if not versions:
            return None
        # Only use complete object versions. In particular, a loop summary
        # can contain both present and absent variants.
        matches = True
        for v in versions:
            value = data[v]["content"]
            if value["form"] == "literal" and isinstance(value["value"], dict):
                present = arg["path"][0] in value["value"]
            elif (value["form"] == "known_parts" and value["parts_complete"]
                  and all(type(p["path"][0]) is str for p in value["parts"])):
                present = any(p["path"][0] == arg["path"][0] for p in value["parts"])
            else:
                return None
            desired = (expr["op"] == "or") != (term["op"] == "not")
            matches &= present == desired
        if matches and term not in choices:
            choices.append(term)
    return choices[0] if len(choices) > 1 else None


class DemandEngine:
    _collect_controls = None

    def __init__(self, facts, task, annotation, candidate, targets, *, input_contract_review=None):
        self.facts, self.task, self.annotation = facts, task, annotation
        self.candidate, self.targets = candidate, targets
        self.index = _Index(facts)
        self.raw = annotation["raw_annotation"]
        self.compiled = annotation["compiled_annotation"]
        self._operand_locations = defaultdict(set)
        for location in self.compiled["locations"].values():
            for ref in location["operand_refs"]:
                self._operand_locations[(ref["instruction_id"], ref["side"], ref["index"])].add(
                    (location["kind"], location["name"]))
        # The forward interpreter resolves an unanchored context_key to
        # its own runtime_context address. Preserve that recorded argument
        # version in the corresponding demand and sensitivity operand.
        for ir, instruction in self.index.instructions.items():
            for slot, operand in enumerate(instruction["inputs"]):
                if operand["type"] == "context_key":
                    self._operand_locations.setdefault((ir, "input", slot), {("runtime_context", operand["identifier"])})
        self.nodes, self.ops, self.raw_ops = {}, {}, defaultdict(list)
        self._node_at = {}
        self._slots = {}
        self._scalar_projections = None
        self._control_demands = {}
        self.locals, self.elements = {}, {}
        self.derivations, self.queue, self.diagnostics = {}, deque(), {}
        self.expressions, self.bound_goals = {}, set()
        self.unavailable_actions = {}
        self._active_seed = None
        self.realizations = {r["requirement_id"]: deepcopy(r) for r in self.compiled["realizations"]}
        self.observers = defaultdict(list)
        self.definitions = {out["identifier"]: (ir_id, i) for ir_id, ir in self.index.instructions.items()
                            for i, out in enumerate(ir["outputs"])}
        self.path_budget = 1 + max((len(g.get("path", [])) for g in candidate["goals"]), default=0)
        self._setup()
        from skillflow.propagation.backward.purposes import direct_deliveries, request_sources
        self.request_sources = dict(request_sources(self.ops))
        self.delivery_ports = {}
        if any(r.observation for r in self.task.requirements):
            self.delivery_ports = dict(direct_deliveries(self))
            self._resolve_reviews(self.task.requirements)
        self.purpose_ranges = self._purpose_ranges()
        self._control_sources = self._index_controls()
        self.formal_demands = self._formal_demands()
        self.call_signatures = {}
        for ir in self.formal_demands:
            meta = self.index.instructions[ir]["metadata"]
            if "local_call" in meta and "source_instruction" in meta:
                self.call_signatures[(*meta.get("call_path", ()), meta["source_instruction"])] = ir
        from skillflow.propagation.backward.outcomes import OutcomeDemands
        self.outcomes = OutcomeDemands(self)
        self.selector_sources = selector_demands.sources(self)
        self.path_budget += sum(len(entry["guard"]["path"]) for entry in self.selector_sources.values())
        from skillflow.propagation.backward.unavailable_actions import UnavailableDependencies
        self.unavailable_dependencies = UnavailableDependencies(self)
        from skillflow.propagation.backward.contracts import InputContracts
        self.contracts = InputContracts(self, input_contract_review)
        for entry in self.compiled.get("input_contracts", []):
            contract = entry["contract"]
            rules = contract.get("rules", [contract])
            for rule in (*rules, *contract.get("needs", ()), *contract.get("result_needs", ())):
                self.path_budget += len(rule.get("output", {}).get("path", []))
                self.path_budget += sum(len(wanted["path"]) for row in rule["inputs"] for wanted in row["required"])
                self.path_budget += sum(len(item["information"]["path"]) for row in rule["inputs"]
                                        for item in row.get("unresolved_ranges", []))

    def _formal_demands(self):
        """Bind signature constraints to this invocation's actual values, including public entries."""
        from skillflow.cfg.ir.conditions import selector
        from skillflow.processing.units.literals import literal_choice
        from skillflow.propagation.forward.selectors import selector_outcomes
        from skillflow.propagation.facts.fields import _field_paths, _literal_fields

        result = defaultdict(list)
        for ir, instruction in self.index.instructions.items():
            meta = instruction.get("metadata", {})
            requirements = meta.get("local_call", {}).get("requirements") or meta.get("formal_requirements")
            if not requirements:
                continue
            bindings = {b["output_index"]: b["value"] for b in
                        self.compiled["ir_semantics"].get(ir, {}).get("output_bindings", [])}
            call = meta.get("local_call")
            for row in requirements:
                slot, path = row["index"], row.get("path", [])
                ref = bindings.get(slot)
                if call is not None:
                    # Check the actual before default selection. Omitted trailing arguments
                    # have no caller operand. Explicit undefined still occupies its slot.
                    if slot >= len(instruction["inputs"]):
                        continue
                    if slot in call.get("undefined", ()) and (path or row["property"] != "presence"):
                        continue
                    ref = {"kind": "input", "index": slot}
                if not ref:
                    continue
                actual = instruction["inputs"][ref["index"]] if ref["kind"] == "input" else None
                literal = actual is not None and actual["type"] == "literal"
                data = (self._operand_data(ir, ref["index"], "inputs") if actual is not None
                        else self._operand_data(ir, slot, "outputs"))
                uncertain = row.get("uncertain", False)
                if row.get("when"):
                    test = selector(row["when"], instruction)
                    outcomes = ({literal_choice(actual["literal_value"], test)} if literal else
                                {i for d in data for i in selector_outcomes(self.index.data, d, test)})
                    if outcomes == {1}:
                        continue
                    uncertain |= outcomes != {0}
                # A declared object type does not require every observed member.
                # Required members have their own constraints.
                excluded = []
                properties = [row["property"]]
                if path and row.get("type") and row["property"] == "presence":
                    properties.append("shape")
                if "shape" in properties:
                    fields = (_literal_fields(actual["literal_value"], []) if literal else
                              (p for d in data for p in _field_paths(self.index.data, d)))
                    excluded = [p[:len(path)+1] for p in fields
                                if len(p) > len(path) and _may_prefix(path, p)]
                for prop in properties:
                    result[ir].append((ref, need(prop, path, excluded=excluded if prop == "shape" else ()), uncertain))
                self.path_budget += len(path)
        return result

    def diagnostic(self, code, reason, ir=None, requirement=None, operation=None, *, blocking=True, affected=None):
        value = {"code": code, "reason": reason, "instruction_id": ir,
                 "requirement_id": requirement, "operation_id": operation, "blocking": blocking}
        if affected is not None:
            value["affected_instruction_ids"] = sorted(set(affected))
        key = _id("diagnostic_", value)
        self.diagnostics[key] = {"id": key, **value}
        return key

    def node(self, kind, *, ir=None, op=None, slot=None, data=(), **extra):
        identity = {"kind": kind, "instruction_id": ir, "operation_id": op, "slot": slot, **extra}
        key = _id("node_", identity)
        value = {**identity, "data_ids": sorted(set(data))}
        if key in self.nodes and self.nodes[key] != value:
            raise ValueError("Demand node identity conflict")
        self.nodes[key] = value
        self._node_at.setdefault((kind, ir, op, slot), key)
        return key

    def _setup(self):
        self.skipped_locals = set()
        self._merge_results = {}
        for ir, event, body, instance, op in self.index.skipped_operations:
            spec = self.compiled["ir_semantics"][ir]["events"][event]
            scope = None
            if body is not None:
                spec, scope = spec["body"][body], (event, instance)
            if name := spec["atomic_ops"][op].get("output"):
                self.skipped_locals.add((ir, scope, name))
        mappings = {(m["instruction_id"], tuple(split_semantics_path(m["compiled_path"])[1])): m
                    for m in self.annotation["mapping"]["events"]}
        adapter = TypeAdapter(AtomicOp)
        for key in self.index.sort_ops(self.index.operations):
            operation = self.index.operations[key]
            pos = operation["position"]
            ir = pos["instruction_id"]
            eventpath = ["events", pos["event_index"]]
            if pos["body_event_index"] is not None:
                eventpath += ["body", pos["body_event_index"]]
            spec = _walk(self.compiled["ir_semantics"][ir], eventpath)["atomic_ops"][pos["op_index"]]
            mapping = mappings.get((ir, tuple(eventpath)))
            if mapping is None:
                raise ValueError("Missing compilation mapping for demand operation")
            raw_ir, rawpath = split_semantics_path(mapping["raw_path"])
            segment_ir, segment = split_semantics_path(processing_segment_path(mapping["raw_path"]))
            if raw_ir != ir or segment_ir != ir:
                raise ValueError("Compilation mapping belongs to another instruction")
            rawop = None
            if mapping["kind"] != "observation":
                rawop = tuple(rawpath + ["atomic_ops", mapping["raw_atomic_range"][0] + pos["op_index"]])
            scope = (pos["event_index"], pos["instance_index"]) if pos["body_event_index"] is not None else None
            info = {**operation, "key": key, "spec": spec, "typed": adapter.validate_python(spec),
                    "segment": tuple(segment), "scope": scope, "raw_op": rawop,
                    "mode": mapping["mode"], "generated": mapping["kind"] == "observation",
                    "return_observation": mapping["kind"] == "observation" and rawpath[-1] == "returns"}
            if info["record"]["op"] != spec["op"]:
                raise ValueError("Recorded operation differs from compiled specification")
            validate_record_consumption(info["record"], self.index.data)
            expected_outputs = 1 if "output" in spec else 0
            if len(info["record"]["outputs"]) != expected_outputs:
                raise ValueError("Demand recorded output arity differs from specification")
            if spec["op"] == "build":
                if [m["path"] for m in info["record"]["members"]] != [m["path"] for m in spec["parts"]]:
                    raise ValueError("Demand constructed member paths differ")
                if any((m["when_input_index"] is None) != (s.get("when") is None)
                       for m, s in zip(info["record"]["members"], spec["parts"])):
                    raise ValueError("Demand constructed member conditions differ")
            elif spec.get("when") is not None:
                record = info["record"]
                guard = record.get("when_input_index")
                if guard is None:
                    raise ValueError("Demand conditional observation lacks its control input")
                active = True in guard_truths(self.index.data, record["inputs"][guard])
                if len(record["inputs"]) != 1 + (len(spec["inputs"]) if active else 0):
                    raise ValueError("Demand conditional observation consumption differs")
            elif len(info["record"]["inputs"]) != len(value_uses(info["typed"])):
                raise ValueError("Demand recorded input arity differs from specification")
            boundary_id = spec.get("location", spec.get("target"))
            if boundary_id is not None:
                boundary = self.compiled["locations"][boundary_id]
                if info["record"]["endpoints"] != [{k: boundary[k] for k in ("kind", "name")}]:
                    raise ValueError("Demand endpoint differs from compiled specification")
            self.ops[key] = info
            if spec["op"] == "merge":
                for binding in self.compiled["ir_semantics"][ir].get("output_bindings", ()):
                    if binding["value"] == {"kind": "local", "name": spec["output"]}:
                        self._merge_results[ir, binding["output_index"]] = key
            if rawop is not None:
                self.raw_ops[(ir, rawop)].append(key)
            if info["generated"]:
                self.observers[(ir, scope, info["segment"])].append(key)
            for slot, ids in enumerate(info["record"]["inputs"]):
                self.node("op_input", ir=ir, op=key, slot=slot, data=ids)
            for slot, ids in enumerate(info["record"]["outputs"]):
                output = self.node("op_output", ir=ir, op=key, slot=slot, data=ids)
                self.locals[(ir, scope, spec["output"])] = output
            for path in [spec.get("path", []), *spec.get("paths", []),
                         *(m["path"] for m in spec.get("parts", [])),
                         *(m["path"] for m in spec.get("updates", []))]:
                self.path_budget += len(path)
        for scope in self.index.scopes.values():
            ir = scope["instruction_id"]
            sid = (scope["event_index"], scope["instance_index"])
            spec = self.compiled["ir_semantics"][ir]["events"][scope["event_index"]]
            n = self.node("element", ir=ir, data=[scope["element"]], scope=list(sid),
                          collection=scope["collection"], reference=spec["collection"])
            self.elements[(ir, sid, spec["item"])] = n
        for ir, spec in self.compiled["ir_semantics"].items():
            record = self.index.records.get(ir, {})
            for event_index, event in enumerate(spec["events"]):
                if event.get("kind") == "for_each" and event.get("output") is not None:
                    recorded = record.get("events", [])
                    if event_index >= len(recorded):
                        # A declared collection is not an evaluated collection.
                        # Do not create a node which claims a recorded member
                        # scope and then fails the public result validator.
                        if self.index.coverage.get(ir) != "infeasible":
                            self.diagnostic("missing_collection_record",
                                "A declared collection output has no evaluated member scope; its payload and cardinality remain unresolved.", ir)
                        continue
                    if recorded[event_index].get("kind") != "for_each":
                        raise ValueError("Declared collection output differs from its recorded event kind")
                    outputs = recorded[event_index].get("outputs", [])
                    n = self.node("collection_output", ir=ir, data=outputs, event_index=event_index,
                                  reference=event["collection"], yield_reference=event["yield"])
                    self.locals[(ir, None, event["output"])] = n
                    self.path_budget += 1
        for ir, instruction in self.index.instructions.items():
            for side in ("inputs", "outputs"):
                for i, operand in enumerate(instruction[side]):
                    ids = self._operand_data(ir, i, side)
                    self.node("ir_input" if side == "inputs" else "ir_output", ir=ir, slot=i, data=ids)
        for info in self.ops.values():
            if info["spec"].get("receiver") is not None:
                info["receiver"] = self._receiver_ref(info["position"]["instruction_id"],
                                                      info["spec"]["receiver"], info["scope"])
        for supplement in self.candidate["expressions"]:
            target = self.targets[target_key(supplement["target"])]
            self.expressions[(target.get("instruction_id"), tuple(target["raw_path"]))] = supplement["expression"]
            self.path_budget += expression_path_steps(supplement["expression"])

    def _contract_transfer(self, operation, n, requirement, parent, conservative=False):
        """Apply accepted semantic rules; gaps retain only named input ranges."""
        info = self.ops[operation]
        ir = info["position"]["instruction_id"]
        action_rule = "reviewed_input_contract"
        result = self.contracts.transfer(operation, n)
        # A runtime assumption refines an actual request only when the action
        # or its paired response is already needed. It never seeds a Task.
        if (info["spec"]["op"] == "deliver" and result["contract_ids"]
                and not result.get("selected_need")):
            for use in self.contracts.request_uses(operation, _expanded_need(n),
                                                   bounded=(requirement, parent) if conservative else None):
                self.input(operation, use["input_index"], need("value", use["path"]),
                           requirement, use["rule"], parent)
        if (n.get("selector_ref") and n["property"] == "truth" and info["spec"]["op"] == "compute"
                and not result.get("selected_need")
                and not any(row.get("selector_ref") for row in result["requirements"])):
            selector = self.selector_sources[n["selector_ref"]]
            # A rule for an opaque result's value is sufficient to preserve the decision.
            # Its individual inputs need not all affect this specific later classification.
            n = need("value", n["path"], each=n["each"], excluded=n["excluded_paths"])
            result = self.contracts.transfer(operation, n)
            if result["requirements"]:
                marker = self.diagnostic("selector_transfer_gap",
                    f"Reviewed compute at {ir} specifies inputs for the output value at {n['path']}. "
                    + selector_demands.reason(selector)
                    + " A predicate-specific relationship is needed to establish which of those inputs affect this decision.",
                    ir, requirement, operation, blocking=False)
                action_rule, conservative = "selector_gap:" + marker, True
        for row in result["requirements"]:
            from skillflow.propagation.facts.presence import range_presence
            bounded = bool(row.get("upper_bound") or self.contracts._compiled and action_rule.startswith("selector_gap:"))
            rule = "derived_input_bound" if bounded else action_rule
            values = info["record"]["inputs"][row["input_index"]]
            presence = {v: range_presence(self.index.data, v, row["path"]) for v in values} if (
                row.get("if_present") or row["property"] != "presence" and row["path"]) else {}
            if row.get("if_present"):
                self.input(operation, row["input_index"], need("presence", row["path"]),
                           requirement, "reviewed_optional_input_presence" if rule == "reviewed_input_contract" else rule,
                           parent, conservative or bounded, information_bound=True if bounded else None)
                if values and all(state in {"absent", "empty"} for state in presence.values()):
                    continue
            if not bounded and row["property"] != "presence" and row["path"] and values:
                missing = [value for value in values if presence[value] == "absent"]
                invalid = [value for value in values if presence[value] == "invalid"]
                if missing and not row.get("if_present"):
                    self.diagnostic("input_contract_missing_input",
                        "The required input field " + str(row["path"]) + " is absent in recorded candidates "
                        + str(missing) + "; the declared output cannot be justified from that input. Contract: "
                        + str(result["contract_ids"]) + ". Correct the input binding or the source output specification.",
                        ir, requirement, operation, affected=[ir])
                if invalid:
                    self.diagnostic("input_contract_wrong_input",
                        "The required field selector " + str(row["path"]) + " is invalid for recorded input candidates "
                        + str(invalid) + "; correct the input type or source-backed field relation. Contract: "
                        + str(result["contract_ids"]) + ".", ir, requirement, operation, affected=[ir])
            wanted = need(row["property"], row["path"], excluded=row.get("excluded_paths", []))
            if row.get("selector_ref"):
                wanted["selector_ref"] = row["selector_ref"]
            self.input(operation, row["input_index"], wanted, requirement,
                       "selected_path" if row.get("selector_ref") else rule, parent, conservative or bounded,
                       information_bound=True if bounded else None)
        for gap in result["gaps"]:
            reason = (gap["reason"] + " Output: " + str(gap["output"]) + "; contract: " + gap["pointer"]
                      + "; missing relationship: " + gap["missing"]
                      + "; required resolution: " + gap["resolution"]
                      + "; review scope: " + str(gap.get("scope_id")))
            diagnostic = self.diagnostic(gap["code"], reason, ir, requirement, operation, affected=[ir])
            if gap["no_inputs"]:
                continue
            slots = self.slots(operation) if gap["input_index"] is None else [gap["input_index"]]
            for slot in slots:
                self.input(operation, slot, need(gap["property"], gap["path"], excluded=gap["excluded_paths"]), requirement,
                           "input_contract_gap:" + diagnostic, parent, True,
                           information_bound=gap["information_bound"])
        return result

    def _placeholder_inputs(self, operation, demand, requirement, parent):
        """An unknown relation may use its declared operands only at this occurrence."""
        info = self.ops[operation]
        spec = info["spec"]
        ir = info["position"]["instruction_id"]
        reason = (f"The {spec['kind']} placeholder at {ir} has no established transfer for "
                  f"{demand['property']} at {demand['path']}. {spec['reason']} "
                  f"Source evidence: {spec['evidences']}. Resolve this operation's transfer "
                  "for the selected output or effect and its declared inputs.")
        diagnostic = self.diagnostic("input_contract_placeholder", reason, ir, requirement,
                                     operation, affected=[ir])
        for slot in self.slots(operation):
            self.input(operation, slot, need(), requirement, "input_contract_gap:" + diagnostic, parent, True)

    def guard_candidates(self, ir, guard, scope):
        """Return matching versions. A literal or an unknown version needs no Data binding."""
        from skillflow.processing.units.literals import literal_choice
        from skillflow.propagation.forward.selectors import selector_outcomes
        candidates = []
        for source in self.resolve(guard_operand(guard), ir, scope):
            node = self.nodes[source]
            if self.static_literal(node):
                value = (node["value"] if node["kind"] == "literal" else
                         self.index.instructions[ir]["inputs"][node["slot"]]["literal_value"])
                if literal_choice(value, guard) == guard["outcome"]:
                    candidates.append(None)
            elif not node["data_ids"]:
                candidates.append(None)
            else:
                candidates.extend(v for v in node["data_ids"]
                                  if guard["outcome"] in selector_outcomes(self.index.data, v, guard))
        return candidates

    def _receiver_ref(self, ir, ref, scope):
        """Resolve only feasible choices, before visiting their local producers."""
        if ref["kind"] != "alternatives":
            return ref
        if ref.get("guard") and not self.guard_candidates(ir, ref["guard"], scope):
            return None
        items = [item for child in ref["items"] if (item := self._receiver_ref(ir, child, scope)) is not None]
        return {**ref, "items": items} if items else None

    def _location_identity_inputs(self, operation, requirement, parent, conservative,
                                  wanted=None, rule="required_location_identity"):
        """Retain the invoked object's origin independently of the argument slots."""
        info = self.ops[operation]
        ir = info["position"]["instruction_id"]
        spec = info["spec"]
        wanted = wanted or need()
        if info.get("receiver") is not None:
            self.emit_ref(info["receiver"], ir, info["scope"], wanted, requirement, rule, parent, conservative)
        location = self.compiled["locations"].get(spec.get("target", spec.get("location")), {})
        for reference in location.get("operand_refs", []):
            if reference["instruction_id"] == ir and reference["side"] == "input":
                self.emit(self.node_at("ir_input", ir, slot=reference["index"]), wanted, requirement,
                          rule, parent, conservative)

    def _operand_data(self, ir, index, side):
        operand = self.index.instructions[ir][side][index]
        if operand["type"] == "literal":
            return []
        if operand["type"] == "result":
            locations = [("result", operand["identifier"])]
        else:
            locations = self._operand_locations.get((ir, "input" if side == "inputs" else "output", index), ())
        state = self.index.state_bindings.get((ir, "entry" if side == "inputs" else "exit"), {})
        return {data_id for location in locations for data_id in state.get(location, ())}

    def node_at(self, kind, ir=None, op=None, slot=None):
        return self._node_at.get((kind, ir, op, slot))

    def resolve(self, ref, ir, scope=None, *, guards=None, alternative=False):
        if ref["kind"] == "input":
            n = self.node_at("ir_input", ir, slot=ref["index"])
            if n is None:
                raise ValueError("Demand reference input is outside CFG")
            return [n]
        if ref["kind"] == "local":
            key = (ir, scope, ref["name"])
            n = self.elements.get(key) or self.locals.get(key) or self.locals.get((ir, None, ref["name"]))
            if n is None:
                if alternative and (key in self.skipped_locals or (ir, None, ref["name"]) in self.skipped_locals):
                    return []
                # Raw scope validity was checked before solving. A valid
                # producer can nevertheless be absent in partial forward facts.
                self.diagnostic("missing_local_record", "No resolved producer record is available for local " + ref["name"] + ".", ir)
                return []
            return [n]
        if ref["kind"] == "alternatives":
            guard = ref.get("guard")
            if guard:
                if not self.guard_candidates(ir, guard, scope):
                    return []
                if guards is not None:
                    guards.append(guard)
            return sorted({n for item in ref["items"]
                           for n in self.resolve(item, ir, scope, guards=guards, alternative=True)})
        return [self.node("literal", ir=ir, value=deepcopy(ref["value"]))]

    def slots(self, key):
        """Map real recorded slots to their symbolic uses, including guards."""
        if key not in self._slots:
            self._slots[key] = self._operation_slots(key)
        return self._slots[key]

    def _operation_slots(self, key):
        info = self.ops[key]
        op, record = info["spec"], info["record"]
        if op["op"] == "build":
            result = {}
            for member, row in zip(op["parts"], record["members"]):
                if row["when_input_index"] is not None:
                    result[row["when_input_index"]] = (member["when"], "control")
                if row["value_input_index"] is not None:
                    result[row["value_input_index"]] = (member["value"], "value")
            return result
        if op.get("when") is not None:
            guard = record["when_input_index"]
            return {**{i: (ref, "value") for i, ref in enumerate(op["inputs"][:guard])},
                    guard: (op["when"], "control")}
        uses = value_uses(info["typed"])
        result = {}
        for i, use in enumerate(uses):
            if i < len(record["inputs"]):
                result[i] = (use.value.model_dump(mode="json"), use.role)
        return result

    def emit(self, node, n, req, rule, parent=None, conservative=False, *, information_bound=None):
        if node is None:
            self.diagnostic("missing_binding", "No existing operation or value binding can carry this demand.", requirement=req)
            return
        n = _canonical_need(n)
        if n.get("selector_ref") and rule not in selector_demands.ROOT_RULES | selector_demands.COPY_RULES:
            entry = self.selector_sources[n["selector_ref"]]
            marker = self.diagnostic("selector_transfer_gap", f"The transfer {rule} does not prove how to preserve "
                            + selector_demands.reason(entry) + " Provide the relationship for this operand.",
                            ir=self.nodes[node]["instruction_id"], requirement=req, blocking=False)
            n = {**n, "property": "value"}
            del n["selector_ref"]
            rule = "selector_gap:" + marker
            conservative = True
        # Uncertain necessity can still have a reviewed upper bound on the
        # information property. Carry that bound only through exact transfers;
        # an unrelated weak/opaque dependency must not inherit certification.
        if information_bound is None:
            information_bound = bool(conservative and parent and rule in EXACT_INFORMATION_BOUND_RULES
                and self.derivations[parent].get("information_bound", False))
        information_bound = bool(conservative and information_bound)
        if len(n["path"]) > self.path_budget:
            n, conservative = need(), True
            information_bound = False
            self.diagnostic("path_widening", "Recursive access paths were conservatively retained as a whole value.",
                            ir=self.nodes[node]["instruction_id"], requirement=req, blocking=False)
        seed = self.derivations[parent]["seed_goal_id"] if parent is not None else self._active_seed
        if parent is None and seed is None:
            raise ValueError("Every demand derivation requires an originating seed goal")
        # Keep distinct roots and unavailable actions. Other transfers depend
        # only on the requirement, actual node, range and precision.
        if parent is not None and seed not in self.unavailable_actions:
            seed = None
        key = _id("demand_", [node, n, req, seed, conservative, information_bound])
        if self._collect_controls is not None:
            self._collect_controls.add(key)
            parent = None  # Link these proof edges once all real uses are known.
        if key in self.derivations:
            row = self.derivations[key]
            _add_sorted(row["rules"], rule)
            if parent and parent != key:
                _add_sorted(row["parents"], parent)
            return
        # Node identities and their reaching versions are fixed at registration.
        self.derivations[key] = {"id": key, "node": self.nodes[node],
                                 **n, "requirement_id": req, "seed_goal_id": seed, "conservative": conservative,
                                 "rules": [rule], "parents": [parent] if parent and parent != key else []}
        if information_bound:
            self.derivations[key]["information_bound"] = True
        self.queue.append((key, node, n, req, conservative, seed))

    def _demand_sources(self, ref, ir, scope, req, parent, conservative, data_ids=None):
        guards = []
        nodes = self.resolve(ref, ir, scope, guards=guards)
        if data_ids is not None:
            selected = set(data_ids)
            nodes = [node for node in nodes if self.static_literal(self.nodes[node])
                     or selected.intersection(self.nodes[node]["data_ids"])]
        if data_ids is None or nodes:
            for guard in guards:
                self._case_control(ir, guard, req, parent, conservative, scope=scope)
        return nodes

    def emit_ref(self, ref, ir, scope, n, req, rule, parent=None, conservative=False, *, data_ids=None):
        nodes = self._demand_sources(ref, ir, scope, req, parent, conservative, data_ids)
        for node in nodes:
            wanted = n
            if self.nodes[node]["kind"] == "literal" and n.get("selector_ref"):
                # A constant has no selector-dependent producer to preserve.
                wanted = {field: value for field, value in n.items() if field != "selector_ref"}
            if data_ids is not None and self.nodes[node]["kind"] == "ir_input" and not self.static_literal(self.nodes[node]):
                wanted = {**n, "outcome_data_ids": sorted(set(data_ids).intersection(self.nodes[node]["data_ids"]))}
            self.emit(node, wanted, req, rule, parent, conservative or len(nodes) > 1)
        return bool(nodes)

    def static_literal(self, node):
        return node["kind"] == "literal" or (node["kind"] == "ir_input" and
            self.index.instructions[node["instruction_id"]]["inputs"][node["slot"]]["type"] == "literal")

    def _public_return_observers(self, ir, ref, information, requirement, parent, conservative, *,
                                 case_id=None, data_ids=None):
        # A local segment can return an unchanged input without any local producer.
        sources = set(self.resolve(ref, ir))
        selected = None if data_ids is None else set(data_ids)
        for observer in self.index.ir_operations[ir]:
            info = self.ops[observer]
            if not info["return_observation"] or info["scope"] is not None:
                continue
            if case_id is not None and (info.get("case") or {}).get("id") != case_id:
                continue
            for slot, (candidate, role) in self.slots(observer).items():
                if (role == "value" and sources.intersection(self.resolve(candidate, ir))
                        and (selected is None or selected.intersection(info["record"]["inputs"][slot]))):
                    self.input(observer, slot, information, requirement, "public_return_boundary", parent, conservative)

    def _selector_need(self, ir, operand, guard):
        return {**need(selector_demands.control_property(guard), guard["path"]),
                "selector_ref": selector_demands.reference(ir, operand, guard)}

    def _case_control(self, ir, guard, requirement, parent, conservative, rule="typed_case_selector",
                      *, data_ids=None, scope=None):
        ref = guard_operand(guard)
        return self.emit_ref(ref, ir, scope, self._selector_need(ir, ref, guard), requirement, rule,
                             parent, conservative, data_ids=data_ids)

    def input(self, key, slot, n, req, rule, parent, conservative=False, *, information_bound=None):
        self.emit(self.node_at("op_input", self.ops[key]["position"]["instruction_id"], key, slot),
                  n, req, rule, parent, conservative, information_bound=information_bound)

    def _observe(self, source, ir, scope, segment, n, req, parent, conservative):
        """Attach only observations emitted for the same real processing segment."""
        for key in self.observers[(ir, scope, segment)]:
            for slot, (ref, role) in self.slots(key).items():
                if role == "control":
                    continue
                if source in self.resolve(ref, ir, scope):
                    self.input(key, slot, n, req, "processing_boundary", parent, conservative)

    def _index_controls(self):
        """Reuse structural reachability. Each demand still supplies its own parent and seed."""
        expressions, branches, sources = defaultdict(list), defaultdict(list), defaultdict(list)
        for (ir, path), expr in self.expressions.items():
            if path and path[0] != "events":
                expressions[ir].append(expr)
        for info in self.ops.values():
            if info["spec"]["op"] == "branch":
                branches[info["position"]["instruction_id"]].append(info)
        for block, successors in self.index.successors.items():
            instructions = self.index.cfg["blocks"][block]["instructions"]
            if len(successors) < 2 or not instructions:
                continue
            control = instructions[-1]
            # A join can be reached through another arm. Only executed or
            # unresolved controllers can contribute dependencies at that join.
            if self.index.coverage.get(control["id"]) == "infeasible":
                continue
            source = control, expressions.get(control["id"], ()), branches.get(control["id"], ())
            for target in set().union(*(self.index.reachable[s] for s in successors)):
                sources[target].append(source)
        return sources

    def _controls(self, ir, req, parent):
        """Retain actual branch operands controlling a task-related position.

        Text conditions are not parsed. Keeping their declared operands is a
        conservative dependence, never a field-level Boolean proof.
        """
        demand = self.derivations[parent]
        unestablished = demand["conservative"] and demand["seed_goal_id"] in self.unavailable_actions
        target_block = self.index.ir_block[ir]
        seed = demand["seed_goal_id"]
        # Equal reflexive closures mean mutual reachability. Exactly the
        # same recorded exits can reach any use in this component.
        group = self.index.reachable[target_block], req, seed if seed in self.unavailable_actions else None, unestablished
        if group not in self._control_demands:
            self._collect_controls = set()
            try:
                self._emit_controls(target_block, req, parent, unestablished)
                self._control_demands[group] = self._collect_controls, set()
            finally:
                self._collect_controls = None
        self._control_demands[group][1].add(parent)

    def _link_controls(self):
        """Factor only edges with an actual two-hop path in this decision.

        Every use requires every control. If one control is itself a use,
        all uses reach it, and it reaches all controls. Choose after solving
        so the proof is independent of the worklist order.
        """
        for controls, uses in self._control_demands.values():
            via = min(controls & uses, default=None)
            for child in controls:
                parents = uses if via is None or child == via else {via}
                row = self.derivations[child]
                row["parents"] = sorted((parents | set(row["parents"])) - {child})
        self._control_demands.clear()

    def _emit_controls(self, target_block, req, parent, unestablished):
        for control, expressions, branches in self._control_sources.get(target_block, ()):
            dispatch = control.get("metadata", {}).get("outcome_dispatch")
            if dispatch is not None:
                self.outcomes.dispatch_controls(dispatch["producer"], target_block, req, parent, unestablished)
                continue
            if expressions:
                for expression in expressions:
                    self._control_expression(expression, control["id"], need("truth"), req, parent, unestablished)
                continue
            if branches:
                for info in branches:
                    selector = info["spec"].get("selector")
                    if selector:
                        self.input(info["key"], 0, self._selector_need(control["id"], info["spec"]["input"], selector),
                                   req, "typed_control_operand", parent, unestablished)
                        continue
                    prop = "truth" if info["spec"]["predicate"] == "truthy" else "cardinality"
                    self.emit_ref(info["spec"]["input"], control["id"], info["scope"], need(prop), req,
                                  "typed_control_operand", parent, unestablished)
                continue
            for i, operand in enumerate(control["inputs"]):
                if operand["type"] not in {"literal", "external_resource"}:
                    self.emit(self.node_at("ir_input", control["id"], slot=i), need(), req,
                              "control_operands_retained", parent, True)

    def _control_expression(self, expr, ir, n, req, parent, conservative=False):
        for ref, wanted in _expression_inputs(expr, n):
            self.emit_ref(ref, ir, None, wanted, req, "structured_control", parent, conservative)

    def expression(self, expr, info, n, req, parent, conservative=False, *, each=False):
        operands = {slot: actual for slot, (actual, _) in self.slots(info["key"]).items()}
        choice = None if each else _presence_witness(expr, operands, info["record"], self.index.data)
        for ref, demand in _expression_inputs(choice or expr, n):
            if each:
                demand = _prepend_need(demand, [{"kind": "each"}])
            exact = expression_slots(ref, operands)
            for slot in exact or expression_slots(ref, operands, include_alternatives=True):
                self.input(info["key"], slot, demand, req, "sufficient_alternative" if choice else "expression_reference",
                           parent, conservative or not exact or bool(choice))

    def _target_ops(self, target):
        ir, path = target.get("instruction_id"), tuple(target.get("operation_raw_path", target.get("raw_path", [])))
        if target["kind"] in {"input_use", "local_output"} and "operation_raw_path" not in target:
            path = path[:-2] if target["kind"] == "input_use" else path[:-1]
        return self.raw_ops.get((ir, path), [])

    def _resolve_reviews(self, requirements=()):
        """An independent complement needs an observation at this use, or an explicit empty use."""
        from skillflow.processing.contracts.ranges import covers, prefix
        from skillflow.propagation.backward.observations import selection_gaps, value_gaps
        fields = defaultdict(list)
        for goal in self.candidate["goals"]:
            if goal["preserve"] != "action":
                fields[target_key(goal["target"])].append(goal)
        reviews = defaultdict(lambda: defaultdict(list))
        selections = defaultdict(dict)
        for req, row in self.realizations.items():
            for index, review in enumerate(row.get("reviewed") or ()):
                key = target_key(review["target"])
                reviews[key][req].append(review)
                if review.get("selection"):
                    selections[req, key][target_key(review["path"])] = review["selection"]
                if review["remainder"] != "independent" or review.get("content") == "none" or review.get("known"):
                    continue
                if not any(covers(review["path"], g.get("path", [])) for g in fields.get(key, ())):
                    review["remainder"] = "unresolved"
                    self.diagnostic("unbound_content",
                        f"{req}/reviewed/{index} has no content observation within its scope. Its remainder stays open.",
                        review["target"]["instruction_id"], req, blocking=False)

        def open_remainder(req, target, path, code, reason, column=None):
            ir = target.get("instruction_id")
            if self.index.coverage.get(ir) not in RECORDED_COVERAGE:
                return
            if code == "observation_fact_gap":
                self.diagnostic(code, reason, ir, req, blocking=False)
            key = target_key(target)
            rows = reviews[key][req]
            if column:
                # An unpaired index cannot rule out the other positions. A
                # declared gap covering the candidates limits the scope.
                column = path + [{"kind": "each"} if type(p) is int else p for p in column[len(path):]]
                path = max((r["path"] for r in rows if r["remainder"] == "unresolved"
                            and covers(path, r["path"]) and covers(r["path"], column)), key=len, default=path)
            # A closed child would be subtracted from the open parent. A
            # named value covers its subtree, a column only its own scopes.
            narrower = [r for r in rows if r["path"] != path and covers(path, r["path"])
                        and not (code == "observation_fact_gap" and r.get("content") == "none")
                        and (not column or prefix(r["path"], column))]
            for row in narrower:
                if row["remainder"] == "independent":
                    row["remainder"] = "unresolved"
                    self.diagnostic(code, reason, ir, req, blocking=False)
            if any(r["remainder"] == "unresolved" and covers(r["path"], path) for r in rows):
                return
            if not any(covers(r["path"], path) for group in reviews[key].values() for r in group):
                return
            gap = dict(target=target, path=path, remainder="unresolved", reason=reason)
            owner = self.realizations[req]
            if owner.get("reviewed") is None:
                owner["reviewed"] = []
            owner["reviewed"].append(gap)
            rows.append(gap)
            self.diagnostic(code, reason, ir, req, blocking=False)

        for req, target, path, source, fact in value_gaps(self, fields, requirements):
            if fact:
                open_remainder(req, target, path, "observation_fact_gap",
                    f"{source} needs {fact[1]} for {fact[0]!r} at {path}. The current observations or "
                    "retention bound cannot establish that distinction for this recipient.")
                continue
            name = ".".join(p if isinstance(p, str) else "*" for p in path)
            open_remainder(req, target, path, "observation_scope_gap",
                           f"{source} names Value({name}). The selected properties do not establish that "
                           "the other members of this value are independent.")
        if requirements:
            structured = {r.id for r in requirements if getattr(r, "facts", None)}
            for req, target, path, column in selection_gaps(fields, selections, structured):
                open_remainder(req, target, path, "selection_evidence_gap",
                               f"Positional projections at {path} need a business selection and evidence "
                               "that this recipient can associate the values with their meaning.", column)

        # The solver and the encoder project this same complement. A review
        # under another promise or at another port cannot close a gap here.
        for port in reviews.values():
            for rows in port.values():
                closed = [r["path"] for r in rows if r["remainder"] == "independent"]
                for row in rows:
                    if row["remainder"] == "unresolved" and (holes := _closed_children(row["path"], closed)):
                        row["excluded_paths"] = holes

    def _purpose_ranges(self):
        """Index actual terminals. Reviews describe remaining uses, never values."""
        from skillflow.task.bindings import explicit_purposes
        if not explicit_purposes(self.realizations.values()):
            return {}
        ranges, delivered = {}, set()
        for sink in self.index.sinks:
            for key in self.index.sink_operations(sink):
                if self.ops[key]["generated"]:
                    # Internal visibility follows the segment's actual uses via _observe.
                    continue
                for slot in payload_input_indices(self.ops[key]["record"]):
                    ranges[key, slot] = []
                    delivered.update(self.ops[key]["record"]["inputs"][slot])
        for ir, instruction in self.index.instructions.items():
            if (instruction["opcode"] == "return" and instruction.get("metadata", {}).get("completion") != "throw"
                    and self.index.coverage.get(ir) != "infeasible"):
                for slot in range(len(instruction["inputs"])):
                    ranges[ir, slot] = []
        # An explicit Task input can be the source of an encoded delivery.
        # Include its open remainder only for a direct field computation
        # whose actual output version reached a payload.
        ports = {(t["instruction_id"], t["index"]) for g in self.candidate["goals"]
                 if (t := g["target"]).get("side") == "input"}
        for ir, slot in ports:
            if (ir, slot) in ranges:
                continue
            for key in self.index.ir_operations.get(ir, ()):
                info = self.ops[key]
                if (info["spec"]["op"] == "compute"
                        and {"kind": "input", "index": slot} in info["spec"]["inputs"]
                        and any(not delivered.isdisjoint(ids) for ids in info["record"]["outputs"])):
                    ranges[ir, slot] = []
                    break
        for row in self.realizations.values():
            for review in row.get("reviewed") or ():
                target = review["target"]
                ir = target["instruction_id"]
                if "operation_path" in target:
                    slot = target["slot"]["index"]
                    for key in self.raw_ops.get((ir, tuple(target["operation_path"])), ()):
                        if (key, slot) in ranges or self.ops[key]["spec"]["op"] == "compute":
                            ranges.setdefault((key, slot), []).append(review)
                elif self.index.coverage.get(ir) in RECORDED_COVERAGE:
                    # A pre-encoding field can be reviewed directly at a CFG
                    # input. Keep the review on that use, not every consumer
                    # of the same value or every slot of the encoder.
                    port = ir, target["index"]
                    ranges.setdefault(port, []).append(review)
                    # The review and the positive goal use the same occurrence map.
                    actual = getattr(self, "delivery_ports", {}).get(port)
                    if actual in ranges:
                        ranges[actual].append(review)
        return ranges

    def purpose_remainder(self, operation_id, input_index, path, *, instruction_id=None):
        """Return the Task-only review of a range, excluding all positive goals."""
        from skillflow.processing.contracts.ranges import covers, overlaps
        reviews = self.purpose_ranges.get((operation_id or instruction_id, input_index))
        if reviews is None:
            return None
        if any(r["remainder"] == "unresolved" and overlaps(r["path"], path)
               and not any(covers(p, path) for p in r.get("excluded_paths", ())) for r in reviews):
            return "unresolved"
        closed = any(r["remainder"] == "independent" and covers(r["path"], path) for r in reviews)
        return "independent" if closed else "unresolved"

    def _open_purposes(self):
        """Carry unreviewed siblings along the same edges as an actual goal."""
        if not self.purpose_ranges:
            return
        seeds, requested = defaultdict(list), defaultdict(list)
        for identity, goal in self.derivations.items():
            node = goal["node"]
            owner = node["operation_id"] or node["instruction_id"]
            if node["kind"] in {"op_input", "ir_input", "action"}:
                seeds[owner, node["slot"]].append(identity)
                if goal["property"] == "value" and not goal["conservative"] and not goal["excluded_paths"]:
                    requested[owner, node["slot"]].append(_full_path(goal))
        for (owner, slot), reviews in self.purpose_ranges.items():
            parents = seeds.get((owner, slot)) or seeds.get((owner, None))
            if not parents:
                continue
            node = (self.node_at("op_input", self.ops[owner]["position"]["instruction_id"], owner, slot)
                    if owner in self.ops else self.node_at("ir_input", owner, slot=slot))
            closed = [r["path"] for r in reviews if r["remainder"] == "independent"]
            opened = [(r["path"], r.get("excluded_paths", [])) for r in reviews if r["remainder"] == "unresolved"]
            values = requested[owner, slot]
            if [] not in closed and all(p for p, _ in opened):
                opened.append(([], closed))
            for path, holes in opened:
                if any(_covers_prefix(p, path) for p in values):
                    continue
                # A local residual follows the observation inside it, not an
                # unrelated first goal on a different part of this operand.
                parent = next((ref for ref in parents if _covers_prefix(path, _full_path(self.derivations[ref]))),
                              parents[0])
                gaps = holes + _closed_children(path, values)
                self.emit(node, need(path=path, excluded=gaps), self.derivations[parent]["requirement_id"],
                          "unreviewed_purpose", parent, conservative=True)

    def seed(self):
        from skillflow.task.targets import goal_target_capability
        requirement_ids = {r.id for r in self.task.requirements}
        goal_ids_by_requirement = defaultdict(set)
        for goal in self.candidate["goals"]:
            req, prop = goal["requirement_id"], goal["preserve"]
            goal_ids_by_requirement[req].add(goal["id"])
            self._active_seed = goal["id"]
            target = self.targets[target_key(goal["target"])]
            ir = target.get("instruction_id")
            if goal_target_capability(target, prop) is None:
                self.diagnostic("unbound_goal", "The selected target cannot carry this executable preservation property.", ir, req)
                continue
            if ir and self.index.coverage.get(ir) == "infeasible":
                # The checked propagation result proves this path inactive.
                # Keep its declared goal but do not look for a nonexistent
                # producer or claim its Task requirement has been fulfilled.
                self.diagnostic("inactive_goal", "This goal targets an instruction excluded by verified path conditions; no demand is seeded on this path.",
                                ir, req, blocking=False)
                continue
            goal_path = goal.get("path", [])
            each = bool(goal_path and isinstance(goal_path[0], dict) and goal_path[0].get("kind") == "each")
            n = need(prop, goal_path[1:] if each else goal_path, each=each)
            keys = self._target_ops(target)
            if prop == "action" and ir:
                evidence = self.unavailable_dependencies.evidence(goal, target)
                if evidence is not None:
                    diagnostic = self.diagnostic(evidence["code"], evidence["reason"], ir, req)
                    self.unavailable_actions[goal["id"]] = target
                    self.emit(self.node("action", ir=ir), n, req,
                              "unavailable_dependency:" + diagnostic, conservative=True)
                    if not keys:
                        continue
                elif target["kind"] != "instruction" and not keys:
                    self.diagnostic("inactive_goal", "The instruction was evaluated with no active occurrence of this selected operation. No action demand is seeded for the excluded occurrence.",
                                    ir, req, blocking=False)
                    continue
            if keys:
                self.bound_goals.add(req)
                for key in keys:
                    info = self.ops[key]
                    if prop == "action":
                        action = self.node("action", ir=ir, op=key)
                        self.emit(action, need("action"), req, "task_action",
                                  conservative=info["spec"]["op"] == "placeholder")
                        continue
                    if target["kind"] == "local_output" or target["kind"] == "operation":
                        node = self.node_at("op_output", ir, key, 0)
                    elif target["kind"] == "input_use":
                        raw_use = value_uses(info["typed"])[target["slot"]]
                        if info["spec"]["op"] == "build":
                            row = info["record"]["members"][raw_use.member_index]
                            actual_slot = row["when_input_index"] if raw_use.role == "control" else row["value_input_index"]
                        else:
                            actual_slot = target["slot"]
                        slots = [] if actual_slot is None else [actual_slot]
                        if not slots:
                            # A definitively omitted conditional value has no
                            # input slot. Its guard still belongs to the build.
                            continue
                        node = self.node_at("op_input", ir, key, slots[0])
                    else:
                        node = None
                    if goal.get("expected") is not None:
                        self._seed_expected(goal, info, node, n)
                    else:
                        self.emit(node, n, req, "task_value", conservative=goal.get("upper_bound", False))
                continue
            if target["kind"] in {"input", "output"} and ir:
                slot = int(target["raw_path"][-1])
                node = self.node_at("ir_input" if target["kind"] == "input" else "ir_output", ir, slot=slot)
                actual = n
                if goal.get("expected") is not None:
                    actual = self._seed_expected(goal, {"position": {"instruction_id": ir}, "scope": None, "key": None}, node, n)
                else:
                    self.emit(node, n, req, "task_operand", conservative=goal.get("upper_bound", False))
                # Mirror only the proven actual path on the matching payload slot.
                if actual is not None and target["kind"] == "input" and (ir, slot) in self.delivery_ports:
                    op, port = self.delivery_ports[ir, slot]
                    self.emit(self.node_at("op_input", ir, op, port), actual, req, "task_value",
                              conservative=goal.get("upper_bound", False))
                self.bound_goals.add(req)
            elif target["kind"] == "output_binding" and ir:
                output = target["output_index"]
                node = self.node_at("ir_output", ir, slot=output)
                if goal.get("expected") is not None:
                    self._seed_expected(goal, {"position": {"instruction_id": ir}, "scope": None, "key": None}, node, n)
                else:
                    self.emit(node, n, req, "task_output_binding", conservative=goal.get("upper_bound", False))
                self.bound_goals.add(req)
            elif prop == "action" and ir:
                self.emit(self.node("action", ir=ir), n, req, "task_action")
                for op_key in self.index.ir_operations.get(ir, []):
                    info = self.ops[op_key]
                    op = info["spec"]
                    possible = op["op"] == "placeholder" and op["kind"] == "effect"
                    if possible or (not info["generated"] and op["op"] in {"deliver", "receive", "read", "write"}):
                        self.emit(self.node("action", ir=ir, op=op_key), n, req,
                                  "task_action", conservative=possible)
                self.bound_goals.add(req)
            else:
                self.diagnostic("unbound_goal", "The selected target cannot carry this executable preservation property.", ir, req)
        if any(getattr(r, "facts", None) for r in self.task.requirements):
            from skillflow.propagation.backward.contracts import _query_facts
            self.contracts.query_facts = set(_query_facts(self))
        if len(self.candidate["goals"]) > 1:
            from skillflow.propagation.backward.observations import link_observations
            shared = link_observations(self.index.data, self.candidate["goals"], self.derivations)
            if shared:
                self.queue = deque(item for item in self.queue if item[0] not in shared)
        if any(r.observation for r in self.task.requirements):
            from skillflow.propagation.backward.observations import unmatched_calls
            for req, endpoint, sites, missing in unmatched_calls(self):
                for site in missing:
                    self.diagnostic("call_scope_candidate",
                        f"Action bound at {len(sites)} active sites for {endpoint}, including {sites[0]}. "
                        "Check whether the declared modes apply to the uncovered call here. "
                        "A shared endpoint alone cannot extend the obligation.", site, req, blocking=False)
        self._open_purposes()
        for req in sorted(requirement_ids):
            realization = self.realizations.get(req)
            if realization is None:
                raise ValueError("A Task requirement has no explicit realization record: " + req)
            if realization["status"] != "expressed" or realization["gaps"]:
                # Model bindings alone cannot certify a local scope. Unknown
                # effects (including order/count/prohibition gaps) are global.
                missing = " ".join(gap["reason"] for gap in realization["gaps"])
                self.diagnostic("requirement_expression_gap", "Unverified Task obligations. " + missing,
                                requirement=req)
            goals = goal_ids_by_requirement[req]
            only_located_failures = bool(goals) and goals <= self.unavailable_actions.keys()
            prior = any(r.get("known") and self.index.coverage.get(r["target"]["instruction_id"]) in RECORDED_COVERAGE
                        for r in realization.get("reviewed") or ())
            if req not in self.bound_goals and not prior and not realization.get("constraints") and not only_located_failures:
                reason = ("No declared goal applies on the recorded paths." if goals else
                          "No executable goal or constraint was declared. A source binding alone does not establish the required behavior.")
                self.diagnostic("unbound_requirement", reason, requirement=req)
        for issue in self.task.issues:
            if issue.resolution == "unresolved":
                self.diagnostic("task_source_issue", "The source retains an unresolved task ambiguity or conflict: " + issue.reason)
        self._active_seed = None

    def _seed_expected(self, goal, info, node, n):
        """Do not seed a wrong whole actual argument as an exact task value."""
        req, ir = goal["requirement_id"], info["position"]["instruction_id"]
        expected_nodes = self.resolve(goal["expected"], ir, info["scope"])
        expected_path = goal.get("expected_path", [])
        actual_ids = set(self.nodes[node]["data_ids"]) if node else set()
        sources = {d for src in expected_nodes for d in self.nodes[src]["data_ids"]}
        actual_path = None
        expected_relations = set().union(*(self.value_origins(src, expected_path) for src in expected_nodes))
        n = _expanded_need(n)
        actual_relations = self.value_origins(node, n["path"]) if node else set()
        known_literals = (actual_relations and expected_relations and
                          all(kind == "literal" for kind, _ in actual_relations | expected_relations))
        if actual_relations and actual_relations == expected_relations and (not known_literals or len(actual_relations) == 1):
            actual_path = n["path"]
        elif known_literals and actual_relations.isdisjoint(expected_relations):
            self.diagnostic("expected_literal_mismatch", "The supplied literal differs from the original Task value in JSON type or content.", ir, req, info["key"])
            for source in expected_nodes:
                self.emit(source, {**n, "path": expected_path, "excluded_paths": []}, req, "required_original_value")
            return
        elif actual_ids and actual_ids <= sources:
            actual_path = expected_path + n["path"]
            self.diagnostic("expected_relation_projection", "The actual argument is the containing value, while the Task requires an original field. The field demand does not establish that the current argument already has the required identity.",
                            ir, req, info["key"])
        elif actual_ids:
            matches = [self._part_of(d, sources, expected_path) for d in actual_ids]
            if all(matches):
                actual_path = n["path"]
        if actual_path is not None:
            self.emit(node, {**n, "path": actual_path}, req, "task_expected_relation")
        else:
            self.diagnostic("expected_relation_mismatch", "The actual value does not establish the Task's expected original-value relation.", ir, req, info["key"])
        for source in expected_nodes:
            self.emit(source, {**n, "path": expected_path, "excluded_paths": []}, req, "required_original_value")
        return {**n, "path": actual_path} if actual_path is not None else None

    def value_origins(self, node, path, seen=None):
        """Normalize exact symbolic copies/selections, without evaluating Data.

        This is an original-value correspondence check, not an input channel or
        an opaque-function equivalence proof. Optional absent members add no
        false value relationship; their presence is handled by build rules.
        """
        if node is None:
            return set()
        seen = set() if seen is None else set(seen)
        identity = (node, target_key(path))
        if identity in seen:
            return {identity}
        seen.add(identity)
        meta = self.nodes[node]
        ir, op_key = meta["instruction_id"], meta["operation_id"]
        kind = meta["kind"]
        if kind == "literal":
            return _literal_relation(meta["value"], path)
        if kind == "ir_input":
            operand = self.index.instructions[ir]["inputs"][meta["slot"]]
            if operand["type"] == "literal":
                return _literal_relation(operand["literal_value"], path) if "literal_value" in operand else set()
            if operand["type"] == "result":
                producer, slot = self.definitions[operand["identifier"]]
                return self.value_origins(self.node_at("ir_output", producer, slot=slot), path, seen)
        elif kind == "ir_output":
            binding = next((b for b in self.compiled["ir_semantics"].get(ir, {}).get("output_bindings", []) if b["output_index"] == meta["slot"]), None)
            if binding:
                return set().union(*(self.value_origins(n, path, seen) for n in self.resolve(binding["value"], ir)))
        elif kind == "op_input":
            info = self.ops[op_key]
            ref = self.slots(op_key)[meta["slot"]][0]
            return set().union(*(self.value_origins(n, path, seen) for n in self.resolve(ref, ir, info["scope"])))
        elif kind == "op_output":
            info = self.ops[op_key]
            op = info["spec"]
            refs = []
            if op["op"] == "select_part":
                refs = [(op["input"], op["path"] + path)]
            elif op["op"] == "compute":
                source = self.contracts.original_value(op_key, path)
                if source is not None:
                    slot, original = source
                    refs = [(op["inputs"][slot], original)]
            elif op["op"] == "build" and path:
                refs = [(m["value"], path[len(m["path"]):]) for m in op["parts"] if _may_prefix(m["path"], path)]
            elif op["op"] == "exclude_parts" and not any(_prefix(p, path) for p in op["paths"]):
                if path:
                    refs = [(op["input"], path)]
            elif op["op"] == "update_fields" and path:
                refs = [(m["value"], path[len(m["path"]):]) for m in op["updates"] if _prefix(m["path"], path)]
                if not refs and not any(_prefix(path, m["path"]) for m in op["updates"]):
                    refs = [(op["input"], path)]
            if refs:
                return set().union(*(self.value_origins(n, p, seen) for ref, p in refs for n in self.resolve(ref, ir, info["scope"])))
        return {identity}

    def _part_of(self, data_id, bases, path, seen=None):
        # Content/part identity is used for checking an expected relation only;
        # it never creates a producer or a receiver input channel.
        seen = set() if seen is None else seen
        if data_id in seen:
            return False
        seen.add(data_id)
        if not path and data_id in bases:
            return True
        data = self.index.data[data_id]
        origin = data["origin"]
        parent, subpath = origin.get("part_of"), origin.get("path")
        if parent and subpath and len(subpath) <= len(path) and subpath == path[-len(subpath):]:
            return self._part_of(parent, bases, path[:-len(subpath)], seen)
        return False

    def yield_versions(self, instance):
        """A guarded member yield is an identity view of the selected value."""
        pending = list(instance.get("yielded", []))
        versions = set()
        while pending:
            identity = pending.pop()
            if identity in versions:
                continue
            versions.add(identity)
            content = self.index.data[identity]["content"]
            options = ([v["content"] for v in content["variants"]] if content["form"] == "loop_summary"
                       else [content])
            pending.extend(v["base"] for v in options if v["form"] == "selection" and not v["path"])
        return versions

    def step(self, key, node, n, req, conservative, seed):
        self._active_seed = seed
        meta = self.nodes[node]
        kind, ir, op_key = meta["kind"], meta["instruction_id"], meta["operation_id"]
        if op_key and kind in {"action", "op_output", "op_input"}:
            guard = (self.ops[op_key].get("case") or {}).get("guard")
            if guard:
                self._case_control(ir, guard, req, key, conservative, scope=self.ops[op_key]["scope"])
        if ir:
            self._controls(ir, req, key)
        # A retained effect or constant return can require the call's signature
        # even if the body never reads any of the arguments.
        if self.call_signatures and ir and (kind == "action" or
                (kind == "ir_output" and self.index.instructions[ir]["opcode"] == "local_return")):
            path = tuple(self.index.instructions[ir]["metadata"].get("call_path", ()))
            for depth in range(1, len(path) + 1):
                caller = self.call_signatures.get(path[:depth])
                for ref, wanted, uncertain in self.formal_demands.get(caller, ()):
                    self.emit_ref(ref, caller, None, wanted, req, "local_signature", key, uncertain)
        if kind == "ir_output" or (kind == "ir_input" and {"task_operand", "task_expected_relation"}.intersection(self.derivations[key]["rules"])):
            for ref, wanted, uncertain in self.formal_demands.get(ir, ()):
                self.emit_ref(ref, ir, None, wanted, req, "local_signature", key, uncertain)
        # A read reaches the stored operand directly. Keeping that value
        # requires the same address and write options as keeping the action.
        write_value = (kind == "op_input" and self.ops[op_key]["spec"]["op"] == "write"
                       and meta["slot"] in payload_input_indices(self.ops[op_key]["record"]))
        if op_key is not None and (kind in {"action", "op_output"} or write_value):
            self._location_identity_inputs(op_key, req, key, conservative)
            if self.ops[op_key]["spec"].get("controls"):
                for slot, (_, role) in self.slots(op_key).items():
                    if role == "control":
                        self.input(op_key, slot, need(), req, "write_control", key, conservative)
        if kind == "literal":
            return
        if kind == "element":
            from skillflow.propagation.backward.overlap import unstable_collection_offsets
            instance = self.index.records[ir]["events"][meta["scope"][0]]["instances"][meta["scope"][1]]
            selected = instance.get("selector")
            member = selected if type(selected) is int and not unstable_collection_offsets(self.index.data, meta["collection"]) else {"kind": "each"}
            self.emit_ref(meta["reference"], ir, None, _prepend_need(n, [member]), req, "same_element", key, conservative)
            self.emit_ref(meta["reference"], ir, None, need("shape"), req, "iteration_shape", key, conservative)
            return
        if kind == "collection_output":
            n = _expanded_need(n)
            # A map preserves membership/count, not the source members' contents.
            collection_need = need(n["property"] if not n["path"] and not n["each"]
                                   and n["property"] in {"presence", "cardinality"} else "shape")
            self.emit_ref(meta["reference"], ir, None, collection_need, req, "map_membership", key, conservative)
            if not n["path"] and not n["each"] and n["property"] in {"presence", "cardinality"}:
                return
            events = self.index.records.get(ir, {}).get("events", [])
            if meta["event_index"] >= len(events):
                self.diagnostic("missing_collection_record", "A demanded collection has no evaluated yield record; no member values are supplied.", ir, req)
                return
            event = events[meta["event_index"]]
            for number, instance in enumerate(event.get("instances", [])):
                selected = instance.get("selector")
                from skillflow.propagation.backward.overlap import unstable_collection_offsets
                filtered = unstable_collection_offsets(self.index.data, instance["collection"])
                demand = n
                member_selected = bool(n["path"] and n["path"][0] == {"kind": "each"})
                if n["path"] and (type(n["path"][0]) is int or member_selected):
                    if not filtered and type(selected) is int and selected != n["path"][0]:
                        if not member_selected:
                            continue
                    member_path = [selected if type(selected) is int and not filtered else {"kind": "each"}]
                    if any(_covers_prefix(p, member_path) for p in n["excluded_paths"]):
                        continue
                    exclusions = [p for p in n["excluded_paths"] if not (
                        member_path == [{"kind": "each"}] and p and type(p[0]) is int)]
                    demand = {**n, "path": n["path"][1:],
                              "excluded_paths": _below(exclusions, member_path)}
                scope = (meta["event_index"], number)
                yielded = self.yield_versions(instance)
                for source in self._demand_sources(meta["yield_reference"], ir, scope, req, key, conservative):
                    ids = set(self.nodes[source]["data_ids"])
                    if not ids or ids & yielded:
                        self.emit(source, demand, req, "map_yield", key,
                                  conservative or (filtered or type(selected) is not int) and bool(n["path"])
                                  and (not member_selected or exclusions != n["excluded_paths"]))
            return
        if kind == "ir_input":
            operand = self.index.instructions[ir]["inputs"][meta["slot"]]
            if operand["type"] == "result":
                definition, index = self.definitions[operand["identifier"]]
                output = self.node_at("ir_output", definition, slot=index)
                wanted = {k: v for k, v in n.items() if k != "outcome_data_ids"}
                if (definition, index) in self.outcomes.slots:
                    consumed = set(n.get("outcome_data_ids", meta["data_ids"]))
                    bound, untraceable = self.outcomes.partition_versions(consumed, self.nodes[output]["data_ids"])
                    if untraceable:
                        self.outcomes.unavailable(definition, req, key,
                            f"Some result versions consumed at {ir} do not identify a recorded protected outcome.")
                    if bound:
                        wanted["outcome_data_ids"] = bound
                    elif consumed:
                        return
                    else:
                        conservative = True
                elif (definition, index) in self._merge_results:
                    # A later guard can restrict a consumer to some predecessor versions.
                    produced = self.nodes[output]["data_ids"]
                    consumed = n.get("outcome_data_ids", meta["data_ids"])
                    if produced != consumed:
                        selected, unknown = self.outcomes.partition_versions(consumed, produced)
                        if unknown or not selected:
                            conservative = True
                        elif selected != produced:
                            wanted["outcome_data_ids"] = selected
                self.emit(output, wanted, req, "cfg_result_use", key, conservative)
            elif operand["type"] not in {"literal", "external_resource"}:
                if seed in self.unavailable_actions and conservative:
                    self.unavailable_dependencies.context_operand(ir, meta["slot"], n, req, key)
                    return
                locations = self._operand_locations.get((ir, "input", meta["slot"]), ())
                for location in locations:
                    writes = {write for write in self.index.entry_writes.get(ir, {}).get(location, ())
                              if self.index.match_views(set(meta["data_ids"]), self.index.written_values(write, location))}
                    for write in writes:
                        info = self.ops[write]
                        if info["spec"]["op"] == "placeholder":
                            self._placeholder_inputs(write, n, req, key)
                        elif info["spec"]["mode"] != "delete":
                            weak = any(c["update"] == "weak" for c in info["record"]["changes"])
                            uncertain = weak or len(writes) > 1 or info["spec"]["mode"] == "append"
                            self.input(write, 0, n if info["spec"]["mode"] == "replace" else need(), req,
                                       "context_reaching_write", key, conservative or uncertain,
                                       information_bound=False if uncertain else None)
                            if info["spec"]["mode"] == "append":
                                self.diagnostic("append_prior_content", "A required context append includes prior content; only its added payload is attached to the save sink.", ir, req, write)
            return
        if kind == "ir_output":
            if (ir, meta["slot"]) in self.outcomes.slots:
                self.outcomes.transfer(ir, meta["slot"], n, req, key, conservative)
                return
            binding = next((b for b in self.compiled["ir_semantics"].get(ir, {}).get("output_bindings", []) if b["output_index"] == meta["slot"]), None)
            if (seed in self.unavailable_actions and conservative
                    and self.unavailable_dependencies.has_incomplete_execution(ir)):
                self.unavailable_dependencies.output(ir, binding, n, req, key)
                if not meta["data_ids"]:
                    return
            if binding is None:
                self.diagnostic("missing_output_binding", "A required public result has no transfer binding.", ir, req)
            else:
                self.emit_ref(binding["value"], ir, None, n, req, "public_result", key, conservative)
                observed = {k: v for k, v in n.items() if k != "outcome_data_ids"}
                self._public_return_observers(ir, binding["value"], observed, req, key, conservative)
            return
        if kind == "action":
            if not op_key and conservative and seed in self.unavailable_actions:
                self.unavailable_dependencies.action(ir, self.unavailable_actions[seed], req, key)
            if op_key:
                info = self.ops[op_key]
                contract = self.contracts.entry(op_key)
                boundary = self.compiled["locations"].get(info["spec"].get("target"), {})
                if info["spec"]["op"] == "placeholder":
                    self._placeholder_inputs(op_key, n, req, key)
                elif (info["spec"]["op"] == "receive" and self.contracts._compiled
                      and (requests := self.contracts.request_keys(op_key))):
                    for request in requests:
                        self.emit(self.node("action", ir=ir, op=request), need("action"), req, "required_acquisition", key, conservative)
                elif contract is not None:
                    self._contract_transfer(op_key, need() if contract["kind"] == "compute" else need("action"), req, key, conservative)
                elif (info["spec"]["op"] == "deliver" and not info["generated"]
                      and boundary.get("kind") in {"tool", "remote"} and self.slots(op_key)):
                    self._contract_transfer(op_key, need("action"), req, key, conservative)
            if op_key and self.ops[op_key]["scope"] is not None:
                info = self.ops[op_key]
                collection = self.compiled["ir_semantics"][ir]["events"][info["scope"][0]]["collection"]
                self.emit_ref(collection, ir, None, need("shape"), req, "required_iteration", key, conservative)
            return
        info = {**self.ops[op_key], "key": op_key}
        scope = info["scope"]
        if kind == "op_input":
            ref, role = self.slots(op_key)[meta["slot"]]
            sources = self._demand_sources(ref, ir, scope, req, key, conservative)
            if len(sources) > 1 and meta["data_ids"]:
                producers = {v for source in sources for v in self.nodes[source]["data_ids"]}
                selected, unknown = self.outcomes.partition_versions(meta["data_ids"], producers)
                if not unknown:
                    sources = [s for s in sources if not self.nodes[s]["data_ids"]
                               or set(selected).intersection(self.nodes[s]["data_ids"])]
            for source in sources:
                uncertain = conservative or len(sources) > 1
                self.emit(source, n, req, "actual_operand", key, uncertain)
                if info["spec"]["op"] != "placeholder" and not info["generated"] and info["mode"] != "local":
                    self._observe(source, ir, scope, info["segment"], n, req, key, uncertain)
            # Retain an observation's guard separately from its payload.
            if info["spec"].get("when") is not None and role != "control":
                for slot, (_, slot_role) in self.slots(op_key).items():
                    if slot_role == "control":
                        self.input(op_key, slot, need("truth"), req, "conditional_observation", key, conservative)
            return
        # A required acquired/returned value traverses its real observation;
        # internal local inputs do not inherit a return observation by Data ID.
        self._observe(node, ir, scope, info["segment"], n, req, key, conservative)
        op = info["spec"]
        operation = op["op"]
        expression = self.expressions.get((ir, info["raw_op"]))
        if operation == "placeholder":
            self._placeholder_inputs(op_key, n, req, key)
        elif operation == "merge":
            selected = n.get("outcome_data_ids")
            sources = _merge_sources(info["record"], op["incoming"], self.index.ir_block[ir], selected)
            wanted = {k: v for k, v in n.items() if k != "outcome_data_ids"}
            slots = list(self._incoming_slots(info, n))
            for slot in slots:
                if selected and sources and slot not in sources:
                    continue
                exact = sources.get(slot, len(slots) == 1)
                self.input(op_key, slot, wanted, req, "incoming_value", key, conservative or not exact)
        elif operation == "member":
            self.input(op_key, 0, _prepend_need(n, [{"kind": "each"}]), req, "loop_member", key, conservative)
            self.input(op_key, 0, need("shape"), req, "loop_membership", key, conservative)
        elif operation == "append":
            self._append(info, n, req, key, conservative)
        elif operation == "select_part":
            from skillflow.propagation.forward.selectors import selector_outcomes
            versions = info["record"]["inputs"][0]
            selector = {"tests": [{"kind": "missing"}], "path": op["path"]}
            if op.get("on_missing") is not None and versions and all(
                    selector_outcomes(self.index.data, v, selector) == {0} for v in versions):
                self.input(op_key, 0, need("presence", op["path"]), req, "default_on_missing", key, conservative)
            else:
                self.input(op_key, 0, _prepend_need(n, op["path"]), req, "selected_path", key, conservative)
        elif operation == "exclude_parts":
            remaining = cut(_expanded_need(n), op["paths"])
            if remaining is None:
                self.diagnostic("excluded_requirement", "A required path has been explicitly removed.", ir, req, op_key)
            else:
                self.input(op_key, 0, remaining, req, "remaining_content", key, conservative)
        elif operation == "update_fields":
            n = _expanded_need(n)
            for slot, update in enumerate(op["updates"], 1):
                path = update["path"]
                if any(_covers_prefix(p, path) for p in n["excluded_paths"]):
                    continue
                if _may_prefix(path, n["path"]):
                    if n["property"] != "presence" or len(n["path"]) > len(path):
                        self.input(op_key, slot, {**n, "path": n["path"][len(path):],
                                                 "excluded_paths": _below(n["excluded_paths"], path)}, req, "updated_value", key, conservative)
                elif _may_prefix(n["path"], path) and n["property"] == "value":
                    self.input(op_key, slot, need(excluded=_below(n["excluded_paths"], path)), req, "updated_descendant", key, conservative)
            # An overwritten path is absent from the base even after many
            # loop turns. Subtract ranges, never append the history of writes.
            remaining = cut(n, [x["path"] for x in op["updates"]])
            if remaining is not None:
                self.input(op_key, 0, remaining, req, "unchanged_content", key, conservative)
        elif operation == "build":
            self._build(info, n, req, key, conservative)
        elif operation == "filter_items":
            n = _expanded_need(n)
            # A subset view has no source-to-result offset table. Index k can
            # come from any surviving item, never necessarily input[k].
            indexed = bool(n["path"] and type(n["path"][0]) is int)
            if indexed:
                n["path"][0] = {"kind": "each"}
            n["excluded_paths"] = [p for p in n["excluded_paths"] if p and p[0] == {"kind": "each"}]
            self.input(op_key, 0, n, req, "selected_members", key, conservative or indexed)
            self.input(op_key, 0, need("shape"), req, "filter_shape", key, conservative)
            if expression:
                self.expression(expression, info, need("truth"), req, key, conservative, each=True)
            else:
                self.input(op_key, 0, need(each=True), req, "opaque_predicate", key, True)
        elif operation == "compute":
            if expression:
                self.expression(expression, info, n, req, key, conservative)
            else:
                self._contract_transfer(op_key, n, req, key, conservative)
        elif operation == "receive":
            has_contract = self.contracts.entry(op_key) is not None
            requests = self.contracts.request_keys(op_key)
            # Paired calls have one real payload. Its interface minimum is
            # transferred by the action. Result requirements use those same
            # request slots, never the duplicated arguments on the response.
            paired = requests and self.contracts._compiled
            if not paired and (has_contract or self.slots(op_key)):
                self._contract_transfer(op_key, n, req, key, conservative)
            for request in requests:
                self.emit(self.node("action", ir=ir, op=request), need("action"), req, "required_acquisition", key, conservative)
                entry = self.contracts.entry(request)
                if paired and entry and entry["contract"]["inputs"]:
                    self._contract_transfer(request, n, req, key, conservative)
        elif operation == "read":
            writes = {link["source"] for i in self.index.incoming.get(op_key, ())
                      if (link := self.index.links[i])["kind"] == "saved_read"}
            for write in writes:
                if self.ops[write]["spec"]["op"] == "placeholder":
                    self._placeholder_inputs(write, n, req, key)
                    continue
                mode = self.ops[write]["spec"]["mode"]
                if mode == "append":
                    self.input(write, 0, need(), req, "append_dependency", key, True)
                    self.diagnostic("append_prior_content", "Required appended storage also depends on prior content; only the current payload is this sink's exposure.", ir, req, write)
                elif mode != "delete":
                    weak = any(c["update"] == "weak" for c in self.ops[write]["record"]["changes"])
                    self.input(write, 0, n, req, "reaching_write", key, conservative or weak or len(writes) > 1,
                               information_bound=False if weak else None)

    def _incoming_slots(self, info, n):
        """Only discard versions proven incapable of supplying the requested member."""
        from skillflow.propagation.facts.presence import range_presence
        path = _full_path(n)
        # String length and indexed reads do not imply an object.
        member = bool(path and type(path[0]) is str and path[0] != "length")
        for slot, (ref, _) in self.slots(info["key"]).items():
            versions = info["record"]["inputs"][slot]
            if not versions:
                continue
            if member:
                if all(range_presence(self.index.data, v, path[:1]) == "invalid" for v in versions):
                    continue
                if ref["kind"] == "input":
                    ir = info["position"]["instruction_id"]
                    operand = self.index.instructions[ir]["inputs"][ref["index"]]
                    if operand["type"] == "result":
                        if self._scalar_projections is None:
                            self._scalar_projections = selector_demands.scalar_projections(self)
                        if operand["identifier"] in self._scalar_projections:
                            continue
            yield slot

    def _append(self, info, n, req, parent, conservative):
        """Demand the selected old or contributed member, never all payloads."""
        from skillflow.propagation.backward.constraints.control import collection_size
        n = _expanded_need(n)
        old_ids = info["record"]["inputs"][0]
        sizes = {collection_size(self.index.data, value) for value in old_ids}
        size = next(iter(sizes)) if len(sizes) == 1 else None
        path = n["path"]
        key = info["key"]
        if not path and n["property"] in {"presence", "cardinality", "shape"}:
            self.input(key, 0, n, req, "accumulation_structure", parent, conservative)
            if info["spec"]["mode"] == "items":
                self.input(key, 1, n, req, "contribution_structure", parent, conservative)
            return
        selected = path[0] if path else None
        known_index = type(selected) is int and size is not None
        unknown_index = type(selected) is int and size is None
        if not known_index or selected < size:
            self.input(key, 0, n, req, "accumulated_content", parent, conservative or unknown_index)
        if known_index and selected < size:
            return
        if type(selected) is int:
            self.input(key, 0, need("cardinality"), req, "accumulation_structure", parent, conservative)
        if info["spec"]["mode"] == "item":
            if known_index and selected != size:
                return
            # An exclusion at one output offset cannot cover every possible
            # appended position. A demand for a specific index fixes it too.
            offset = size if size is not None else selected
            marker = [offset if type(offset) is int else {"kind": "each"}]
            excluded = [p for p in n["excluded_paths"] if _covers_prefix(p[:1], marker)]
            if any(len(p) <= 1 for p in excluded):
                return
            self.input(key, 1, {**n, "path": path[1:] if path else [],
                "excluded_paths": [p[1:] for p in excluded]},
                req, "accumulation_yield", parent, conservative or unknown_index)
        else:
            suffix = path[1:] if path else []
            shifted = [selected - size, *suffix] if known_index else ([{"kind": "each"}, *suffix] if path else [])
            # Unknown prior length cannot justify translating concrete output
            # exclusions into a particular contribution's local index.
            excluded = [p for p in n["excluded_paths"] if p and p[0] == {"kind": "each"}]
            if size is not None:
                excluded.extend([p[0] - size, *p[1:]] for p in n["excluded_paths"]
                                if p and type(p[0]) is int and p[0] >= size)
            self.input(key, 1, {**n, "path": shifted, "excluded_paths": excluded},
                req, "accumulation_items", parent, conservative or unknown_index)

    def _build(self, info, n, req, parent, conservative):
        n = _expanded_need(n)
        if n.get("selector_ref") and not n["path"]:
            return  # build fixes the root container kind even when all conditional fields are absent.
        for member, row in zip(info["spec"]["parts"], info["record"]["members"]):
            path = member["path"]
            if n["path"] and not (_may_prefix(path, n["path"]) or _may_prefix(n["path"], path)):
                continue
            if any(_covers_prefix(p, path) for p in n["excluded_paths"]):
                continue
            if row["when_input_index"] is not None:
                self.input(info["key"], row["when_input_index"], need("truth"), req, "member_presence", parent, conservative)
            slot = row["value_input_index"]
            if slot is None:
                continue
            # The built container's membership is known from its members, but
            # a member's nested membership/size still depends on the value.
            # In particular count(build({rows: x}).rows) needs count(x).
            inside_member = _may_prefix(path, n["path"])
            if n.get("selector_ref") and not inside_member:
                continue  # Conditional membership above is sufficient for a constructed prefix.
            if n["property"] == "presence" and (not inside_member or path == n["path"]):
                continue
            if n["property"] in {"cardinality", "shape"} and not inside_member:
                continue
            remainder = n["path"][len(path):] if inside_member else []
            self.input(info["key"], slot, {**n, "path": remainder,
                                          "excluded_paths": _below(n["excluded_paths"], path)},
                       req, "constructed_member", parent, conservative)

    def solve(self, *, queue_order="fifo"):
        if queue_order not in {"fifo", "lifo"}:
            raise ValueError("Unsupported demand queue order")
        self.seed()
        while self.queue:
            args = self.queue.popleft() if queue_order == "fifo" else self.queue.pop()
            self.step(*args)
        for d in self.index.diagnostics:
            self.diagnostic("upstream_diagnostic", d.get("reason", str(d)), d.get("instruction_id"),
                            affected=d.get("affected_instruction_ids"))
        for ir, state in self.index.coverage.items():
            if state != "infeasible" and state not in RECORDED_COVERAGE:
                self.diagnostic("upstream_coverage", "Upstream propagation has not established this instruction's execution; coverage: " + state + ".", ir)
        impacts = processing_impacts(self.index.cfg, self.compiled)
        for gap in self.compiled.get("processing_gaps", []):
            if self.index.coverage[gap["instruction_id"]] == "infeasible":
                continue
            from skillflow.processing.contracts.limitations import gap_id
            identity = gap_id(gap)
            self.diagnostic("processing_gap", identity + ": " + gap["reason"], gap["instruction_id"],
                            affected=impacts[identity])
        self._link_controls()
        from skillflow.propagation.backward.assessments import (
            build_input_assessments, derivation_problem_refs,
        )
        problems = derivation_problem_refs(self)
        sinks = self._sinks(problems)
        input_assessments, input_findings = build_input_assessments(self, sinks=sinks, problem_refs=problems)
        from skillflow.propagation.facts.validation import declared_boundary_coverage
        unresolved = [row["boundary"] for row in declared_boundary_coverage(self.compiled, self.index.sinks, self.index.coverage)
                      if row["status"] == "unresolved"]
        # Coverage quotes the immutable declaration. The effective complement
        # is a decision on this run's goals, recorded by unbound_content.
        declared = {r["requirement_id"]: r for r in self.compiled["realizations"]}
        return {"schema_version": "skillflow-demand-v15",
                "status": "partial" if any(d["blocking"] for d in self.diagnostics.values()) else "complete",
                "goals": deepcopy(self.candidate["goals"]),
                "traceability": self._traceability(),
                "derivations": {k: {field: deepcopy(value) for field, value in self.derivations[k].items()
                                    if field != "id"} for k in sorted(self.derivations)},
                "sinks": sinks,
                "input_assessments": input_assessments,
                "input_findings": input_findings,
                "input_contract_review_sha256": (self.contracts.receipt or {}).get("receipt_sha256"),
                "diagnostics": [self.diagnostics[k] for k in sorted(self.diagnostics)],
                "coverage": {"requirements": {r.id: {
                    **{k: deepcopy(v) for k, v in declared[r.id].items() if k != "constraints"},
                    "goal_ids": [g["id"] for g in self.candidate["goals"] if g["requirement_id"] == r.id],
                    "constraint_ids": [c["constraint_id"] for c in self.annotation["mapping"]["constraints"]
                                       if c["requirement_id"] == r.id],
                    "has_applicable_goal": r.id in self.bound_goals} for r in self.task.requirements},
                             "sinks": len(sinks), "expected_sinks": len(self.index.sinks),
                             **({"unresolved_boundaries": unresolved} if unresolved else {}),
                             "upstream": deepcopy(self.index.coverage)}}

    def _traceability(self):
        """Generated linkage; no model-authored duplicate requirement prose."""
        mappings = {row["goal_id"]: row for row in self.annotation["mapping"]["goals"]}
        canonical_goals = {goal["id"]: goal for goal in self.compiled["demands"]}
        from skillflow.propagation.backward.index import seed_projection
        owners, by_seed = seed_projection(
            ((key, row.get("derived_goal_id") or row["seed_goal_id"], row["parents"])
             for key, row in self.derivations.items()),
            shared=((r["derived_goal_id"], r["parents"][0]) for r in self.derivations.values()
                    if "shared_observation" in r["rules"]))
        for key, row in self.derivations.items():
            row["seed_goal_id"] = owners[key]
        rows = []
        for requirement in self.task.requirements:
            req = requirement.id
            seeds = []
            for goal in self.candidate["goals"]:
                if goal["requirement_id"] != req:
                    continue
                seed = goal["id"]
                mapping = mappings.get(seed) if canonical_goals.get(seed) == goal else None
                if mapping is None:
                    # Explicit offline candidate can differ from model demands.
                    raw_pointer = None
                else:
                    raw_pointer = mapping["raw_pointer"]
                derivations = sorted(by_seed.get(seed, ()))
                seeds.append({"goal_id": seed, "raw_pointer": raw_pointer, "derivation_ids": derivations})
            rows.append({"requirement_id": req,
                "seeds": seeds})
        return {"task_ref": deepcopy(self.compiled["task_ref"]), "requirements": rows}

    def _sinks(self, ancestry=None):
        from skillflow.propagation.backward.assessments import derivation_problem_refs
        if ancestry is None:
            ancestry = derivation_problem_refs(self)
        by_operation = defaultdict(list)
        for key, row in self.derivations.items():
            node = row["node"]
            if node["kind"] in {"action", "op_input"}:
                by_operation[node["operation_id"]].append((key, node))
        result = []
        for boundary in self.index.sinks:
            keys = self.index.sink_operations(boundary)
            slots = {k: payload_input_indices(self.ops[k]["record"]) for k in keys}
            ids = [k for op in slots for k, node in by_operation[op]
                   if node["kind"] == "action" or node["slot"] in slots[op]]
            payload = [{"operation_id": k, "position": self.ops[k]["position"],
                        "inputs": deepcopy(payload_inputs(self.ops[k]["record"])),
                        **({"alternatives": payload_alternatives(self.ops[k]["record"])}
                           if self.ops[k]["record"].get("alternatives") else {})} for k in keys]
            sliced = self.index.slice(boundary)
            relevant = set(sliced["usage_context"]["instructions"])
            relevant.update(self.ops[k]["position"]["instruction_id"] for k in sliced["backward_slice"]["operations"])
            contract_limits = set().union(*(ancestry[i] for i in ids))
            limits = sorted(k for k, d in self.diagnostics.items() if d["blocking"] and (
                k in contract_limits if d["code"].startswith("input_contract_") else field_limit(self.contracts.receipt, d, relevant,
                            scoped_instructions=sliced["usage_context"]["instructions"])))
            established = [k for k in ids if not self.derivations[k]["conservative"]]
            conservative = [k for k in ids if self.derivations[k]["conservative"]]
            ranges = []
            for op_key in keys:
                record = self.ops[op_key]["record"]
                for slot in slots[op_key]:
                    data_ids = record["inputs"][slot]
                    demands = [self.derivations[k] for k in ids if self.derivations[k]["node"]["kind"] == "op_input"
                               and self.derivations[k]["node"]["operation_id"] == op_key and self.derivations[k]["node"]["slot"] == slot]
                    if not demands:
                        ranges.append({"operation_id": op_key, "input_index": slot, "data_ids": data_ids,
                                       "description": "No payload demand was established at this boundary; this is not a deletion certificate.",
                                       "scope": "whole_slot"})
                    elif not any(d["property"] == "value" and not d["path"] and not d["excluded_paths"] for d in demands):
                        ranges.append({"operation_id": op_key, "input_index": slot, "data_ids": data_ids,
                                       "description": "Requirements constrain only the listed information properties. Preserve structure and all listed demands; no replacement execution was verified.",
                                       "scope": "outside_listed_properties"})
            result.append({"id": _id("sink_", boundary), "boundary": deepcopy(boundary),
                           "actual_payload": payload,
                           "related_requirements": sorted({self.derivations[k]["requirement_id"] for k in ids}),
                           "demanded_information": sorted(established), "conservative_retention": sorted(conservative),
                           "unestablished_ranges": ranges, "limitations": limits})
        return sorted(result, key=lambda s: s["id"])

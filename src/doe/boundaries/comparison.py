"""Read-only content tracking and property-aware sink comparisons.

Content edges carry original information. Dependency edges carry influence.
They are deliberately distinct, including when both lead to the same sink."""
from __future__ import annotations

from collections import defaultdict, deque
from copy import copy, deepcopy

from skillflow.common.llm.recording import canonical_sha256
from skillflow.processing.units.paths import element_scope_path, semantics_path
from skillflow.propagation.backward.contracts import field_limit
from skillflow.propagation.backward.overlap import comparison_limitations, demand_overlap, mapped_selector
from skillflow.propagation.data import is_definitely_empty_collection
from skillflow.propagation.facts.coverage import RECORDED_COVERAGE
from skillflow.propagation.facts.fields import (
    _expression_influence, _expression_uses, _opaque_updates, field_edges, field_signals,
)
from skillflow.propagation.facts.index import _id
from skillflow.propagation.facts.presence import range_presence
from skillflow.propagation.facts.ranges import cut, dominates, embed, select
from skillflow.propagation.forward.conditions import payload_input_indices


def equivalent_entry_declarations(engine, declarations):
    """Only an identified, unversioned external root may share a classification.

    A grouped root is intrinsic to the single Data value before any access.
    Event-produced values, ambiguous alternatives, members, unreachable sites,
    and distinct classifications/evidence retain their own identities.
    """
    groups = defaultdict(list)
    for identity, row in declarations.items():
        declaration = row["declaration"]
        if (declaration.get("source_entry_applicability") != "source_field" or row["scope_path"]
                or engine.index.coverage.get(row["instruction_id"]) not in RECORDED_COVERAGE):
            continue
        # Match the same ingress versions that seed() can actually classify.
        # An internal write carries influence through its own content edges.
        refs = {data for node in engine.resolve(declaration["value"], row["instruction_id"])
                for data in engine.nodes[node]["data_ids"]
                if engine.index.data[data]["origin"].get("acquired_from") == declaration["source_entry_location"]}
        if len(refs) != 1:
            continue
        root = next(iter(refs))
        origin = engine.index.data[root]["origin"]
        if origin.get("at") is not None or origin.get("part_of") or origin.get("inputs"):
            continue
        # This applies only to an actual identified pre-existing root. Explicit
        # intrinsic evidence covers its field before any of the cited reads.
        # Access-specific declarations retain their exact occurrence.
        excluded = {"value", "source_access_id", "source_entry_context"}
        signature = [root, {key: value for key, value in declaration.items() if key not in excluded}]
        groups[canonical_sha256(signature)].append(identity)
    return {min(ids): sorted(ids) for ids in groups.values() if len(ids) > 1}


class SensitivityEngine:
    def __init__(self, demand_engine, demand_result, declarations):
        self.engine, self.demand = demand_engine, demand_result
        self.data, self.declarations = demand_engine.index.data, declarations
        self.rows, self.by_data, self.edges = {}, defaultdict(set), defaultdict(list)
        self.queue, self.diagnostics, self.resolved = deque(), {}, set()
        self.carried_properties = defaultdict(set)
        self.aliases = equivalent_entry_declarations(demand_engine, declarations)
        from skillflow.propagation.backward.constraints.limits import raised_sources
        sites = {location.removeprefix("exception:") for row in declarations.values()
                 if (location := row["declaration"].get("source_entry_location", "")).startswith("exception:")}
        raised = raised_sources(demand_engine, sites)
        self.exceptions = {"exception:" + ir: {v for _, v in raised[ir]} for ir in sites}
        for gap in demand_engine.annotation.get("mapping", {}).get("sensitivity_entry_gaps", []):
            spans = ", ".join(f"{e['file']}:{e['start_line']}-{e['end_line']}" for e in gap["evidences"])
            ir = gap["instruction_id"]
            versions = sorted(v for _, v in raised.get(ir, ()))
            detail = (" Recorded exception versions without a sensitivity label: " + ", ".join(versions) + "."
                      if versions else "")
            self.diagnostic("missing_sensitivity_ingress", f"{gap['missing_entry']} ({spans}). {gap['reason']}" + detail, ir)
        self.path_budget = 2 + sum(len(p.get("path", [])) for d in self.data.values()
            for p in [*d["content"].get("parts", []), *d["content"].get("updates", [])])
        self.path_budget += sum(len(d["declaration"]["path"]) for d in declarations.values())
        self.path_budget += sum(value["content"]["form"] == "mapped_collection" for value in self.data.values())
        self._edges()
        self.access_scopes = self._access_scopes()

    def _acquired(self, data_id, location):
        if location in self.exceptions:
            return data_id in self.exceptions[location]
        return self.data[data_id]["origin"].get("acquired_from") == location

    def _access_scopes(self):
        from skillflow.propagation.sensitivity import AccessIndex
        result = {}
        access_index = None
        for identity, row in self.declarations.items():
            declaration = row["declaration"]
            if declaration.get("source_entry_applicability") != "access":
                continue
            if access_index is None:
                access_index = AccessIndex(self.engine)
            ir = row["instruction_id"]
            starts = [(node, data) for scope in self._scopes(row)
                      for node in self.engine.resolve(declaration["value"], ir, scope)
                      for data in self.engine.nodes[node]["data_ids"]
                      if self._acquired(data, declaration["source_entry_location"])]
            slots, edges, gaps = access_index.trace(starts, self.edges)
            result[identity] = (slots, edges)
            citations = ", ".join(f"{e['file']}:{e['start_line']}-{e['end_line']}" for e in declaration["evidences"])
            for owner, op, relation in gaps:
                self.diagnostic("unmapped_sensitivity_access", "The declaration at " + declaration["source_access_id"]
                    + " (" + citations + ") requires a recorded binding between this " + relation
                    + " to establish further access-specific propagation.", owner, op)
        return result

    def applies_at(self, declaration, operation, slot, data):
        return declaration not in self.access_scopes or (operation, slot, data) in self.access_scopes[declaration][0]

    def diagnostic(self, code, reason, ir=None, op=None, blocking=True):
        row = {"code": code, "reason": reason, "instruction_id": ir,
               "operation_id": op, "blocking": blocking}
        identity = _id("sensitivity_diagnostic_", row)
        self.diagnostics[identity] = {"id": identity, **row}
        return identity

    def _edges(self):
        from skillflow.processing.units.expressions import expression_slots
        expression_inputs = {}
        replaced, depth = field_edges(self.engine, self.edges)
        self.path_budget += depth
        self.family_sources = defaultdict(set)
        for key, operation in self.engine.ops.items():
            spec, record = operation["spec"], operation["record"]
            expression = self.engine.expressions.get((operation["position"]["instruction_id"], operation["raw_op"]))
            if spec["op"] == "compute" and expression is not None:
                uses_by_slot = defaultdict(list)
                operands = {slot: actual for slot, (actual, _) in self.engine.slots(key).items()}
                for ref, needed in _expression_uses(expression):
                    if ref["kind"] == "literal":
                        continue
                    exact = expression_slots(ref, operands)
                    for slot in exact or expression_slots(ref, operands, include_alternatives=True):
                        uses_by_slot[slot].append(needed)
                for alternative in record.get("alternatives") or [record]:
                    for slot in alternative["outputs"]:
                        for output in slot:
                            requirements = expression_inputs.setdefault(output, defaultdict(list))
                            for index, uses in uses_by_slot.items():
                                for data_id in alternative["inputs"][index]:
                                    requirements[data_id].extend(use for use in uses if use not in requirements[data_id])
            if spec["op"] == "build":
                for member in record["members"]:
                    guard = member["when_input_index"]
                    if guard is None:
                        continue
                    for source in record["inputs"][guard]:
                        for slot in record["outputs"]:
                            for target in slot:
                                item = self.data[target]
                                inputs = set(item["origin"]["inputs"])
                                inputs.update(value for variant in item["content"].get("variants", [])
                                              for value in variant["inputs"])
                                paired = not record.get("alternatives") or any(
                                    source in row["inputs"][guard] and any(target in values for values in row["outputs"])
                                    for row in record["alternatives"])
                                if source in inputs and paired:
                                    self.edges[source].append((target, "conditional_membership", member["path"]))
        def attach(identity, content, origin, *, family=False):
            form = content["form"]
            if form == "known_parts":
                for part in content["parts"]:
                    self.edges[identity].append((part["data"], "family_select" if family else "select", part["path"]))
                    self.edges[part["data"]].append((identity, "embed", part["path"]))
                    if family:
                        self.family_sources[identity].add(part["data"])
            elif form == "mapped_collection":
                for member in content["members"]:
                    for value in member["values"]:
                        selector = mapped_selector(self.data, content, member)
                        self.edges[value].append((identity, "embed", [selector]))
                        self.edges[identity].append((value, "family_select" if family else "map_select", [selector]))
                        self.family_sources[identity].add(value)
                self.edges[content["base"]].append((identity, "map_structure", None))
            elif form == "selection":
                self.edges[content["base"]].append((identity, "select", content["path"]))
                self.edges[identity].append((content["base"], "family_embed" if family else "embed", content["path"]))
                if family:
                    self.family_sources[identity].add(content["base"])
                self.path_budget += len(content["path"])
            elif form == "accumulated_collection":
                self.edges[content["base"]].append((identity, "accumulated_base", None))
                from skillflow.propagation.backward.constraints.control import collection_size
                size = collection_size(self.data, content["base"])
                if content["mode"] == "item":
                    self.edges[content["added"]].append((identity, "embed", [size if size is not None else {"kind": "each"}]))
                else:
                    self.edges[content["added"]].append((identity, "accumulated_items", size))
                self.path_budget += 1
            elif form in {"whole_except", "field_updates", "subset_view"}:
                removed = content.get("excluded_parts", [p["path"] for p in content.get("updates", [])])
                self.edges[content["base"]].append((identity, "subset" if form == "subset_view" else "cut", removed))
                for part in content.get("updates", []):
                    self.edges[part["data"]].append((identity, "embed", part["path"]))
            if origin.get("part_of"):
                self.edges[origin["part_of"]].append((identity, "select", origin["path"]))
                self.edges[identity].append((origin["part_of"], "embed", origin["path"]))
            # Explicit structure above is authoritative about retained content.
            # Refining an opaque acquired/computed value into open known parts
            # does not remove its original influence. Closed constructions and
            # explicit exclusions/updates still use their content edges only.
            # An evaluated scalar may still disclose an input-derived property.
            # Acquisition influence does not imply copied request plaintext.
            if (form == "opaque" or form == "known_parts" and not content["parts_complete"]
                    or form == "literal" and identity in expression_inputs) and not origin.get("part_of"):
                for dependency in origin.get("dependencies", []):
                    if (dependency["data"], identity) in replaced:
                        continue
                    requirements = expression_inputs[identity].get(dependency["data"], []) if identity in expression_inputs else None
                    self.edges[dependency["data"]].append((identity, dependency["relation"], requirements))

        for identity, data in self.data.items():
            content, origin = data["content"], data["origin"]
            if content["form"] == "loop_summary":
                for variant in content["variants"]:
                    attach(identity, variant["content"], {"dependencies": variant.get("dependencies", [])}, family=True)
            else:
                attach(identity, content, origin)

    def emit(self, data_id, signal, rule, parent=None):
        signal = {k: deepcopy(signal[k]) for k in ("declaration_id", "label", "property", "path", "excluded_paths", "relation")}
        # The report identifies the originally declared property. A count can
        # become a scalar value, or a guard can become a field's presence.
        # Keep that property for subsequent transfers without relabelling the source.
        carried = signal["property"]
        if parent is not None:
            signal["property"] = self.rows[parent]["property"]
        if len(signal["path"]) > self.path_budget:
            owners = {info["position"]["instruction_id"] for info in self.engine.ops.values()
                      if any(data_id in output for output in info["record"]["outputs"])}
            owner = next(iter(owners)) if len(owners) == 1 else self.declarations.get(
                signal["declaration_id"], {}).get("instruction_id")
            self.diagnostic("sensitivity_path_limit", "A recursive content path cannot be represented precisely; its influence is retained.", ir=owner)
            signal.update(path=[], excluded_paths=[], relation="possible")
        identity = _id("sensitivity_", [data_id, signal])
        if identity in self.rows:
            row = self.rows[identity]
            changed = rule not in row["rules"] or bool(parent and parent != identity and parent not in row["parents"])
            row["rules"] = sorted(set(row["rules"]) | {rule})
            if parent and parent != identity:
                row["parents"] = sorted(set(row["parents"]) | {parent})
            if (carried not in self.carried_properties[identity] or
                    changed and self.data[data_id]["content"]["form"] in {"mapped_collection", "loop_summary"}):
                self.carried_properties[identity].add(carried)
                self.queue.append((identity, carried))
            return
        # Coverage is a presentation rule, not provenance. An earlier generic
        # range may have arrived from entirely different collection members.
        self.rows[identity] = {"id": identity, "data_id": data_id, **signal,
                               "rules": [rule], "parents": [parent] if parent and parent != identity else []}
        self.by_data[data_id].add(identity)
        self.carried_properties[identity].add(carried)
        self.queue.append((identity, carried))

    def _scopes(self, declaration):
        path = declaration["scope_path"]
        if not path:
            return [None]
        ir = declaration["instruction_id"]
        result = set()
        # Map raw foreach positions to compiled scope instances. Different
        # instances stay distinct; their recipient and body are never crossed.
        for operation in self.engine.ops.values():
            if operation["position"]["instruction_id"] == ir and operation["scope"] is not None:
                if tuple(operation["segment"][:len(path)]) == tuple(path):
                    result.add(operation["scope"])
        return sorted(result)

    def _empty_scope(self, declaration):
        """Use verified compilation coordinates, not missing locals, as proof."""
        path, ir = declaration["scope_path"], declaration["instruction_id"]
        if not path:
            return False
        prefix_path = semantics_path(ir, *path, "body")
        event_indices = {scope[1] for m in self.engine.annotation["mapping"]["events"]
            if m["instruction_id"] == ir and m["raw_path"][:len(prefix_path)] == prefix_path
            and (scope := element_scope_path(m["compiled_path"])) is not None}
        record = self.engine.index.records.get(ir)
        if record is None or len(event_indices) != 1:
            return False
        event = record["events"][next(iter(event_indices))]
        return (event.get("kind") == "for_each" and bool(event["collections"])
            and not event["instances"]
            and all(is_definitely_empty_collection(self.data, value) for value in event["collections"]))

    def seed(self):
        representative = {alias: primary for primary, ids in self.aliases.items() for alias in ids}
        for identity, row in self.declarations.items():
            declaration = row["declaration"]
            if self.engine.index.coverage.get(row["instruction_id"]) == "infeasible":
                # The loader verifies typed-guard pruning. This is absence of
                # an occurrence, not a missing member record or an empty value.
                self.resolved.add(identity)
                continue
            refs = set()
            for scope in self._scopes(row):
                for node in self.engine.resolve(declaration["value"], row["instruction_id"], scope):
                    refs.update(self.engine.nodes[node]["data_ids"])
            if not refs:
                if self._empty_scope(row):
                    self.resolved.add(identity)
                    continue
                self.diagnostic("unresolved_sensitivity_reference", "A declared sensitive value has no resolved Data candidate.", row["instruction_id"])
                continue
            absent = False
            for data_id in refs:
                source = declaration.get("source_entry_location")
                data = self.data[data_id]
                origin = data["origin"]
                if source and not self._acquired(data_id, source):
                    # A read can observe an earlier write instead of the external
                    # input. Its producer already supplies the sensitivity edges.
                    # A loop merging distinct acquisitions has no single source.
                    if (origin.get("at") and not origin.get("acquired_from")
                            and not any(v.get("acquired_from") for v in data["content"].get("variants", []))):
                        continue
                    self.diagnostic("sensitivity_non_ingress_version",
                        "This access resolves to a different or unidentified source at " + data_id
                        + "; only the external ingress version can seed this source classification.", row["instruction_id"])
                    absent = True
                    continue
                presence = range_presence(self.data, data_id, declaration["path"])
                if presence == "empty":
                    continue  # A quantified range has no members, not a missing value.
                valid_absence = (presence == "absent" and declaration["property"] == "presence" and declaration["path"]
                    and type(declaration["path"][-1]) in {str, int}
                    and range_presence(self.data, data_id, declaration["path"][:-1]) not in {"absent", "invalid"})
                if presence in {"absent", "invalid"} and not valid_absence:
                    self.diagnostic("absent_sensitive_range", "The declared range is absent from resolved Data " + data_id + "; no sensitive content is manufactured.", row["instruction_id"])
                    absent = True
                    continue
                self.emit(data_id, {"declaration_id": representative.get(identity, identity), "label": declaration["label"],
                    "property": declaration["property"], "path": declaration["path"],
                    "excluded_paths": [], "relation": "direct"}, "explicit_declaration")
            if not absent:
                self.resolved.add(identity)

    def track(self):
        self.seed()
        updates = _opaque_updates(self.engine)
        unsplit = set()
        while self.queue:
            identity, carried = self.queue.popleft()
            row = {**self.rows[identity], "property": carried}
            for target, relation, parameter in self.edges[row["data_id"]]:
                scope = self.access_scopes.get(row["declaration_id"])
                if scope is not None and (row["data_id"], target, relation, canonical_sha256(parameter)) not in scope[1]:
                    continue
                if relation == "field_relation":
                    for signal in field_signals(row, parameter):
                        key = parameter[0]
                        old = updates.get((key, target))
                        if old and signal["relation"] != "direct":
                            # A whole-state dependency cannot map every
                            # source field into each newly read member.
                            signal["relation"] = "possible"
                            if row["data_id"] in old and row["path"]:
                                signal.update(path=row["path"], excluded_paths=row["excluded_paths"])
                            else:
                                unsplit.add((target, row["declaration_id"]))
                            self.diagnostic("unmapped_state_fields",
                                f"State version {target} has no member correspondence. "
                                "Retention of an existing key is possible. "
                                "Other assignments are unresolved.",
                                self.engine.ops[key]["position"]["instruction_id"], key)
                        self.emit(target, signal, "field_relation_" + signal["relation"], identity)
                    continue
                if relation == "map_structure":
                    if row["property"] not in {"cardinality", "shape"} or row["path"]:
                        continue
                    signal = deepcopy(row)
                    if row["property"] == "shape":
                        signal["relation"] = "possible"
                elif relation in {"map_select", "family_select", "family_embed"}:
                    if not self._projection_supported(row["data_id"], identity):
                        continue
                    signal = embed(row, parameter) if relation == "family_embed" else select(row, parameter)
                    if relation == "map_select" and signal is not None and signal["property"] != "presence" and range_presence(
                            self.data, target, signal["path"]) in {"absent", "invalid", "empty"}:
                        continue
                elif relation == "accumulated_base":
                    signal = deepcopy(row)
                    if not signal["path"] and signal["property"] in {"cardinality", "shape"}:
                        signal["relation"] = "possible" if row["relation"] == "possible" else "derived"
                elif relation == "accumulated_items":
                    signal = deepcopy(row)
                    if signal["path"]:
                        if type(signal["path"][0]) is int:
                            signal["path"][0] = signal["path"][0] + parameter if parameter is not None else {"kind": "each"}
                        signal["excluded_paths"] = [[p[0] + parameter, *p[1:]] if p and type(p[0]) is int
                            and parameter is not None else p for p in signal["excluded_paths"]
                            if not (p and type(p[0]) is int and parameter is None)]
                    elif signal["property"] in {"cardinality", "shape"}:
                        signal["relation"] = "possible" if row["relation"] == "possible" else "derived"
                elif relation == "select":
                    if (not row["path"] and row["relation"] == "possible"
                            and (row["data_id"], row["declaration_id"]) in unsplit):
                        if parameter:
                            continue
                        unsplit.add((target, row["declaration_id"]))
                    signal = select(row, parameter)
                elif relation == "embed":
                    signal = embed(row, parameter)
                elif relation == "cut":
                    signal = cut(row, parameter)
                elif relation == "subset":
                    signal = deepcopy(row)
                    if not signal["path"]:
                        signal["relation"] = "possible"
                    # A filtered collection preserves members, not index identity.
                    if signal["path"] and type(signal["path"][0]) is int:
                        signal["path"][0] = {"kind": "each"}
                        signal["relation"] = "possible"
                    # A removed member index cannot be identified after a
                    # filter, but an excluded field of every member remains so.
                    if any(p and type(p[0]) is int for p in signal["excluded_paths"]):
                        signal["excluded_paths"] = [p for p in signal["excluded_paths"] if not p or type(p[0]) is not int]
                        signal["relation"] = "possible"
                elif relation == "conditional_membership":
                    signal = deepcopy(row)
                    # The guard influences inclusion. This is not a claim that
                    # the guard value was copied into the object, or a new
                    # independent declaration that presence is sensitive.
                    signal.update(path=parameter, excluded_paths=[], relation="possible" if row["relation"] == "possible" else "derived")
                else:
                    if parameter is not None and not _expression_influence(row, parameter):
                        continue
                    signal = deepcopy(row)
                    signal.update(path=[], excluded_paths=[], relation="possible" if "possible" in (relation, row["relation"]) else "derived")
                if signal is not None:
                    self.emit(target, signal, "supported_expression_" + relation if parameter is not None and relation in {"derived", "possible"} else relation, identity)

    def _projection_supported(self, family, identity):
        """Only project independently acquired information back into members.

        A contributing member already carries its own signal. Projecting the
        merged signal back would add the other alternatives as its ancestors.
        """
        seen, pending = {identity}, [identity]
        while pending:
            row = self.rows[pending.pop()]
            if "explicit_declaration" in row["rules"]:
                return True
            for parent in row["parents"]:
                owner = self.rows[parent]["data_id"]
                if row["data_id"] == family and owner in self.family_sources[family]:
                    continue
                elif parent not in seen:
                    seen.add(parent)
                    pending.append(parent)
        return False

    @staticmethod
    def _compare(signal, demands, limits, reduction=None):
        overlap = [(identity, demand_overlap(signal, demand)) for identity, demand in demands]
        if limits:
            return "no_excess_established", "Relevant analysis limitations leave this comparison unresolved; this is neither a safe verdict nor evidence of removable content.", overlap
        if any(kind == "retain" for _, kind in overlap):
            return "no_excess_established", "A task-preservation demand retains this information property or conservatively retains the overlapping range. This is not irreplacability.", overlap
        if reduction is None:
            return "no_excess_established", "No completed field assessment establishes a removable field at this payload slot and data version.", overlap
        if signal["relation"] != "direct":
            return "possible_excess", "Only a derived or possible relation to declared sensitive information is established. This does not establish the original sensitive value as payload content or independently establish that this subpart is sensitive.", overlap
        if any(kind == "structure" for _, kind in overlap):
            return "no_excess_established", "The current demand preserves presence or collection structure. Removing the field or element is not supported; reducing its value needs a property-preserving representation.", overlap
        return "excess_supported", "The completed input assessment establishes this supplied range has no task-preservation demand. The specified input or field removal preserves the reviewed output requirements; actual exposure remains recorded.", overlap

    def solve(self):
        from skillflow.propagation.backward.constraints.preservation import ConstraintAnalysis
        from skillflow.propagation.backward.assessments import (
            deletable_reduction, derivation_problem_refs,
        )
        from types import SimpleNamespace
        from skillflow.propagation.backward.constraints.limits import IngressLimits
        edits = defaultdict(list)
        for assessment in self.demand.get("input_assessments", []):
            if assessment["node_kind"] == "op_input" and any(r["status"] == "deletable" for r in assessment["ranges"]):
                edits[assessment["operation_id"], assessment["input_index"]].append(assessment)
        ingress = getattr(self.engine, "ingress_limits", None)
        assessed = getattr(self.engine, "field_constraints", None)
        if assessed is None:
            constraints = ConstraintAnalysis(self.engine)
        else:
            # Publish just the proofs cited by sensitive deliveries. All
            # constraints were already evaluated at the same field edit.
            constraints = copy(assessed)
            constraints.preservation = {}
            proofs = defaultdict(list)
            for ref, proof in assessed.preservation.items():
                proofs[proof["operation_id"], proof["input_index"], proof["data_id"],
                       canonical_sha256(proof["path"])].append(ref)
        problem_refs = derivation_problem_refs(SimpleNamespace(derivations=self.demand["derivations"]))
        self.track()
        if ingress is None and any(d["code"] in {"missing_sensitivity_ingress", "unmapped_state_fields"}
                                   for d in self.diagnostics.values()):
            ingress = IngressLimits(self.engine)
        for diagnostic in self.demand["diagnostics"]:
            self.diagnostics[diagnostic["id"]] = {k: diagnostic[k] for k in
                ("id", "code", "reason", "instruction_id", "operation_id", "blocking")}
            if "affected_instruction_ids" in diagnostic:
                self.diagnostics[diagnostic["id"]]["affected_instruction_ids"] = deepcopy(diagnostic["affected_instruction_ids"])
        sinks, used_sensitivity, used_demands = [], set(), set()
        from skillflow.doe.necessity.compare import NecessityIndex, content_demands
        necessity = NecessityIndex(self.engine, self.demand)
        for sink in self.demand["sinks"]:
            sliced = self.engine.index.slice(sink["boundary"])
            scoped = sliced["usage_context"]["instructions"]
            relevant = set(scoped)
            relevant.update(self.engine.ops[key]["position"]["instruction_id"] for key in
                sliced["backward_slice"]["operations"])
            limits = sorted(set(sink["limitations"]) | {identity for identity, diagnostic in self.diagnostics.items()
                if diagnostic["blocking"] and not diagnostic["code"].startswith("input_contract_")
                and field_limit(self.engine.contracts.receipt, diagnostic, relevant, scoped_instructions=scoped)})
            if ingress is not None:
                limits = ingress.boundary_limits(limits, self.diagnostics, sink["actual_payload"])
            reviews = []
            for payload in sink["actual_payload"]:
                key = payload["operation_id"]
                record = self.engine.ops[key]["record"]
                for slot in payload_input_indices(record):
                    demands = [(identity, self.demand["derivations"][identity]) for identity in
                        [*sink["demanded_information"], *sink["conservative_retention"]]
                        if self.demand["derivations"][identity]["node"]["kind"] == "op_input"
                        and self.demand["derivations"][identity]["node"]["operation_id"] == key
                        and self.demand["derivations"][identity]["node"]["slot"] == slot]
                    for data_id in record["inputs"][slot]:
                        candidates = []
                        for identity in sorted(self.by_data[data_id]):
                            row = self.rows[identity]
                            if not self.applies_at(row["declaration_id"], key, slot, data_id):
                                continue
                            if any(other != identity and dominates(self.rows[other], row)
                                   and (not dominates(row, self.rows[other]) or other < identity)
                                   for other in self.by_data[data_id]):
                                continue
                            candidates.append(identity)
                        for identity in candidates:
                            signal = self.rows[identity]
                            reduction, assessment_refs = deletable_reduction(
                                {"input_assessments": edits.get((key, slot), ())}, key, slot, data_id, signal["path"])
                            local_limits = comparison_limitations(signal, demands, limits, self.diagnostics, problem_refs)
                            if ingress is not None:
                                local_limits = ingress.filter(local_limits, self.diagnostics, key, slot, data_id,
                                    signal, relevant, serialization=necessity.serialization,
                                    sensitivity=self.rows)
                            conclusion, reason, overlaps = self._compare(signal, demands, local_limits, reduction)
                            constraint_refs = []
                            if conclusion == "excess_supported":
                                changed_path = [] if reduction["kind"] == "remove_input" else reduction["path"]
                                if assessed is not None:
                                    constraint_refs = proofs[key, slot, data_id, canonical_sha256(changed_path)]
                                    constraints.preservation.update((ref, assessed.preservation[ref]) for ref in constraint_refs)
                                else:
                                    constraint_refs, preserved = constraints.evaluate(key, slot, data_id, changed_path)
                                    if not preserved:
                                        conclusion = "no_excess_established"
                                        reason = "Task demands permit this field reduction, but preservation of every applicable constraint has not been established. This is not a necessity or violation proof."
                            row = {"operation_id": key, "input_index": slot,
                                   "derivation_id": identity, "conclusion": conclusion, "reason": reason,
                                   "demand_refs": sorted(d for d, _ in overlaps),
                                   "limitation_refs": local_limits,
                                   "constraint_refs": constraint_refs,
                                   **({"assessment_refs": assessment_refs} if assessment_refs else {}),
                                   "reduction": reduction if conclusion == "excess_supported" else None}
                            reviews.append({"id": _id("data_review_", [sink["id"], key, slot, identity]), **row})
                            used_sensitivity.add(identity)
                            used_demands.update(row["demand_refs"])
            sinks.append({k: deepcopy(sink[k]) for k in ("id", "boundary", "actual_payload", "related_requirements")} | {"limitations": limits, "data_reviews": reviews})
            sinks[-1]["necessity"] = list(necessity.ranges(sink, reviews, self.rows))
            used_demands.update(content_demands(sinks[-1]["necessity"]))
        def closure(ids, records):
            todo = list(ids)
            while todo:
                for parent in records[todo.pop()]["parents"]:
                    if parent not in ids:
                        ids.add(parent)
                        todo.append(parent)
            return {k: {field: deepcopy(value) for field, value in records[k].items()
                        if field != "id"} for k in sorted(ids)}
        partial = (self.demand["status"] == "partial" or any(d["blocking"] for d in self.diagnostics.values())
                   or any(c["status"] == "not_established" for c in constraints.checks.values()))
        return {"schema_version": "skillflow-sensitivity-review-v13", "status": "partial" if partial else "complete",
            "declaration_aliases": self.aliases,
            "sinks": sinks, "derivations": {"sensitivity": closure(used_sensitivity, self.rows),
                "demand": closure(used_demands, self.demand["derivations"])},
            "constraints": constraints.to_dict(),
            "diagnostics": [self.diagnostics[k] for k in sorted(self.diagnostics)],
            "coverage": {"declared_scopes": len({canonical_sha256([r["instruction_id"], r["scope_path"]]) for r in self.declarations.values()}),
                "declarations": len(self.declarations), "resolved_declarations": len(self.resolved),
                "sinks": len(sinks), "expected_sinks": len(self.engine.index.sinks),
                **({"unresolved_boundaries": deepcopy(self.demand["coverage"]["unresolved_boundaries"])}
                   if self.demand["coverage"].get("unresolved_boundaries") else {}),
                "range_evidence": "field",
                "sensitivity_basis": "declared_ranges_only", "demand_status": self.demand["status"]}}

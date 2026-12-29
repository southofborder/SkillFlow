"""Partition actual delivery information. No reachability solve or source edit is performed here."""
from collections import Counter, defaultdict

from skillflow.propagation.forward.conditions import payload_input_indices
from skillflow.propagation.data.summary import _select, collection_length
from skillflow.propagation.backward.purposes import CarriedPurposes, content_observations, request_sources
from skillflow.doe.boundaries.sensitivity import match, sensitivity_status
from skillflow.propagation.facts.fields import _field_paths
from skillflow.propagation.backward.contracts import REQUEST_VALUE_RULES
from skillflow.processing.contracts.ranges import covers, overlaps
from skillflow.propagation.backward.observations import OutputProjections
from skillflow.doe.boundaries.serialized_fields import SerializationIndex
from skillflow.propagation.backward.overlap import demand_overlap
from skillflow.propagation.facts.presence import range_presence


def range_counts(sinks):
    """Count each information range once. Encoded views never add a delivery."""
    result = {}
    for sink in sinks:
        rows = sink.get("necessity", ())
        def port(r):
            return r["operation_id"], r["input_index"], r["data_id"]
        encoded = {port(r) for r in rows if r["view"] == "json"}
        for row in rows:
            view = row["view"]
            if view == "payload" and encoded and port(row) in encoded and not row["path"] and row["property"] == "value":
                view = "json_carrier"
            counts = result.setdefault(view, Counter(Required=0, Excess=0, Unresolved=0))
            counts[row["status"]] += 1
            if row.get("value_basis") == "ordered_members":
                counts["ordered_members"] += 1
            if row["status"] == "Unresolved" and any(p.get("required_when_present") for p in row.get("purposes", ())):
                counts["conditional_subfields"] += 1
            if row.get("basis") == "necessary_when_present":
                counts["conditional_required"] += 1
            if row.get("independent_refs"):
                counts["outside_purpose"] += 1
            if row["status"] == "Excess" and row.get("presence") == "conditional":
                counts["conditional_excess"] += 1
            if row["status"] == "Excess" and row.get("sensitivity_refs"):
                counts["excess_with_labels"] += 1
            if row["status"] == "Excess":
                counts["sensitive_excess_" + sensitivity_status(row)] += 1
                if any(m.get("mixed") for m in row.get("sensitivity_evidence", ())):
                    counts["mixed_sensitive_sources"] += 1
            if row.get("basis") == "required_member":
                counts["required_keys"] += 1
                if row.get("member_type"):
                    counts["typed_required_keys"] += 1
    return result


def content_demands(ranges):
    return {goal["demand_ref"] for row in ranges for goal in row.get("purposes", ())}


def _hits(row, path, excluded):
    return (overlaps(row["path"], path)
            and not any(covers(p, path) for p in row["excluded_paths"])
            and not any(covers(p, row["path"]) for p in excluded))


def _covers(row, path, excluded):
    # A whole value includes descendants. A property describes only its own node.
    if row["property"] != "value" and len(row["path"]) != len(path):
        return False
    return covers(row["path"], path) and not any(
        overlaps(p, path) and not any(covers(hole, p) for hole in excluded) for p in row["excluded_paths"])


def _decision(rows, path, excluded, prop, present):
    """An exact member wins over a conservative envelope, never over contrary evidence."""
    related = [i for i, row in rows if _hits(row, path, excluded)
               and (prop == row["property"] or row["property"] == "value")]
    exact, upper, drop = [], [], []
    for i, row in rows:
        if i not in related:
            continue
        if row["status"] == "unresolved":
            upper.append(i)
        elif _covers(row, path, excluded):
            (exact if row["status"] == "required" else drop).append(i)
    if not present:
        return "Unresolved", "conditional_presence", related
    if exact and drop:
        return "Unresolved", "conflicting_evidence", related
    if exact:
        return "Required", "necessary", exact
    if drop and not upper:
        return "Excess", "joint_omission", drop
    if upper:
        return "Unresolved", "retention_bound" if any(
            r["demand_refs"] for i, r in rows if i in upper) else "missing_evidence", upper
    return "Unresolved", "missing_evidence", related


def _literal_covered(value, holes):
    if [] in holes:
        return True
    if not isinstance(value, (list, dict)):
        return False
    items = enumerate(value) if isinstance(value, list) else value.items()
    return all(_literal_covered(child, [p[1:] for p in holes if p[0] == key]) for key, child in items)


def _closed(data, identity, path, holes):
    """The residual is empty only if the exclusions cover every feasible shape."""
    alternatives = _select(data, identity, path, frozenset())
    for content in alternatives:
        if content["form"] == "literal":
            if not _literal_covered(content["value"], holes):
                return False
        elif content["form"] == "known_parts" and content.get("parts_complete"):
            for part in content["parts"]:
                key = part["path"]
                if any(covers(hole, key) for hole in holes):
                    continue
                below = [p[len(key):] for p in holes if covers(key, p)]
                if not below or not _closed(data, part["data"], [], below):
                    return False
        else:
            return False
    return bool(alternatives)


def _partition(data, version, paths, fixed_keys=(), projected=None):
    # Paths are drawn from observed object members and actual evidence only.
    # Descendants are excluded once, at their nearest recorded ancestor.
    parents = defaultdict(list)
    for p in sorted(paths, key=lambda x: (len(x), str(x))):
        if p:
            parent = next((p[:i] for i in range(len(p)-1, 0, -1) if p[:i] in paths), ())
            parents[parent].append(list(p))
    def covered(field, holes):
        if any(covers(p, field) for p in holes):
            return True
        below = [p[len(field):] for p in holes if covers(field, p)]
        sources = projected.copied(version, field) if projected else ()
        return below and all(_closed(data, ref, list(suffix), below)
                             for ref, suffix in sources or [(version, field)])

    for path in sorted(paths, key=str):
        holes = parents[path]
        if not path and fixed_keys and all([k] in holes for k in fixed_keys):
            continue
        if holes:
            fields = projected.fields(version, list(path)) if projected else ()
            if all(covered(list(f), holes) for f in fields or [path]):
                continue
        yield list(path), holes, paths[path]


def _at_version(assessment, version, demand):
    for i, row in enumerate(assessment["ranges"]):
        if row.get("present_data_ids") and version not in row["present_data_ids"]:
            continue
        if row["demand_refs"] and not any(version in d.get("outcome_data_ids", d["node"]["data_ids"])
                                          for ref in row["demand_refs"] for d in [demand[ref]]):
            continue
        yield i, row


def _delivery_purposes(engine, demand):
    """Resolve a content goal at the actual recipient, never from a sink-wide union."""
    if not any(r.observation for r in getattr(getattr(engine, "task", None), "requirements", ())):
        return None  # Archived Tasks associated content with the whole boundary.
    bindings = defaultdict(set)
    for req, row in engine.realizations.items():
        for binding in row["bindings"]:
            target = binding["target"]
            if "instruction_id" in target and target.get("path") == []:
                bindings[target["instruction_id"]].add(req)

    actions, purposes, destinations = defaultdict(set), defaultdict(set), defaultdict(set)
    for sink in demand["sinks"]:
        for ref in sink["demanded_information"]:
            goal = demand["derivations"][ref]
            node, req = goal["node"], goal["requirement_id"]
            op = node["operation_id"]
            if "task_action" in goal["rules"]:
                actions[op].add(req)
            if "task_value" in goal["rules"]:
                for version in goal.get("outcome_data_ids", node["data_ids"]):
                    purposes[op, node["slot"], version].add(req)
        for payload in sink["actual_payload"]:
            op = payload["operation_id"]
            record = engine.ops[op]["record"]
            for slot in payload_input_indices(record):
                for version in record["inputs"][slot]:
                    destinations[version].add((op, slot))

    # The same encoded value can be sent to several recipients. Each needs
    # its own action or slot goal. A separate content requirement bound to
    # the write instruction can identify a unique delivery of that version.
    # A binding alone never creates a goal or a required action.
    for version, uses in destinations.items():
        for op, slot in uses:
            if op not in actions:
                continue
            scoped = purposes[op, slot, version]
            scoped.update(actions[op])
            if len(uses) == 1:
                scoped.update(bindings.get(engine.ops[op]["position"]["instruction_id"], ()))
    return purposes


def _reviews(engine):
    """Use the same resolved ports as the demand engine, keeping the original evidence."""
    pointers = {id(review): (req, f"{req}/reviewed/{i}")
                for req, item in engine.realizations.items()
                for i, review in enumerate(item.get("reviewed") or ())}
    return {port: [dict(path=r["path"], property="value", excluded_paths=r.get("excluded_paths", []),
                        requirement_id=pointers[id(r)][0], review_ref=pointers[id(r)][1],
                        remainder=r["remainder"]) for r in rows]
            for port, rows in getattr(engine, "purpose_ranges", {}).items() if rows}


def _independent(reviews, goals, path):
    """Only a reviewed complement can close. Explicit needs and local gaps win."""
    if not reviews:
        return []
    signal = dict(property="value", path=path, excluded_paths=[])
    if any(demand_overlap(signal, dict(g, each=False, conservative=False)) != "none"
           for g in (*goals, *reviews) if g.get("remainder") != "independent"):
        return []
    return sorted({r["review_ref"] for r in reviews if r["remainder"] == "independent" and covers(r["path"], path)})


class NecessityIndex:
    """Use the same verified input assessments for sensitive and unlabelled content."""

    def __init__(self, engine, demand):
        self.ops, self.data = engine.ops, engine.index.data
        self.demand = demand["derivations"]
        self.uses = {(a["operation_id"], a["input_index"]): a for a in demand["input_assessments"]
                     if a["node_kind"] == "op_input"}
        self.operands = {(a["instruction_id"], a["input_index"]): a for a in demand["input_assessments"]
                         if a["node_kind"] == "ir_input"}
        self.serialization = SerializationIndex(engine)
        self.projected = OutputProjections(engine)
        self.delivered = _delivery_purposes(engine, demand)
        self.reviews = _reviews(engine) if self.delivered is not None else {}
        self.carried = (CarriedPurposes(engine, demand, self.serialization, self.delivered, self.reviews)
                        if self.delivered is not None else None)
        self.requests = getattr(engine, "request_sources", None)
        if self.requests is None:
            self.requests = dict(request_sources(self.ops))
        self.purpose = getattr(engine, "purpose_remainder", None)

    def _request_goals(self, operation, slot, version):
        source = self.requests.get(operation)
        if source is None:
            return []
        use = self.uses[source, slot]
        return [(i, r) for i, r in _at_version(use, version, self.demand)
                if r["status"] == "required" and any(
                    REQUEST_VALUE_RULES.intersection(d["rules"]) and not d.get("conservative")
                    and version in d.get("outcome_data_ids", d["node"]["data_ids"])
                    for ref in r["demand_refs"] for d in [self.demand[ref]])]

    def ranges(self, sink, reviews, sensitivity):
        signals = defaultdict(list)
        for review in reviews:
            signal = sensitivity[review["derivation_id"]]
            signals[review["operation_id"], review["input_index"], signal["data_id"]].append((review["id"], signal))
        for payload in sink["actual_payload"]:
            op = payload["operation_id"]
            record = self.ops[op]["record"]
            for slot in payload_input_indices(record):
                assessment = self.uses[op, slot]
                for version in sorted(set(record["inputs"][slot])):
                    context = dict(operation_id=op, input_index=slot, data_id=version, assessment_id=assessment["id"])
                    rows = list(_at_version(assessment, version, self.demand))
                    labels = signals[op, slot, version]
                    purposes = (sink["related_requirements"] if self.delivered is None else
                                self.delivered.get((op, slot, version), ()))
                    for row in self._ranges(context, rows, labels, purposes, sensitivity):
                        matches = []
                        for review, signal in labels:
                            if row["view"] == "payload":
                                if not _hits(signal, row["path"], row["excluded_paths"]):
                                    continue
                            proof = match(row, review, signal, sensitivity, self.data, _hits)
                            if proof:
                                matches.append(proof)
                        matches.sort(key=lambda m: m["review_ref"])
                        row["sensitivity_refs"] = [m["review_ref"] for m in matches]
                        if matches:
                            row["sensitivity_evidence"] = matches
                        yield row

    def _value_goal(self, item, goals, holes=(), prop="value"):
        """Use the requested property directly. Only a value may need a type witness."""
        for key, goal in goals:
            if goal["property"] in {"value", prop} and _covers(goal, item["path"], holes):
                return key, None
        if prop == "value" and not holes:
            for key, goal in goals:
                if basis := self.serialization.value_basis(item, goal):
                    return key, basis
        return None, None

    def _payload_proof(self, item, goals, holes, prop, copies, array):
        proof, basis = self._value_goal(item, goals, holes, prop)
        if proof is not None:
            return [proof], basis
        if prop == "value" and not holes:
            refs = self.projected.collection(item["data_id"], item["path"], goals, array=array, copies=copies)
            if refs:
                return refs, "ordered_members"
            for i, goal in goals:
                if copies and goal["property"] == "truth" and goal["path"] == item["path"] and not goal["excluded_paths"]:
                    if all(self.serialization.value_basis(dict(item, data_id=v, path=list(p)),
                            dict(goal, path=list(p))) == "boolean" for v, p in copies):
                        return [i], "boolean"
        return [], None

    def _typed_member(self, op, slot, version, path):
        # The declaration only describes an element. Its position must
        # independently exist on the actual version submitted to this call.
        for i, step in enumerate(path):
            if type(step) is not int or path[i+1:] not in self.serialization.arrays.get((op, slot, tuple(path[:i])), ()):
                continue
            member = path[:i+1]
            sources = self.projected.copied(version, member) or [(version, member)]
            for source, suffix in sources:
                # A collection summary may describe both [] and a populated
                # array. Its declared element type cannot establish an index.
                if suffix and type(suffix[-1]) is int:
                    size = collection_length(self.data, _select(self.data, source, list(suffix[:-1]), frozenset()))
                    if suffix[-1] >= (size if type(size) is int else size.minimum):
                        return False
                if range_presence(self.data, source, list(suffix)) != "present":
                    return False
                if range_presence(self.data, source, [*suffix, *path[i+1:]]) not in {"present", "unknown"}:
                    return False
            return True

    def _ranges(self, context, rows, labels, purposes, sensitivity):
        data, version = self.data, context["data_id"]
        op, slot = context["operation_id"], context["input_index"]
        shared = self._request_goals(op, slot, version)
        fixed = self.serialization.fixed_keys.get(version, ())
        paths = {(): "present"}
        paths.update({(key,): "present" for key in fixed})
        properties, copies = set(), {}
        candidates = list(_field_paths(data, version))
        for path in self.serialization.response_fields(version, []):
            paths[tuple(path)] = "present"
        for _, row in rows + shared:
            candidates.extend([row["path"], *row["excluded_paths"]])
            if row["property"] not in ("value", "action") and all(type(k) in (str, int) for k in row["path"]):
                properties.add((tuple(row["path"]), row["property"]))
        for _, signal in labels:
            candidates.append(signal["path"])
        for path in candidates:
            if path and all(type(k) in (str, int) for k in path) and tuple(path) not in paths:
                presence = range_presence(data, version, path)
                sources = self.projected.copied(version, path)
                if sources:
                    copies[tuple(path)] = sources
                    if presence == "unknown" and all(range_presence(data, v, list(p)) == "present" for v, p in sources):
                        presence = "present"
                if presence == "unknown" and (tuple(path) in self.serialization.outputs.get(version, ())
                                              or self._typed_member(op, slot, version, path)):
                    presence = "present"
                if presence in {"present", "unknown"}:
                    paths[tuple(path)] = presence
        parts = [(p, holes, "value", presence) for p, holes, presence in _partition(data, version, paths, fixed, self.projected)]
        parts.extend((list(p), [], prop, paths[p]) for p, prop in sorted(properties, key=str) if p in paths)
        for path, holes, prop, presence in parts:
            status, reason, refs = _decision(rows, path, holes, prop, presence == "present")
            evidence = {}
            if status != "Required" and presence == "present":
                item = dict(data_id=version, path=path, presence=presence)
                exact = [(i, r) for i, r in rows if r["status"] == "required"]
                sources = copies.get(tuple(path))
                array = (op, slot, tuple(path)) in self.serialization.arrays
                proof, basis = self._payload_proof(item, exact, holes, prop, sources, array)
                local = bool(proof)
                if not local and shared:
                    proof, basis = self._payload_proof(item, shared, holes, prop, sources, array)
                if proof:
                    if local:
                        refs = sorted(set(refs + proof))
                    else:
                        source = self.requests[op]
                        evidence = dict(source_operation=source, source_input_index=slot, source_data_id=version,
                                        source_assessment_id=self.uses[source, slot]["id"], source_evidence=proof)
                    if reason == "conflicting_evidence" or status == "Excess":
                        status, reason = "Unresolved", "conflicting_evidence"
                    elif local:
                        status, reason, refs = "Required", "necessary", proof
                    else:
                        status, reason = "Required", "common_request"
                if basis and status == "Required":
                    evidence["value_basis"] = basis
            if (not path and data[version]["content"]["form"] == "literal"
                    and not isinstance(data[version]["content"]["value"], (dict, list))
                    and reason == "missing_evidence"):
                reason = "no_members"
            yield dict(**context, view="payload", path=path, excluded_paths=holes, property=prop,
                       presence=presence, status=status, basis=reason, evidence=refs, **evidence)

        for item in self.serialization.members(context["operation_id"], context["input_index"], version):
            yield self._content(context, rows, item, purposes, view="json")
        for item in self.serialization.text_members(version):
            yield self._content(context, rows, item, purposes, view="text",
                                carrier_path=item["carrier_path"], part_index=item["part_index"],
                                source_input_index=item["input_index"])

    def _encoder_uses(self, source, slot, version):
        """A direct encoder operand and its operation slot carry the same value."""
        op = self.ops[source["operation_id"]]
        yield source, "task_value"
        ref = op["spec"]["inputs"][slot]
        if ref["kind"] == "input":
            operand = self.operands.get((op["position"]["instruction_id"], ref["index"]))
            if operand and version in operand["data_ids"]:
                yield operand, "task_operand"

    def _content_goals(self, context, source, slot, version, purposes):
        """Express both direct and wrapped uses in the encoder's input coordinates."""
        dedicated = purposes and self.carried and self.carried.single_recipient(
            context["operation_id"], context["input_index"], context["data_id"])
        for use, rule in self._encoder_uses(source, slot, version):
            port = use.get("operation_id") or use.get("instruction_id"), use["input_index"]
            reviewed = self.reviews.get(port, ())
            for review in reviewed:
                if review["requirement_id"] in purposes or (
                        review["remainder"] == "unresolved" and self.carried
                        and not self.carried.assigned(context["data_id"], review["requirement_id"])):
                    yield review
            rows = _at_version(use, version, self.demand)
            for row, ids, proof in content_observations(use, rows, self.demand, rule):
                if version not in ids:
                    continue
                goal = dict(path=row["path"], excluded_paths=row["excluded_paths"], property=row["property"],
                            source_data_ids=[version], **proof)
                # A reviewed encoder input can describe a separately required write.
                direct = dedicated and any(r["requirement_id"] == proof["requirement_id"]
                                           and covers(r["path"], row["path"]) for r in reviewed)
                if direct or proof["requirement_id"] in purposes:
                    yield goal
                elif not self.carried or not self.carried.assigned(context["data_id"], proof["requirement_id"]):
                    yield dict(goal, remainder="unresolved")
        if self.carried:
            yield from self.carried.project(context["operation_id"], context["input_index"], context["data_id"],
                                            source["operation_id"], slot, version)

    def _content(self, context, rows, item, purposes, **view):
        """Only a use of this encoder and the same purpose applies to this delivery."""
        path, carrier = item["path"], item.get("carrier_path", [])
        holes = item.get("excluded_paths", [])
        status, reason, refs = _decision(rows, carrier, [], "value", item["presence"] != "unknown")
        if item["presence"] == "conditional":
            if status == "Required":
                reason = "necessary_when_present"
            elif status == "Excess":
                status, reason = "Unresolved", "conditional_presence"
        key = item["operation_id"], item["input_index"]
        source = self.uses.get(key)
        evidence = {}
        if item.get("member_evidence"):
            view["member_evidence"] = item["member_evidence"]
        if source:
            # Keep a narrower selector on its observed container. A goal for
            # an opaque child proves neither its presence nor the whole value.
            goals, reviews = [], []
            for g in self._content_goals(context, source, key[1], item["data_id"], purposes):
                if _hits(g, path, holes):
                    (reviews if "remainder" in g else goals).append(g)
            independent = _independent(reviews, goals, path) if view["view"] == "json" and not holes else []
            if independent and status != "Required":
                view["independent_refs"] = independent
            if goals and self.carried:
                view["purposes"] = []
                for goal in goals:
                    # This statement concerns a typed selection, not its enclosing
                    # opaque value. Never mutate a shared purpose in the carry cache.
                    if view["view"] == "json" and (proof := self.serialization.required_when_present(item, goal)):
                        goal = dict(goal, required_when_present=proof)
                    view["purposes"].append(goal)
            whole, basis = self._value_goal(item, [(g, g) for g in goals], holes)
            if whole and (item["presence"] != "unknown" or item.get("optional")):
                evidence = {name: whole[name] for name in ("source_assessment_id", "source_evidence")}
                reason = "necessary" if item["presence"] == "present" else "necessary_when_present"
                status, reason = (("Unresolved", "conflicting_evidence") if status == "Excess" or any(
                    r["status"] == "deletable" for i, r in rows if i in refs) else ("Required", reason))
                if basis and status == "Required":
                    evidence["value_basis"] = basis
            elif independent and status == "Unresolved" and reason != "conflicting_evidence":
                # Classify the delivered information. The independent edit
                # assessment still has to preserve the physical write outcome.
                if item.get("member_contract") == "required":
                    reason = "required_member"
                elif self._outside_purpose(context, item, rows):
                    status, reason = "Excess", "outside_purpose"
            elif goals:
                if status == "Excess":
                    status, reason = "Unresolved", "conflicting_evidence"
                elif reason == "missing_evidence":
                    reason = "retention_bound"
            elif (item["presence"] == "present" and self.purpose and reason == "missing_evidence" and not refs
                  and self.purpose(context["operation_id"], context["input_index"], carrier) == "independent"):
                # Use the actual joint omission proof at the reviewed encoder port.
                for use, _ in self._encoder_uses(source, key[1], item["data_id"]):
                    if use is source:
                        remainder = self.purpose(*key, path)
                    elif self.delivered is not None:
                        remainder = self.purpose(None, use["input_index"], path, instruction_id=use["instruction_id"])
                    else:
                        break
                    if remainder is None:
                        continue
                    if remainder != "independent":
                        break
                    source_rows = list(_at_version(use, item["data_id"], self.demand))
                    result, basis, indexes = _decision(source_rows, path, [], "value", True)
                    if result == "Excess":
                        status, reason = result, basis
                        evidence = dict(source_assessment_id=use["id"], source_evidence=indexes)
                    break
        if item.get("member_contract"):
            view["member_contract"] = item["member_contract"]
        if item.get("member_type"):
            view["member_type"] = item["member_type"]
        return dict(**context, **view, path=path, excluded_paths=holes, property="value",
                    presence=item["presence"], status=status, basis=reason, evidence=refs,
                    source_operation=key[0], source_data_id=item["data_id"], **evidence)

    def _outside_purpose(self, context, item, rows):
        """A possible error of the carrier does not give its contents a use."""
        op, slot = context["operation_id"], context["input_index"]
        if (not item["path"] or type(item["path"][-1]) is not str or item["presence"] == "unknown"
                or item["presence"] == "conditional" and not item.get("member_evidence", {}).get("present")
                or self.serialization.encoding[item["operation_id"]].get("custom")):
            return False
        if self.ops[op]["record"]["op"] != "write" and not rows:
            return False
        if any(r["remainder"] == "unresolved" for r in self.reviews.get((op, slot), ())):
            return False
        # An explicit byte requirement, unmatched interface or any other
        # independent content obligation still applies to this recipient.
        return all(row["status"] == "unresolved" and row["demand_refs"] and all(
            rule == "unreviewed_purpose" or rule.startswith("outcome_gap:")
            for ref in row["demand_refs"] for rule in self.demand[ref]["rules"])
            for _, row in rows)

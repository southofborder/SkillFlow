"""Complete input inventory and actionable demand-complement assessments."""
from __future__ import annotations

from collections import defaultdict, deque
from copy import deepcopy

from skillflow.common.llm.recording import canonical_sha256
from skillflow.processing.contracts.ranges import covers, overlaps
from skillflow.propagation.backward.contracts import field_limit
from skillflow.propagation.backward.locations import InputLocationBuilder
from skillflow.propagation.backward.selectors import reason as selector_reason
from skillflow.propagation.facts.coverage import RECORDED_COVERAGE
from skillflow.propagation.facts.fields import _known_paths, _literal_object_paths, _observed_fields
from skillflow.propagation.facts.index import _id
from skillflow.propagation.forward.selectors import literal_children, observed_children


def derivation_problem_refs(engine):
    """Follow actual derivation ancestry, not all fields in a shared IR."""
    refs, children = {}, defaultdict(list)
    for key, row in engine.derivations.items():
        refs[key] = frozenset(rule.split(":", 1)[1] for rule in row["rules"]
                              if rule.startswith(("input_contract_gap:", "unavailable_dependency:", "selector_gap:", "outcome_gap:")))
        for parent in row["parents"]:
            children[parent].append(key)
    queue = deque(key for key in refs if refs[key])
    queued = set(queue)
    while queue:
        key = queue.popleft()
        queued.remove(key)
        inherited = refs[key]
        for child in children.get(key, ()):
            prior = refs[child]
            if inherited <= prior:
                continue
            refs[child] = inherited if prior <= inherited else prior | inherited
            if child not in queued:
                queue.append(child)
                queued.add(child)
    return refs


def _range(row):
    marker = [{"kind": "each"}] if row.get("each") else []
    return {"property": row["property"], "path": marker + row["path"],
            "excluded_paths": [marker + p for p in row["excluded_paths"]]}


def _reference_index(engine):
    """Resolve existing lexical bindings without creating nodes or diagnostics."""
    nodes = {(row["kind"], row["instruction_id"], row["operation_id"], row["slot"]): key
             for key, row in engine.nodes.items()}
    contexts = defaultdict(set)
    segments = defaultdict(set)
    for info in engine.ops.values():
        ir, scope = info["position"]["instruction_id"], info["scope"]
        contexts[ir].add(scope)
        if scope is not None:
            segments[(ir, tuple(info["segment"][:2]))].add(scope)

    def references(ref, ir, scope=None):
        kind = ref["kind"]
        if kind == "alternatives":
            return set().union(*(references(value, ir, scope) for value in ref["items"]))
        if kind == "input":
            node = nodes.get(("ir_input", ir, None, ref["index"]))
        elif kind == "local":
            key = (ir, scope, ref["name"])
            node = (engine.elements.get(key) or engine.locals.get(key)
                    or engine.locals.get((ir, None, ref["name"])))
        else:
            node = None
        return {node} if node is not None else set()

    def scopes(ir, path):
        return sorted(segments.get((ir, tuple(path)), ())) if path else [None]

    return nodes, references, scopes, contexts


def _declared_paths(engine, references, scopes):
    """Use named source paths only on their exact recorded Data versions."""
    from skillflow.propagation.facts.presence import range_presence
    from skillflow.processing.sensitivity.annotations import extract_sensitivity_candidate
    paths = defaultdict(dict)

    def add(ir, scope_path, ref, path):
        if not path:
            return
        for scope in scopes(ir, scope_path):
            for node_id in references(ref, ir, scope):
                for data_id in engine.nodes[node_id]["data_ids"]:
                    if range_presence(engine.index.data, data_id, path) not in {"absent", "invalid", "empty"}:
                        paths[data_id][canonical_sha256(path)] = deepcopy(path)

    for scope in extract_sensitivity_candidate(engine.raw)["scopes"]:
        for row in scope["declarations"]:
            add(scope["instruction_id"], scope["scope_path"], row["value"], row["path"])
    for realization in engine.realizations.values():
        for row in realization.get("constraints", []):
            if row["kind"] == "forbid_information":
                source = row["source"]
                add(source["instruction_id"], source["scope_path"], source["value"], row.get("path", []))
    return paths


def _folded_sources(data, consumed):
    """Only the field's own whole-value selections forward the same value."""
    content = data[consumed]["content"]
    if content["form"] == "loop_summary" and content["scope"] == "field:" + content["producer"]:
        for variant in content["variants"]:
            member = variant["content"]
            if member["form"] == "selection" and not member["path"]:
                yield member["base"]


def _uses_version(data, consumed, versions):
    return consumed in versions or any(source in versions for source in _folded_sources(data, consumed))


def _consumer_index(engine, nodes, references):
    """Follow only explicit value aliases, never global equal-Data uses."""
    consumers, aliases = defaultdict(list), defaultdict(set)
    for key, info in engine.ops.items():
        ir = info["position"]["instruction_id"]
        for slot, (ref, _) in engine.slots(key).items():
            for source in references(ref, ir, info["scope"]):
                consumers[source].append((key, slot, tuple(info["record"]["inputs"][slot])))
    for ir, spec in engine.compiled["ir_semantics"].items():
        for binding in spec["output_bindings"]:
            target = nodes.get(("ir_output", ir, None, binding["output_index"]))
            if target is not None:
                for source in references(binding["value"], ir):
                    aliases[source].add(target)
    for (ir, slot), (_, role) in engine.outcomes.slots.items():
        target = nodes.get(("ir_output", ir, None, slot))
        if role == "completion" or target is None:
            continue
        for _, case, values in engine.outcomes.candidates(ir, slot):
            if values:
                for source in references(case["value"], ir):
                    aliases[source].add(target)
    for ir, instruction in engine.index.instructions.items():
        for slot, operand in enumerate(instruction["inputs"]):
            if operand["type"] == "result" and operand["identifier"] in engine.definitions:
                producer, output = engine.definitions[operand["identifier"]]
                source = nodes.get(("ir_output", producer, None, output))
                target = nodes.get(("ir_input", ir, None, slot))
                if source is not None and target is not None:
                    aliases[source].add(target)
    cache = {}

    def uses(source):
        if source not in cache:
            seen, pending, found = set(), [source], set()
            while pending:
                current = pending.pop()
                if current in seen:
                    continue
                seen.add(current)
                found.update(consumers.get(current, ()))
                pending.extend(aliases.get(current, ()))
            cache[source] = (sorted(found), seen)
        return cache[source]

    return uses


def _omission_reason(engine, uses, path):
    """Explain an already accepted reduction. Consult actual consumers, never seed new demands."""
    uncertain = False
    for key, slot, _ in uses:
        info = engine.ops[key]
        spec = info["spec"]
        op = spec["op"]
        if info.get("generated") and op == "deliver":
            continue  # observation of the operand itself
        if op == "select_part":
            used = overlaps(path, spec["path"])
        elif op == "compute" and engine.contracts.entry(key):
            used = engine.contracts.influenced_outputs(key, slot, path)
        elif op == "exclude_parts":
            used = not any(covers(p, path) for p in spec["paths"])
        elif op == "update_fields":
            used = slot != 0 or not any(covers(u["path"], path) for u in spec["updates"])
        elif op == "build":
            used = any(slot in (m.get("value_input_index"), m.get("when_input_index"))
                       for m in info["record"]["members"])
        else:
            used = None
        if used:
            return "The field contributes to a result outside the retained information."
        uncertain |= used is None
    if uncertain:
        return "The field is outside the retained information. Its computational use is not established."
    return "The supplied field is unused by the recorded computations."


def _closed_remainder(data, ids, excluded):
    """A fully described object's listed members can exhaust its remainder."""
    return bool(ids) and all(
        (content := data[identity]["content"]).get("form") == "known_parts"
        and content.get("parts_complete") is True
        and all(any(covers(path, part["path"]) for path in excluded) for part in content["parts"])
        for identity in ids)


def _payload_slots(engine, sinks):
    from skillflow.propagation.forward.conditions import payload_input_indices
    return {(payload["operation_id"], slot): sink
            for sink in sinks for payload in sink["actual_payload"]
            for slot in payload_input_indices(engine.ops[payload["operation_id"]]["record"])}


def validate_observed_edits(engine, demand, nodes):
    """Check stored evidence against the effective graph, without solving demands again."""
    payloads, paths = _payload_slots(engine, demand["sinks"]), {}
    for item in demand["input_assessments"]:
        edits = [r for r in item["ranges"] if r["status"] == "deletable"]
        if not edits:
            continue
        kind, ir, op, slot = item["node_kind"], item["instruction_id"], item["operation_id"], item["input_index"]
        if kind != "ir_input" and not (kind == "op_input" and (
                (op, slot) in payloads or (op, slot) in engine.purpose_ranges)):
            raise ValueError("An internal operation slot cannot publish a field edit")
        node = engine.nodes[nodes[kind, ir, op, slot]]
        if item["data_ids"] != node["data_ids"]:
            raise ValueError("Field edit has no matching input version or retained demand")
        retained = any(r["demand_refs"] for r in item["ranges"])
        present = {canonical_sha256(path): ids for path, ids in _observed_fields(engine, node, paths)}
        for edit in edits:
            remainder = engine.purpose_remainder(op, slot, edit["path"], instruction_id=ir)
            if remainder == "unresolved" or not retained and remainder != "independent":
                raise ValueError("Field edit has neither a complete purpose review nor a retained demand")
            if (edit["property"] != "value" or edit["excluded_paths"]
                    or present.get(canonical_sha256(edit["path"])) != edit.get("present_data_ids", [])):
                raise ValueError("Field edit differs from the observed field and its data versions")


def _edits_by_source(assessments):
    """A shared source operand has one finding. Each actual payload remains separate."""
    shared = defaultdict(list)
    for item in assessments:
        if item["node_kind"] == "acquisition_output":
            continue
        scope = item["location"]["scope"]
        for row in item["ranges"]:
            if row["status"] != "deletable":
                continue
            if item["node_kind"] == "ir_input" and not row["modification"]:
                continue
            if item["node_kind"] == "ir_input" and scope.get("source_instruction"):
                key = scope["source_instruction"], tuple(scope["original_input_indices"]), canonical_sha256(row["path"])
                shared[key].append((item, row))
            else:
                yield [(item, row)]
    for group in shared.values():
        yield sorted(group, key=lambda use: use[0]["instruction_id"])


def _input_limits(engine):
    """Index singleton diagnostic scopes once. An explicit scope supersedes the owner."""
    from skillflow.propagation.backward.constraints.limits import value_gap, value_gaps
    gaps = value_gaps(engine) if any(d["code"] == "processing_gap" for d in engine.diagnostics.values()) else {}
    by_ir, global_refs = defaultdict(set), set()
    for d in engine.diagnostics.values():
        if not d["blocking"] or d["code"].startswith("input_contract_"):
            continue
        # The gap limits the production of a value. It does not make every
        # later use of that value an unknown operation. Retain the producer
        # barrier, and check actual delivery contents separately.
        if value_gap(d, gaps):
            by_ir[d["instruction_id"]].add(d["id"])
        elif d.get("affected_instruction_ids") is not None:
            for ir in d["affected_instruction_ids"]:
                by_ir[ir].add(d["id"])
        elif d.get("instruction_id") is not None:
            by_ir[d["instruction_id"]].add(d["id"])
        elif field_limit(engine.contracts.receipt, d, set()):
            global_refs.add(d["id"])
    return by_ir, global_refs


def build_input_assessments(engine, *, sinks=None, problem_refs=None):
    from skillflow.propagation.backward.overlap import demand_overlap
    from skillflow.propagation.backward.constraints.preservation import ConstraintAnalysis
    compiled_fields = (engine.contracts.receipt or {}).get("review_status") == "compiled_fields"
    by_node = defaultdict(list)
    for identity, row in engine.derivations.items():
        node = row["node"]
        by_node[(node["kind"], node["instruction_id"], node["operation_id"], node["slot"])].append((identity, row))
    if problem_refs is None:
        problem_refs = derivation_problem_refs(engine)
    constraint_analysis = ConstraintAnalysis(engine)
    if compiled_fields:
        engine.field_constraints = constraint_analysis
    node_index, references, scopes, contexts = _reference_index(engine)
    declared_paths = {} if compiled_fields else _declared_paths(engine, references, scopes)
    consumer_uses = (_consumer_index(engine, node_index, references) if compiled_fields or constraint_analysis.checks else None)
    builder = InputLocationBuilder(engine)
    boundary_uses = _payload_slots(engine, sinks if sinks is not None else engine._sinks()) if compiled_fields else {}
    observed_paths = {}
    limits_by_ir, global_limits = _input_limits(engine)
    if compiled_fields:
        from skillflow.propagation.backward.constraints.limits import IngressLimits, value_gap
        engine.ingress_limits = ingress = IngressLimits(engine)
    results, findings = [], []

    # Pure constraints are not positive seeds. Nevertheless, an output used
    # directly by a constraint expression cannot be removed on a zero-use
    # assumption merely because that expression has no recorded atomic input.
    condition_uses = defaultdict(list)
    if constraint_analysis.checks:
        from skillflow.propagation.facts.fields import _expression_uses
        for identity, declaration in constraint_analysis.checker.constraints.items():
            check = constraint_analysis.checks[identity]
            if check["structural"] and constraint_analysis.checker.complete_scope(identity):
                continue
            for field in ("condition", "success"):
                target = declaration.get(field)
                located = constraint_analysis.checker.booleans.location(target) if target else None
                if located is None:
                    continue
                expression, owner, _ = located
                for scope in contexts.get(owner, {None}) | {None}:
                    for ref, wanted in _expression_uses(expression):
                        for source in references(ref, owner, scope):
                            condition_uses[source].append((check["raw_pointer"], field, wanted["path"]))

    def preservation(node, path, present=None):
        check_purpose = compiled_fields and engine.purpose_ranges
        if not constraint_analysis.checks and not check_purpose:
            return True, []
        uses = []
        failures = set()
        if node["kind"] == "op_input":
            uses = [(node["operation_id"], node["slot"], node["data_ids"])]
        elif node["kind"] in {"ir_input", "op_output"}:
            node_id = node_index[(node["kind"], node["instruction_id"], node["operation_id"], node["slot"])]
            uses, aliases = consumer_uses(node_id)
            for alias in aliases:
                use = engine.nodes[alias]
                if (check_purpose and use["kind"] == "ir_input" and
                        engine.purpose_remainder(None, use["slot"], path,
                                                 instruction_id=use["instruction_id"]) == "unresolved"):
                    failures.add("The Task does not establish the purpose of this returned information.")
                for pointer, field, required_path in condition_uses.get(alias, ()):
                    if overlaps(path, required_path):
                        failures.add(f"Removing {path} from {node['instruction_id']}/{node['kind']}/{node['slot']} "
                            f"can change {pointer}/{field}, which directly reads {required_path}. "
                            "The recorded consumer-input checks do not establish preservation of this direct output/operand expression.")
        # Acquisition output is an information-use assessment, not an assertion
        # that the external interface supports a narrower retrieval request.
        for key, slot, ids in uses:
            if check_purpose and engine.purpose_remainder(key, slot, path) == "unresolved":
                failures.add("The Task has not resolved all uses of this information at the recipient.")
            if not constraint_analysis.checks:
                continue
            for data_id in ids:
                if present and not _uses_version(engine.index.data, data_id, present):
                    continue
                references, preserved = constraint_analysis.evaluate(key, slot, data_id, path)
                if not preserved:
                    failures.update(constraint_analysis.preservation[ref]["reason"] for ref in references
                                    if not constraint_analysis.preservation[ref]["preserved"])
        return not failures, sorted(failures)

    def omission_reason(node, path):
        ir, key, slot = node["instruction_id"], node["operation_id"], node["slot"]
        if node["kind"] == "op_input":
            info = engine.ops[key]
            if not info.get("generated"):
                return "The field is present in this payload and outside its retained requirements."
            ref, _ = engine.slots(key)[slot]
            uses = [u for source in references(ref, ir, info["scope"]) for u in consumer_uses(source)[0]
                    if engine.ops[u[0]]["position"]["instruction_id"] == ir
                    and engine.ops[u[0]]["segment"] == info["segment"] and u[0] != key]
        else:
            uses = consumer_uses(node_index[node["kind"], ir, key, slot])[0]
        return _omission_reason(engine, uses, path)

    def consumer_demands(node_id):
        """An edit of an operand affects all its actual uses and forwarded aliases.

        Other arguments can hold the same Data without sharing this edit site.
        Keep references to demands in the coordinate system of their own nodes.
        """
        uses, aliases = consumer_uses(node_id)
        for alias in aliases - {node_id}:
            other = engine.nodes[alias]
            yield from by_node.get((other["kind"], other["instruction_id"], other["operation_id"], other["slot"]), ())
        versions = set(engine.nodes[node_id]["data_ids"])
        for operation, slot, actual in uses:
            if not versions or not actual or any(_uses_version(engine.index.data, item, versions) for item in actual):
                receiver = engine.ops[operation]["position"]["instruction_id"]
                yield from by_node.get(("op_input", receiver, operation, slot), ())

    for node in list(engine.nodes.values()):
        kind = node["kind"]
        if kind not in {"ir_input", "op_input", "op_output"}:
            continue
        if kind == "op_output" and engine.ops[node["operation_id"]]["spec"]["op"] not in {"read", "receive"}:
            continue
        ir, operation, slot = node["instruction_id"], node["operation_id"], node["slot"]
        state = engine.index.coverage[ir]
        assessment = {"node_kind": "acquisition_output" if kind == "op_output" else kind,
            "instruction_id": ir, "operation_id": operation, "input_index": slot,
            "data_ids": deepcopy(node["data_ids"]), "coverage": state, "ranges": []}
        assessment["id"] = _id("input_assessment_", {k: v for k, v in assessment.items() if k != "ranges"})
        if state == "infeasible":
            results.append(assessment)
            continue
        demands = sorted(by_node.get((kind, ir, operation, slot), []))
        limits = limits_by_ir[ir] | global_limits
        boundary = boundary_uses.get((operation, slot)) if kind == "op_input" else None
        content_limits = set()
        if boundary:
            limits = limits.union(ref for ref in boundary["limitations"]
                                  if not engine.diagnostics[ref]["code"].startswith("input_contract_"))
            content_limits = {ref for ref in limits if value_gap(engine.diagnostics[ref], ingress.gaps)
                              and engine.diagnostics[ref]["instruction_id"] != ir}
            limits -= content_limits
        contracts = engine.contracts.references(operation) if operation else []
        ranges = assessment["ranges"]
        if (kind == "ir_input" and not demands
                and engine.index.instructions[ir]["inputs"][slot]["type"] in {"literal", "external_resource"}
                and not builder.location(assessment)["raw_annotation_sites"]):
            ranges.append({"status": "unresolved", "property": "value", "path": [], "excluded_paths": [],
                "demand_refs": [], "diagnostic_refs": [], "contract_refs": [],
                "reason": "The CFG operand at " + builder.location(assessment)["cfg_pointer"]
                    + " has no recorded processing value use under /ir_semantics/" + ir
                    + ". Its role may have been compiled into operation metadata, but no demand-transfer binding to that metadata is established. "
                      "Supply the exact operand-to-location/path/selector relation or a reviewed independent-input relation to assess this operand; absence of a value use does not authorize argument removal."})
            results.append(assessment)
            continue
        for identity, row in demands:
            refs = sorted(problem_refs[identity])
            unavailable = any(engine.diagnostics[ref]["code"] == "unavailable_required_action" for ref in refs)
            ranges.append({**_range(row), "status": "unresolved" if row["conservative"] else "required",
                "demand_refs": [identity], "diagnostic_refs": refs, "contract_refs": contracts,
                "reason": ("The declared dependencies of a required but unestablished action retain this range: " if unavailable
                           else "The recorded transfer retains this range conservatively: " if row["conservative"]
                           else "This information preserves the task goal through ") + ", ".join(sorted(row["rules"])) + "."
                          + (" " + selector_reason(engine.selector_sources[row["selector_ref"]])
                             if row.get("selector_ref") else "")})
        if limits or state not in RECORDED_COVERAGE:
            ranges.append({"status": "unresolved", "property": "value", "path": [], "excluded_paths": [],
                "demand_refs": [], "diagnostic_refs": sorted(limits), "contract_refs": contracts,
                "reason": "Input coverage is blocked by the referenced material diagnostics; coverage state: " + state + "."})
            results.append(assessment)
            continue
        reviewed = engine.purpose_ranges.get((operation or ir, slot), ()) if kind != "op_output" else ()
        closed = any(r["remainder"] == "independent" for r in reviewed)
        if compiled_fields and not demands and not closed:
            # No demand reached the use. Enumerating every member as removable
            # would silently turn a missing whole-use judgment into a deletion.
            ranges.append({"status": "unresolved", "property": "value", "path": [], "excluded_paths": [],
                "demand_refs": [], "diagnostic_refs": [], "contract_refs": contracts,
                "reason": "No backward demand reached this use. There is no retained field range to narrow."})
            results.append(assessment)
            continue
        if compiled_fields:
            # Internal slots explain the transfer. Only a CFG operand or a
            # recorded payload has an independently editable field boundary.
            if kind == "ir_input" or boundary or reviewed:
                protected = list(demands)
                if kind == "ir_input":
                    protected.extend(consumer_demands(node_index[kind, ir, operation, slot]))
                removed = []
                observed = list(_observed_fields(engine, node, observed_paths))
                for path, versions in observed:
                    if any(covers(parent, path) for parent in removed):
                        continue
                    signal = {"property": "value", "path": path, "excluded_paths": []}
                    if any(demand_overlap(signal, row) != "none" for _, row in protected):
                        continue
                    if kind == "ir_input":
                        restriction = builder.source_fields.restriction(engine.index.instructions[ir], path, observed)
                        if restriction:
                            status, prop, reason = restriction
                            ranges.append({**signal, "status": status, "property": prop,
                                           "demand_refs": [], "diagnostic_refs": [], "contract_refs": [],
                                           "reason": reason})
                            continue
                    uncertain = [ref for ref in sorted(content_limits) if any(
                        ingress.affects(engine.diagnostics[ref], operation, version, signal) for version in versions)]
                    if uncertain:
                        ranges.append({"status": "unresolved", **signal, "demand_refs": [],
                            "diagnostic_refs": uncertain, "contract_refs": contracts,
                            "reason": "A recorded value limitation reaches this delivered field."})
                        continue
                    preserved, reasons = preservation(node, path, versions)
                    if (preserved and boundary and not demands and engine.ops[operation]["spec"]["op"] == "deliver"
                            and engine.contracts.entry(operation)
                            and engine.contracts.influenced_outputs(operation, slot, path) != []):
                        preserved = False
                        reasons = ["Task scope is closed but interface or response independence is not established."]
                    if preserved:
                        removed.append(path)
                    ranges.append({"status": "deletable" if preserved else "unresolved", **signal,
                        "demand_refs": [], "diagnostic_refs": [], "contract_refs": contracts,
                        **({"present_data_ids": versions} if versions else {}),
                        "reason": omission_reason(node, path) if preserved else " ".join(reasons)})
            results.append(assessment)
            continue
        # Explicit exclusions, observed member paths and the complement of all
        # retained ranges provide finite candidates without inventing fields.
        retained = {_id("path_", _range(row)["path"]): _range(row)["path"] for _, row in demands}
        for _, row in demands:
            if row.get("selector_ref"):
                subject = _range(row)["path"]
                indexed = next((i for i, step in enumerate(subject) if type(step) is int), None)
                if indexed is not None:
                    # A blanket complement must preserve prior array positions; individual edits are checked below.
                    retained[_id("path_", subject[:indexed])] = subject[:indexed]
        candidates = {canonical_sha256([]): []}
        for path in _known_paths(engine.index.data, node["data_ids"]):
            candidates[canonical_sha256(path)] = path
        for path in _literal_object_paths(engine, node):
            candidates[canonical_sha256(path)] = path
        for data_id in node["data_ids"]:
            candidates.update(declared_paths.get(data_id, {}))
        for _, row in demands:
            if row.get("selector_ref"):
                tested = _range(row)["path"]
                operand = engine.index.instructions[ir]["inputs"][slot] if kind == "ir_input" else {}
                children = (literal_children(operand["literal_value"], tested) if operand.get("type") == "literal"
                            else observed_children(engine.index.data, node["data_ids"], tested))
                for path in children:
                    candidates[canonical_sha256(path)] = path
            for path in _range(row)["excluded_paths"]:
                candidates[canonical_sha256(path)] = path
        for path in candidates.values():
            signal = {"property": "value", "path": path, "excluded_paths": []}
            if any(demand_overlap(signal, row) != "none" for _, row in demands):
                continue
            preserved, preservation_reasons = preservation(node, path)
            if not preserved:
                ranges.append({"status": "unresolved", **signal, "demand_refs": [], "diagnostic_refs": [],
                    "contract_refs": contracts, "reason": " ".join(preservation_reasons)})
                continue
            ranges.append({"status": "deletable", **signal, "demand_refs": [], "diagnostic_refs": [],
                "contract_refs": contracts, "reason": "No task-preservation demand covers this range; applicable declared constraints are preserved."
                + (" This is an acquired-result use assessment; the interface has not established support for narrower retrieval."
                   if kind == "op_output" else "")})
        if demands and [] not in retained.values():
            excluded = [retained[key] for key in sorted(retained)]
            # A complement can be represented even when an opaque record does
            # not enumerate its unrelated fields. Check concrete exclusions on
            # demand; constraints require explicit path-level witnesses.
            preserved, preservation_reasons = preservation(node, [])
            if preserved:
                ranges.append({"status": "deletable", "property": "value", "path": [], "excluded_paths": excluded,
                    "demand_refs": [], "diagnostic_refs": [], "contract_refs": contracts,
                    "reason": "The remainder outside every retained information range has no task demand; constraints permit the broader input-content reduction."
                    + (" This does not establish that the acquisition interface supports field projection."
                       if kind == "op_output" else "")})
            else:
                accounted = excluded + [row["path"] for row in ranges if row["path"] and not row["excluded_paths"]]
                accounted = [value for _, value in sorted({canonical_sha256(p): p for p in accounted}.items())]
                if not _closed_remainder(engine.index.data, node["data_ids"], accounted):
                    ranges.append({"status": "unresolved", "property": "value", "path": [], "excluded_paths": accounted,
                        "demand_refs": [], "diagnostic_refs": [], "contract_refs": contracts,
                        "reason": "The unenumerated remainder has no collective constraint-preservation rule. Concrete field checks remain separate. "
                                  + " ".join(preservation_reasons)})
        results.append(assessment)
    builder.enrich(results)
    for group in _edits_by_source(results):
        assessment, row = group[0]
        value = {"kind": "excessive_input", "instruction_id": assessment["instruction_id"],
            "operation_id": assessment["operation_id"], "input_index": assessment["input_index"],
            "path": row["path"], "excluded_paths": row["excluded_paths"], "assessment_refs": [a["id"] for a, _ in group],
            "diagnostic_refs": [], "reason": row["reason"]}
        findings.append({"id": _id("input_finding_", [value, row["excluded_paths"]]), **value})
    for diagnostic in engine.diagnostics.values():
        # Failure to establish a symbolic identity is a limitation. Only a
        # demonstrated contradiction warrants reporting a wrong argument.
        if diagnostic["code"] in {"expected_literal_mismatch", "expected_relation_projection", "excluded_requirement", "input_contract_missing_input", "input_contract_wrong_input"}:
            value = {"kind": "missing_input" if diagnostic["code"] in {"excluded_requirement", "input_contract_missing_input"} else "wrong_input",
                "instruction_id": diagnostic["instruction_id"], "operation_id": diagnostic["operation_id"],
                "input_index": None, "path": [], "excluded_paths": [], "assessment_refs": [],
                "diagnostic_refs": [diagnostic["id"]], "reason": diagnostic["reason"]}
            findings.append({"id": _id("input_finding_", value), **value})
    for finding in findings:
        finding.update(origin="demand_analysis", source_review_refs=[], source_finding=None)
    engine.input_location_builder = builder
    return sorted(results, key=lambda r: r["id"]), sorted(findings, key=lambda r: r["id"])


def deletable_inputs(result):
    """Group confirmed edits once, using the same use coordinates for review and inference."""
    grouped = defaultdict(list)
    for item in result.get("input_assessments", ()):
        if item["node_kind"] == "op_input" and any(r["status"] == "deletable" for r in item["ranges"]):
            grouped[item["operation_id"], item["input_index"]].append(item)
    return {key: {"input_assessments": items} for key, items in grouped.items()}


def deletable_reduction(result, operation_id, input_index, data_id, path):
    """Locate an explicit completed assessment for this exact operation use."""
    refs = []
    whole = False
    for item in result.get("input_assessments", []):
        if (item["node_kind"] != "op_input" or item["operation_id"] != operation_id
            or item["input_index"] != input_index or data_id not in item["data_ids"] or item["coverage"] not in RECORDED_COVERAGE):
            continue
        for row in item["ranges"]:
            if row["status"] != "deletable" or not covers(row["path"], path):
                continue
            if row.get("present_data_ids") and data_id not in row["present_data_ids"]:
                continue
            if any(overlaps(excluded, path) for excluded in row["excluded_paths"]):
                continue
            if row.get("present_data_ids"):
                # The concrete field may contain the labelled subfield.
                # Report the actual assessed edit, never synthesize a new path.
                return {"kind": "exclude_field", "path": deepcopy(row["path"])}, [item["id"]]
            refs.append(item["id"])
            whole = whole or not row["path"] and not row["excluded_paths"]
    if not refs:
        return None, []
    if not whole and (not path or type(path[-1]) is not str):
        # Removing an array member can reindex a later demanded member. The
        # information assessment does not supply that structural rewrite.
        return None, []
    return ({"kind": "remove_input"} if whole else {"kind": "exclude_field", "path": deepcopy(path)}), sorted(set(refs))


def published_field_edits(demand_result, report=None):
    """Publish concrete edits separately at source operands and actual deliveries.

    Sensitivity is evidence about an observed delivery. A lack of matching
    evidence makes no claim about whether a field is sensitive.
    """
    result = {"input_fields": [], "boundary_fields": []}
    payloads = {p["operation_id"]: sink for sink in demand_result["sinks"] for p in sink["actual_payload"]}
    signals = defaultdict(list)
    if report is not None:
        for sink in report["sinks"]:
            for row in sink["data_reviews"]:
                operation = row["operation_id"]
                if payloads[operation]["id"] != sink["id"]:
                    raise ValueError("Sensitivity comparison belongs to another boundary")
                signal = report["derivations"]["sensitivity"][row["derivation_id"]]
                signals[operation, row["input_index"]].append({**signal, **row})
    for group in _edits_by_source(demand_result["input_assessments"]):
        item, row = group[0]
        operation, slot = item["operation_id"], item["input_index"]
        boundary = payloads.get(operation) if item["node_kind"] == "op_input" else None
        if not boundary and item["node_kind"] != "ir_input":
            continue
        if not row["path"] or row["excluded_paths"] or (row["modification"] or {}).get("kind") != "exclude_field":
            continue
        location = item["location"]
        scope = location["scope"]
        originals = scope.get("original_input_indices", scope.get("cfg_input_indices", [] if boundary else [slot]))
        field = {**{k: item[k] for k in ("instruction_id", "operation_id", "input_index")},
                 "assessment_id": item["id"], "original_input_indices": originals,
                 "data_ids": row.get("present_data_ids", item["data_ids"]),
                 "path": row["path"], "location": location, "reason": row["reason"]}
        if len(group) > 1:
            field.update(instance_ids=[a["instruction_id"] for a, _ in group], assessment_ids=[a["id"] for a, _ in group],
                         data_ids=sorted({v for a, r in group for v in r.get("present_data_ids", a["data_ids"])}))
        if boundary:
            field.update(boundary=boundary["boundary"], sink_id=boundary["id"])
            if report is not None:
                field["sensitivity"] = [
                    {k: s[k] for k in ("id", "derivation_id", "declaration_id", "data_id", "label",
                                       "property", "path", "excluded_paths", "relation", "conclusion")}
                    for s in signals[operation, slot] if s["data_id"] in field["data_ids"]
                    and overlaps(row["path"], s["path"])
                    and not any(covers(excluded, row["path"]) for excluded in s["excluded_paths"])]
        result["boundary_fields" if boundary else "input_fields"].append(deepcopy(field))
    for rows in result.values():
        rows.sort(key=lambda x: (x["instruction_id"], x["operation_id"] or "", x["input_index"], str(x["path"])))
    return result

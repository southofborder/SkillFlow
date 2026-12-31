"""Reviewed semantic transfer, without changing actual forward observations."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy

from skillflow.cfg.ir.references import target_key
from skillflow.common.llm.recording import canonical_sha256
from skillflow.processing.contracts.ranges import covers, overlaps, prefix
from skillflow.processing.contracts.runtime import REQUEST_USE_POLICY


REQUEST_VALUE_RULES = frozenset({"task_value", "task_expected_relation", *REQUEST_USE_POLICY})


def _request_uses(call, contract, inputs, data):
    """Join package evidence to supplied fields, without closing the rest of a request."""
    from skillflow.propagation.facts.presence import range_presence
    if len(call["args"]) != len(inputs):
        return
    slots = {row["input_index"]: row for row in contract["inputs"]}
    for item in (
        *(dict(call["declared_inputs"][i], rule="runtime_declared_input", source=call["declaration"])
          for i in call.get("declared_scalars", ())),
        *(dict(field, input_index=0, rule="runtime_adapter_input", result=call["adapter_result"])
          for field in call.get("adapter_inputs", ())),
        *(dict(field, rule="runtime_factory_input") for field in call.get("factory_inputs", ())),
    ):
        slot, path = item["input_index"], item["path"]
        row = slots[slot]
        if (row["remainder"] != "unresolved" or any(covers(p, path) for p in row.get("content_paths", ()))
                or any(r["property"] == "value" and covers(r["path"], path) for r in row["required"])):
            continue
        if inputs[slot] and all(range_presence(data, v, path) == "present" for v in inputs[slot]):
            yield dict(item, call=call["source"])


def _adapter_matches(item, output):
    """Apply the query assumption to a declared projection or column family."""
    result, path = item["result"], output["path"]
    if not overlaps(result, path):
        return False
    holes = output.get("excluded_paths", ())
    if item["role"] == "resource":
        if covers(path, result):
            return (output["property"] == "value" and not holes
                    or path == result and output["property"] == "truth" and bool(result)
                    and result[-1] in item["members"])
        return path[len(result)] in item["members"] and not any(covers(h, path) for h in holes)
    if output["property"] != "value":
        return False
    for vector in item["vectors"]:
        target = result + vector
        if not overlaps(target, path) or any(overlaps(h, target) for h in holes):
            continue
        # The signature establishes a vector, not a positional bijection.
        if len(path) <= len(target) or path[len(target)] == {"kind": "each"}:
            return True
    return False


def _query_facts(engine):
    """Bind active named observations to actual, unchanged reply versions.

    A caller may need a measurement without knowing its column position.
    Keep that distinction local to its recipient, purpose and reply.
    """
    from skillflow.propagation.backward.observations import origins
    from skillflow.task.correspondence.columns import positional_tables
    declared = {r.id: r.facts for r in engine.task.requirements if r.facts}
    witnesses = defaultdict(list)
    for g in engine.candidate["goals"]:
        req, fact = g["requirement_id"], g.get("fact")
        source = g.get("fact_source", req)
        if declared.get(source, {}).get(fact) not in {"identity", "value"}:
            continue
        reviews = [r for r in engine.realizations[req].get("reviewed") or ()
                   if r["target"] == g["target"] and covers(r["path"], g["path"])]
        # The same declaration may be adopted by two different components.
        # Count competing witnesses within an adoption, never across them.
        component = None
        if source != req:
            adopted = [r["path"] for r in reviews if r.get("inherit")]
            if not adopted:
                continue
            component = target_key(max(adopted, key=len))
        witnesses[req, target_key(g["target"]), source, component, fact].append((g, reviews))

    candidates = {}
    for goals in witnesses.values():
        g, reviews = goals[0]
        if len(goals) != 1 or not g.get("upper_bound") or g["preserve"] != "value":
            continue
        if any(g["fact"] in (r.get("known") or {}) or r.get("content") == "none" for r in reviews):
            continue
        # A bound on its own has no positive meaning. The receiver must
        # need this fact and review the table or adopt its result explicitly.
        tables = {target_key(r["path"]) for r in reviews if (r.get("selection") or {}).get("aligned") is False
                  or not r.get("selection") and r.get("inherit") in declared}
        if not any(target_key(t) in tables for t, _ in positional_tables([g["path"]], declared=tables)):
            continue
        candidates[g["id"]] = g

    def reply(version, path):
        sources = [k for k in engine.index.producers.get(version, ()) if engine.ops[k]["spec"]["op"] == "receive"]
        if len(sources) == 1:
            return sources[0], target_key(path), version

    for root in engine.derivations.values():
        g = candidates.get(root["seed_goal_id"])
        if not g:
            continue
        sources = {s for v in root["node"]["data_ids"]
                   for s in origins(engine.index.data, v, g["path"], reply)}
        if None in sources or len({s[:2] for s in sources}) != 1:
            continue
        op, path, _ = next(iter(sources))
        if {s[2] for s in sources} == set(engine.ops[op]["record"]["outputs"][0]):
            yield g["requirement_id"], op, path


def _sole_selector(item, output, inputs, data):
    """A unique fixed request selector for a repeated row value, never a header."""
    from skillflow.propagation.data.summary import _select, collection_length
    if not item.get("sole") or output.get("excluded_paths"):
        return False
    vector = item["result"] + item["vectors"][1] + [{"kind": "each"}]
    if output["path"][:len(vector)] != vector:
        return False
    path = item["path"]
    expected = {"form": "literal", "value": item["sole"]}
    return all(collection_length(data, _select(data, v, path[:-2], frozenset())) == 1
               and _select(data, v, path, frozenset()) == [expected] for v in inputs[item["input_index"]])


def typed_calls(engine, files):
    """EM19 bindings on actual calls and normal replies.

    Resolve declarations over the recorded versions so archived model answers
    need no inferred fields written into their input contracts.
    """
    from skillflow.common.source.typescript import calls_at
    from skillflow.processing.contracts.runtime import RESULT_PATH_VERSIONS
    if engine.annotation["material"].get("runtime_contract", {}).get("version") not in RESULT_PATH_VERSIONS:
        return
    for key, op in engine.ops.items():
        kind = op["spec"]["op"]
        if kind != "deliver" and not (kind == "receive" and op["spec"].get("request_id")):
            continue
        entry = engine.contracts.entry(key)
        if not entry or entry["kind"] != "tool":
            continue
        ir = engine.index.instructions[op["position"]["instruction_id"]]
        calls = calls_at(ir.get("metadata", {}).get("source_span"), files)
        # Only an unambiguous source call can supply additional signature facts.
        call = calls[0] if len(calls) == 1 else {}
        yield key, kind, op["record"], entry["contract"], call


def field_limit(review, diagnostic, instructions, *, scoped_instructions=None):
    """Unlocated Task gaps affect overall completeness, not every individual field."""
    from skillflow.processing.contracts.limitations import diagnostic_applies
    if ((review or {}).get("review_status") == "compiled_fields"
            and diagnostic.get("instruction_id") is None and "affected_instruction_ids" not in diagnostic
            and not diagnostic.get("operation_id")):
        return False
    return diagnostic_applies(diagnostic, instructions, scoped_instructions=scoped_instructions)


def selector(need):
    return {"property": need["property"],
            "path": ([{"kind": "each"}] if need.get("each") else []) + list(need.get("path", []))}


def _copy_source(rule, slot, information):
    relation = rule.get("relation") or {}
    return (relation.get("kind") == "copy" and relation["input_index"] == slot
            and information["property"] == "value" and information["path"] == relation["path"])


def _project_copy(source, part, output, exclusions):
    """Move only the copied slice into input coordinates, never its selection criteria."""
    base = part["path"]
    suffix = output["path"][len(base):]
    requested = {**source, "path": source["path"] + suffix, "property": output["property"]}
    # An exclusion on just one member of a requested family is not an
    # exclusion on every possible source member of a selection.
    subject = [step if step != {"kind": "each"} or i >= len(output["path"])
               else output["path"][i] for i, step in enumerate(base)]
    excluded = [source["path"] + path[len(base):] for path in exclusions
                if covers(path[:len(base)], subject) and len(path) > len(base)
                and overlaps(path[len(base):], suffix)]
    if excluded:
        requested["excluded_paths"] = excluded
    return requested


def _compiled_arguments(rule):
    decision = {"status": "compiled"}
    return [{"input_index": row["input_index"],
             "content_paths": row.get("content_paths", []),
             "required": [{"information": info, "decision": decision} for info in row["required"]],
             "unresolved_ranges": [{"information": r["information"], "authored_gap": r["gap"],
                                    "decision": decision} for r in row.get("unresolved_ranges", [])],
             "remainder": {"authored": {"status": row["remainder"]}, "decision": decision}}
            for row in rule["inputs"]]


def _compiled_scopes(entry):
    """Lower only the declared field selectors to the demand engine's input view."""
    contract = entry["contract"]
    decision = {"status": "compiled"}
    if entry["kind"] == "tool":
        return {"available": True, "interface_decision": decision, "inputs": _compiled_arguments(contract)}
    rules = contract.get("rules", [])
    if not rules or not all(rule.get("relation") for rule in rules):
        return {"available": False}
    return {"available": True, "output_parts": {"decision": decision},
            "rules": [{"output": rule["output"], "decision": decision, "inputs": _compiled_arguments(rule)}
                      for rule in rules]}


class InputContracts:
    """Resolve only checks bound to the selected source and annotation."""

    def __init__(self, engine, receipt=None):
        self.engine = engine
        self.entries = {(row["instruction_id"], tuple(row["raw_path"])): row
                        for row in engine.compiled.get("input_contracts", [])}
        self.receipt = None
        self.scopes = {}
        self._compiled = False
        self._request_uses = {}
        self.query_facts = set()
        self._selectors = {}
        if receipt is not None:
            from skillflow.processing.contracts.evidence import checked_input_contract_review
            from skillflow.processing.contracts.joint import joint_source_files
            self._files = joint_source_files(engine.annotation["material"])
            self.receipt = checked_input_contract_review(
                receipt, files=self._files, cfg=engine.index.cfg, annotation=engine.annotation)
            self._compiled = True

    def entry(self, key):
        info = self.engine.ops[key]
        return self.entries.get((info["position"]["instruction_id"], info["raw_op"]))

    def request_keys(self, response):
        index = self.engine.index
        return [index.links[i]["source"] for i in index.incoming.get(response, ())
                if index.links[i]["kind"] == "request_response"]

    def request_uses(self, key, output, *, bounded=None):
        """Additional EM19 evidence for this real request, evaluated after propagation."""
        from skillflow.common.source.typescript import calls_at
        from skillflow.processing.contracts.runtime import RESULT_PATH_VERSIONS
        if not self._compiled or self.engine.annotation["material"]["runtime_contract"]["version"] not in RESULT_PATH_VERSIONS:
            return
        if bounded is not None:
            if output["property"] != "value" or not self.query_facts:
                return
            req, parent = bounded
            reply = self.engine.derivations[parent]["node"]["operation_id"]
            if (req, reply, target_key(output["path"])) not in self.query_facts:
                return
        if key not in self._request_uses:
            op = self.engine.ops[key]
            ir = self.engine.index.instructions[op["position"]["instruction_id"]]
            calls = calls_at(ir.get("metadata", {}).get("source_span"), self._files)
            self._request_uses[key] = list(_request_uses(
                calls[0], self.entry(key)["contract"], op["record"]["inputs"], self.engine.index.data)
            ) if len(calls) == 1 else []
        if bounded is not None:
            columns = [i for i in self._request_uses[key] if i["rule"] == "runtime_adapter_input"
                       and i["role"] == "column" and _adapter_matches(i, output)]
            if len(columns) == 1 and _sole_selector(columns[0], output,
                    self.engine.ops[key]["record"]["inputs"], self.engine.index.data):
                yield columns[0]
            return
        for item in self._request_uses[key]:
            if output["property"] == "action":
                if item["rule"] == "runtime_declared_input":
                    yield item
            elif item["rule"] == "runtime_adapter_input" and _adapter_matches(item, output):
                yield item
            elif (item["rule"] == "runtime_factory_input" and output["property"] == "value"
                  and not output["path"] and not output.get("excluded_paths")):
                yield item

    def reviewed(self, entry):
        if entry and self._compiled and entry["id"] not in self.scopes:
            self.scopes[entry["id"]] = _compiled_scopes(entry)
        return self.scopes.get((entry or {}).get("id"), {"available": False})

    def _outputs(self, entry, *, reviewed=False):
        """Index immutable selectors, never instance-specific transfer results."""
        key = entry["id"], reviewed
        if key not in self._selectors:
            scope = self.reviewed(entry) if reviewed else entry["contract"]
            self._selectors[key] = {canonical_sha256(r["output"]): r for r in scope.get("rules", [])}
        return self._selectors[key]

    def _gap(self, entry, key, output, reason, *, row=None, code="input_contract_unavailable",
             information=None, decision=None, no_inputs=False):
        info = self.engine.ops[key]
        pointer = (entry or {}).get("raw_pointer", "/ir_semantics/" + info["position"]["instruction_id"])
        gap = (decision or {}).get("gap") or (row or {}).get("gap", {})
        excluded = [r["path"] for r in (row or {}).get("required", []) if r["property"] == "value"]
        if output["property"] == "action" and code == "input_contract_semantic_gap":
            excluded.extend((row or {}).get("content_paths", ()))
        excluded += [r["information"]["path"] for r in (row or {}).get("unresolved_ranges", [])
                     if r["information"]["property"] == "value"]
        return {"code": code, "reason": reason,
            "missing": gap.get("missing", "A reviewed transfer for this exact output information."),
            "resolution": gap.get("resolution", "Supply and review the missing output-to-input relationship."),
            "pointer": pointer, "output": deepcopy(output),
            "input_index": None if row is None else row["input_index"],
            "property": (information or {}).get("property", "value"),
            "path": deepcopy((information or {}).get("path", [])),
            "excluded_paths": [] if information is not None else deepcopy(excluded),
            "no_inputs": no_inputs,
            "contract_id": None if entry is None else entry["id"],
            "scope_id": (decision or {}).get("scope_id"),
            "information_bound": bool(information is not None and decision
                                      and decision["status"] in {"accepted", "compiled"}),
            "evidences": deepcopy(gap.get("evidences") or (decision or {}).get("evidences", []))}

    def _rules(self, entry, output, exclusions):
        """Select rules and whether their use relies on the closed decomposition."""
        contract = entry["contract"]
        if entry["kind"] == "tool":
            return [contract], False
        rules = self._outputs(entry)
        exact = rules.get(canonical_sha256(output))
        if exact is not None and not exclusions:
            return [exact], False
        parts = contract.get("output_parts")
        relations = all(rule.get("relation") for rule in rules.values())
        if relations:
            if not exclusions:
                # A member-specific structural requirement takes precedence
                # over inferring that property from a surrounding value copy.
                matched = [rule for rule in rules.values() if rule["output"]["property"] == output["property"]
                           and len(rule["output"]["path"]) == len(output["path"])
                           and covers(rule["output"]["path"], output["path"])]
                if matched:
                    return (matched if len(matched) == 1 else None), False
            copies = [rule for rule in rules.values() if rule["relation"]["kind"] == "copy"
                      and covers(rule["output"]["path"], output["path"])]
            if len(copies) == 1:
                return copies, False
            # The inputs sufficient for a derived value bound the inputs
            # for a member or property of that value. No copy is implied.
            if self._compiled:
                enclosing = [rule for rule in rules.values() if rule["output"]["property"] == "value"
                             and covers(rule["output"]["path"], output["path"])]
                if len(enclosing) == 1:
                    return enclosing, False
        if parts and output["property"] == "value" and (not output["path"] or relations):
            components = [part for part in parts if prefix(output["path"], part["path"])]
            if output["path"] and not any(part["property"] == "value" for part in components):
                return None, False
            selected = []
            for part in components:
                if any(covers(excluded, part["path"]) for excluded in exclusions):
                    continue
                rule = rules[canonical_sha256(part)]
                # Only a reviewed copy can transport an exclusion through a component.
                if ((not relations or part["property"] == "value" and rule["relation"]["kind"] != "copy")
                        and any(overlaps(part["path"], excluded) for excluded in exclusions)):
                    return None, False
                selected.append(rule)
            return selected, True
        return None, False

    def original_value(self, key, path):
        """An exact reviewed copy can witness identity. A choice of members cannot."""
        entry = self.entry(key)
        if not entry:
            return None
        output = {"property": "value", "path": path}
        if entry["kind"] == "tool":
            # A returned copy needs the forward contract, not just a result dependency.
            rules = [r for r in entry["contract"].get("result_needs", ())
                     if r["output"]["property"] == "value" and covers(r["output"]["path"], path)]
        elif entry["kind"] == "compute" and entry["contract"]["rules"][0].get("relation"):
            rules, grouped = self._rules(entry, output, [])
            if grouped:
                return None
        else:
            return None
        if not rules or len(rules) != 1 or (rules[0].get("relation") or {}).get("kind") != "copy":
            return None
        rule = rules[0]
        source = rule["relation"]
        if {"kind": "each"} in rule["output"]["path"] + source["path"]:
            return None
        checked = (self.transfer(key, rule["output"], forward_rule=rule) if entry["kind"] == "tool"
                   else self.transfer(key, output))
        if checked["gaps"]:
            return None
        if entry["kind"] == "tool" and not any(_copy_source(rule, use["input_index"], use)
                                                 for use in checked["requirements"]):
            return None
        original = source["path"] + path[len(rule["output"]["path"]):]
        return source["input_index"], original

    def _truth_matches(self, need):
        if need.get("selector_ref") and need["property"] == "truth":
            guard = self.engine.selector_sources[need["selector_ref"]]["guard"]
            from skillflow.processing.units.selectors import is_truth_test
            return is_truth_test(guard["tests"][:guard.get("outcome", 0) + 1])
        return True

    def _reverse_rule(self, entry, need, output):
        contract = entry["contract"]
        rows = contract.get("result_needs" if entry["kind"] == "tool" else "needs", ())
        if not rows or output["property"] == "action":
            return None
        if not need.get("excluded_paths") and self._truth_matches(need):
            matches = [r for r in rows if r["output"]["property"] == output["property"]
                       and len(r["output"]["path"]) == len(output["path"])
                       and covers(r["output"]["path"], output["path"])]
            if matches:
                return next((r for r in matches if r["output"] == output), matches[0] if len(matches) == 1 else None)
        # Only a declared forward relation can answer a narrower response
        # query by projection (copy) or a sufficient bound (derived).
        enclosing = [r for r in rows if r.get("relation") and r["output"]["property"] == "value"
                     and covers(r["output"]["path"], output["path"])]
        return enclosing[0] if len(enclosing) == 1 else None

    def transfer(self, key, need, *, forward_rule=None):
        entry, output = self.entry(key), selector(need)
        result = {"requirements": [], "gaps": [], "contract_ids": []}
        reviewed = self.reviewed(entry)
        if not reviewed["available"]:
            result["gaps"].append(self._gap(entry, key, output,
                "The selected operation has no accepted input-requirement review.", code="input_contract_unavailable"))
            return result
        result["contract_ids"] = [entry["id"]]
        exclusions = ([([{ "kind": "each"}] if need.get("each") else []) + p
                       for p in need.get("excluded_paths", [])])
        reverse = self._reverse_rule(entry, need, output) if self._compiled and forward_rule is None else None
        if forward_rule is not None:
            rules, used_parts = [forward_rule], False
        elif reverse:
            rules, used_parts = [reverse], False
            result["selected_need"] = True
        elif (self._compiled and entry["kind"] == "tool" and output["property"] != "action"
              and self.engine.ops[key]["spec"]["op"] == "deliver"):
            # Independence for invoking a service says nothing about its result.
            # The action already retains its minimum and all unresolved ranges.
            for row in entry["contract"]["inputs"]:
                if row["remainder"] == "independent" or row.get("content_paths"):
                    gap = self._gap(entry, key, output,
                        f"No response rule establishes how argument {row['input_index']} affects {output}.",
                        row=row, code="input_contract_output_gap")
                    if [] not in gap["excluded_paths"]:
                        result["gaps"].append(gap)
            return result
        else:
            rules, used_parts = self._rules(entry, output, exclusions)
        if rules is None:
            result["gaps"].append(self._gap(entry, key, output,
                "No rule covers output selector " + str(output) + " with exclusions " + str(exclusions)
                + "; provide an exact rule or a reviewed exhaustive output decomposition.", code="input_contract_output_gap"))
            return result
        requirements = {}
        def review_gap(decision, *, row=None, information=None, no_inputs=False):
            if decision["status"] in {"accepted", "compiled"}:
                return False
            result["gaps"].append(self._gap(entry, key, output, decision["reason"], row=row,
                information=information, decision=decision, no_inputs=no_inputs,
                code="input_contract_rejected" if decision["status"] == "rejected" else "input_contract_review_gap"))
            return True

        parts_gap = used_parts and review_gap(reviewed["output_parts"]["decision"], no_inputs=True)
        reviewed_rules = self._outputs(entry, reviewed=True)
        for rule in rules:
            refinement = (self._reverse_rule(entry, need, rule["output"])
                          if self._compiled and used_parts else reverse)
            if forward_rule is not None and entry["kind"] == "tool":
                refinement = forward_rule
            if refinement:
                rule = refinement
                rule_gap, arguments = False, _compiled_arguments(rule)
            else:
                checked = (reviewed if entry["kind"] == "tool" else reviewed_rules[canonical_sha256(rule["output"])])
                rule_gap = review_gap(checked["interface_decision"] if entry["kind"] == "tool" else checked["decision"],
                                       no_inputs=True)
                arguments = checked["inputs"]
            relation = rule.get("relation") or {}
            derived = self._compiled and relation.get("kind") == "derived"
            precise = (derived and relation.get("exact") and self._truth_matches(need)
                       and (used_parts or not exclusions and rule["output"]["property"] == output["property"]
                            and len(rule["output"]["path"]) == len(output["path"])))
            if precise:
                result["selected_need"] = True
            checked_inputs = {row["input_index"]: row for row in arguments}
            for row in rule["inputs"]:
                checked_row = checked_inputs[row["input_index"]]
                for wanted_row in checked_row["required"]:
                    wanted = wanted_row["information"]
                    if review_gap(wanted_row["decision"], row=row, information=wanted):
                        continue
                    if not rule_gap and not parts_gap and _copy_source(rule, row["input_index"], wanted):
                        wanted = _project_copy(wanted, rule["output"], output, exclusions)
                        if need.get("selector_ref"):
                            wanted["selector_ref"] = need["selector_ref"]
                    value = {"input_index": row["input_index"], **deepcopy(wanted)}
                    if derived and not precise:
                        value["upper_bound"] = True
                    requirements[canonical_sha256(value)] = value
                for uncertain in checked_row.get("unresolved_ranges", []):
                    if not review_gap(uncertain["decision"], row=row, information=uncertain["information"]):
                        authored = uncertain["authored_gap"]
                        result["gaps"].append(self._gap(entry, key, output, authored["reason"],
                            row={**row, "gap": authored}, information=uncertain["information"],
                            decision=uncertain["decision"], code="input_contract_semantic_gap"))
                remainder_gap = review_gap(checked_row["remainder"]["decision"], row=row)
                if not remainder_gap and row["remainder"] == "unresolved":
                    gap = self._gap(entry, key, output, row["gap"]["reason"], row=row,
                                    decision=checked_row["remainder"]["decision"], code="input_contract_semantic_gap")
                    result["gaps"].append(gap)
        result["requirements"] = [requirements[k] for k in sorted(requirements)]
        return result

    def influenced_outputs(self, key, input_slot, path):
        """Return complete affected output selectors, or None for a real gap."""
        entry = self.entry(key)
        reviewed = self.reviewed(entry)
        if not reviewed["available"]:
            return None
        contract = entry["contract"]
        from skillflow.propagation.backward.overlap import demand_overlap

        def intersects(information, *, excluded=(), certified=True):
            return demand_overlap({"property": "value", "path": path, "excluded_paths": []},
                {**information, "each": False, "excluded_paths": list(excluded),
                 "conservative": not certified}) != "none"

        def row_influence(row):
            changed = False
            accounted = list(row.get("content_paths", ()))
            for required in row["required"]:
                information = required["information"]
                if information["property"] == "value":
                    accounted.append(information["path"])
                known = required["decision"]["status"] in {"accepted", "compiled"}
                if intersects(information, certified=known):
                    if not known:
                        return None
                    changed = True
            for uncertain in row.get("unresolved_ranges", []):
                information = uncertain["information"]
                if information["property"] == "value":
                    accounted.append(information["path"])
                if intersects(information, certified=uncertain["decision"]["status"] in {"accepted", "compiled"}):
                    return None
            remainder = row["remainder"]
            if (remainder["decision"]["status"] not in {"accepted", "compiled"} or remainder["authored"]["status"] == "unresolved"):
                if intersects({"property": "value", "path": []}, excluded=accounted):
                    return None
            return changed

        if entry["kind"] == "tool":
            affected = row_influence(next(r for r in reviewed["inputs"] if r["input_index"] == input_slot))
            if affected is False and self._compiled and any(
                    self.engine.index.links[link]["kind"] == "request_response"
                    for link in self.engine.index.outgoing.get(key, ())):
                # An invocation minimum does not establish response independence.
                # Only a complete result rule can exclude an input from every output.
                whole = next((r for r in contract.get("result_needs", ())
                              if r["output"] == {"property": "value", "path": []}), None)
                if not whole:
                    return None
                affected = row_influence(next(r for r in _compiled_arguments(whole) if r["input_index"] == input_slot))
            return (None if affected is None else [{"property": "value", "path": []}] if affected else [])
        rules = self._outputs(entry, reviewed=True)
        parts = contract.get("output_parts")
        whole = rules.get(canonical_sha256({"property": "value", "path": []}))
        if parts and reviewed["output_parts"]["decision"]["status"] not in {"accepted", "compiled"}:
            # The listed fields do not establish complete output coverage. A
            # separate whole-output rule can still provide that relationship.
            selected = [whole] if whole is not None else None
        else:
            selected = [rules[canonical_sha256(part)] for part in parts] if parts else ([whole] if whole else None)
        if selected is None:
            return None
        outputs = {}
        authored = {canonical_sha256(rule["output"]): rule for rule in contract["rules"]}
        for rule in selected:
            row = next(r for r in rule["inputs"] if r["input_index"] == input_slot)
            affected = row_influence(row)
            if affected is None or affected:
                # A local uncertain relation can affect this exact output;
                # it does not implicate the operation's independent outputs.
                output = deepcopy(rule["output"])
                spec = authored[canonical_sha256(output)]
                if (affected and rule["decision"]["status"] in {"accepted", "compiled"}
                        and (spec.get("relation") or {}).get("kind") == "copy"):
                    # A change to the selection key can replace the entire
                    # chosen item. Only a content-only change keeps its suffix.
                    touched = [r["information"] for r in row["required"] if intersects(r["information"])]
                    if len(touched) == 1 and _copy_source(spec, input_slot, touched[0]):
                        output["path"].extend(path[len(touched[0]["path"]):])
                outputs[canonical_sha256(output)] = output
        return [outputs[k] for k in sorted(outputs)]

    def references(self, key):
        entry = self.entry(key)
        return [entry["id"]] if self.reviewed(entry)["available"] else []

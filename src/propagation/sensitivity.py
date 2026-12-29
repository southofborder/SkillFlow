"""Recorded lexical use chains for access-specific sensitivity declarations.

Data can be shared by unrelated reads. A verified Data edge establishes what
was carried, while a lexical occurrence establishes which access supplied it.
"""
from collections import defaultdict, deque

from skillflow.common.llm.recording import canonical_sha256
from skillflow.propagation.backward.outcomes import _route, intrinsic_exception


def _views(data, target):
    """Walk back through recorded whole-value views, never a guard's other inputs."""
    pending = [(target, ())]
    seen = set()
    while pending:
        value, path = pending.pop()
        if value in seen:
            continue
        seen.add(value)
        content = data[value]["content"]
        options = (v["content"] for v in content["variants"]) if content["form"] == "loop_summary" else [content]
        for option in options:
            if option["form"] == "selection" and not option["path"] and option["base"] not in seen:
                base = option["base"]
                steps = ((base, value), *path)
                yield base, steps
                pending.append((base, steps))


class AccessIndex:
    def __init__(self, engine):
        self.engine = engine
        self.consumers = defaultdict(list)
        self.copies = defaultdict(list)
        self.routes = defaultdict(list)
        self.scoped_values = defaultdict(list)
        self.linked_outputs = defaultdict(list)
        self.node = {(n["kind"], n["instruction_id"], n["operation_id"], n["slot"]): k
                     for k, n in engine.nodes.items()}
        for key, info in engine.ops.items():
            ir = info["position"]["instruction_id"]
            for slot, (ref, _) in engine.slots(key).items():
                for node in self._resolve(ref, ir, info["scope"]):
                    self.consumers[node].append((key, slot))
                    self._bind_views(node, node, info["record"]["inputs"][slot])
        for ir, spec in engine.compiled["ir_semantics"].items():
            for binding in spec["output_bindings"]:
                self._bind_output(ir, binding["output_index"], binding["value"])
            for ei, event in enumerate(spec["events"]):
                if event.get("kind") == "for_each":
                    actual = engine.index.records.get(ir, {}).get("events", [])
                    if ei >= len(actual):
                        continue
                    for j, member in enumerate(actual[ei]["instances"]):
                        scope = (ei, j)
                        element = engine.elements.get((ir, scope, event["item"]))
                        for node in self._resolve(event["collection"], ir):
                            self._bind_views(node, node, (member["collection"],))
                            self.scoped_values[node].append((member["collection"], element, {member["element"]}, ir))
                        output = engine.locals.get((ir, None, event.get("output")))
                        if output:
                            for node in self._resolve(event["yield"], ir, scope):
                                self._bind_views(node, node, member["yielded"])
                                for data in member["yielded"]:
                                    self.scoped_values[node].append((data, output, set(engine.nodes[output]["data_ids"]), ir))
        # A public slot may combine several cases. Only the recorded versions
        # of the selected return/raise are copies of its lexical producer.
        for (ir, slot), (_, role) in engine.outcomes.slots.items():
            if role == "completion":
                continue
            for _, case, versions in engine.outcomes.candidates(ir, slot):
                if versions and not intrinsic_exception(case["value"]):
                    self._bind_output(ir, slot, case["value"], versions)
        for link in engine.index.links.values():
            if link["kind"] in {"saved_read", "request_response"}:
                key = link["target"]
                ir = engine.ops[key]["position"]["instruction_id"]
                dest = self.node.get(("op_output", ir, key, 0))
                if dest:
                    self.linked_outputs[link["source"]].append((dest, set(link["data_ids"]), link["kind"]))
        for ir, instruction in engine.index.instructions.items():
            for slot, operand in enumerate(instruction["inputs"]):
                if operand["type"] == "result":
                    owner, output = engine.definitions[operand["identifier"]]
                    src = self.node["ir_output", owner, None, output]
                    dest = self.node["ir_input", ir, None, slot]
                    consumed = engine.nodes[dest]["data_ids"]
                    self.copies[src].append((dest, consumed))
                    produced = engine.nodes[src]["data_ids"]
                    for target in set(consumed).difference(produced):
                        base, _ = _route(engine.index.data, target)
                        if base != target and base not in produced:
                            for version in engine.outcomes.matching_versions([target], produced):
                                self.routes[src, version].append((dest, ((base, target),)))
                    self._bind_views(src, dest, consumed)
                elif operand["type"] == "context_key":
                    for location in engine._operand_locations.get((ir, "input", slot), []):
                        for write in engine.index.entry_writes.get(ir, {}).get(location, []):
                            self.linked_outputs[write].append((self.node["ir_input", ir, None, slot],
                                engine.index.written_values(write, location), "saved_read"))

    def _bind_views(self, src, dest, versions):
        produced = self.engine.nodes[src]["data_ids"]
        for target in set(versions).difference(produced):
            for base, steps in _views(self.engine.index.data, target):
                if base in produced:
                    self.routes[src, base].append((dest, steps))

    def _bind_output(self, ir, slot, ref, versions=None):
        dest = self.node["ir_output", ir, None, slot]
        actual = self.engine.nodes[dest]["data_ids"]
        if versions is not None:
            actual = set(versions).intersection(actual)
        if actual:
            for node in self._resolve(ref, ir):
                self.copies[node].append((dest, actual))
                self._bind_views(node, dest, actual)

    def _resolve(self, ref, ir, scope=None):
        if ref["kind"] == "literal":
            return []
        # Resolve the same feasible alternatives as the demand engine, and
        # omit constants which do not carry any source access.
        return [node for node in self.engine.resolve(ref, ir, scope, alternative=True)
                if self.engine.nodes[node]["data_ids"]]

    def trace(self, starts, edges):
        """Follow recorded value/occurrence pairs, keeping unbound transfers local."""
        allowed_slots, allowed_edges, gaps, seen = set(), set(), set(), set()
        queue = deque(starts)

        def transfer(source, target, dest, matched, views=()):
            if source != target and not matched:
                return
            used = [(source, target, relation, canonical_sha256(parameter)) for _, relation, parameter in matched]
            for base, target in views:
                links = [(base, target, r, canonical_sha256(p)) for t, r, p in edges[base]
                         if t == target and r in {"select", "project"} and p == []]
                if not links:
                    return
                used.extend(links)
            allowed_edges.update(used)
            queue.append((dest, target))
            return True

        while queue:
            node, data = queue.popleft()
            if (node, data) in seen:
                continue
            seen.add((node, data))
            for dest, versions in self.copies[node]:
                if data in versions:
                    queue.append((dest, data))
            # Consecutive selector routes are views of the same base. Allow
            # its recorded edge only after reaching this exact predecessor.
            for dest, steps in self.routes.get((node, data), ()):
                transfer(data, data, dest, (), steps)
            for source, dest, values, ir in self.scoped_values[node]:
                if data != source or not dest:
                    continue
                for target in values:
                    matched = [e for e in edges[data] if e[0] == target]
                    if not matched and target != data:
                        gaps.add((ir, None, "recorded member or yielded value and its collection range"))
                    transfer(data, target, dest, matched)
            for key, slot in self.consumers[node]:
                info = self.engine.ops[key]
                record, spec, ir = info["record"], info["spec"], info["position"]["instruction_id"]
                if data not in record["inputs"][slot]:
                    continue
                allowed_slots.add((key, slot, data))
                for dest, linked, kind in self.linked_outputs[key]:
                    for target in self.engine.nodes[dest]["data_ids"]:
                        if kind == "saved_read" and target not in linked:
                            continue
                        if kind == "request_response" and data not in linked:
                            continue
                        matched = [e for e in edges[data] if e[0] == target]
                        if not matched and data != target and kind == "saved_read":
                            # A link groups versions of one write. A read of
                            # another candidate is neither a copy nor a gap.
                            inputs = record["inputs"][slot]
                            paths = {base: p for base, p in _views(self.engine.index.data, target) if base in inputs}
                            if data in paths:
                                if transfer(data, data, dest, (), paths[data]):
                                    continue
                            elif paths or target in inputs:
                                continue
                            gaps.add((ir, key, "recorded write input and reached storage version"))
                            continue
                        transfer(data, target, dest, matched)
                for output, values in enumerate(record["outputs"]):
                    dest = self.node["op_output", ir, key, output]
                    for value in values:
                        if record.get("alternatives") and not any(
                                data in alt["inputs"][slot] and value in alt["outputs"][output]
                                for alt in record["alternatives"]):
                            continue
                        if value == data:
                            queue.append((dest, value))
                            continue
                        # Which same-Data input supplied a constructed field is
                        # known exactly from the operation's recorded member.
                        matches = [(target, relation, parameter) for target, relation, parameter in edges[data]
                                   if target == value]
                        repeated = any(i != slot and data in xs for i, xs in enumerate(record["inputs"]))
                        if spec["op"] == "compute" and any(r == "field_relation" for _, r, _ in matches):
                            matches = [(t, r, p) for t, r, p in matches
                                       if r == "field_relation" and p[0] == key and p[1] == slot]
                        elif repeated and spec["op"] == "build":
                            fields = [("embed", m["path"]) for m in record["members"] if m["value_input_index"] == slot]
                            fields.extend(("conditional_membership", m["path"]) for m in record["members"]
                                          if m["when_input_index"] == slot)
                            matches = [(t, r, p) for t, r, p in matches if (r, p) in fields]
                        elif repeated and matches:
                            gaps.add((ir, key, "individual repeated input and output range"))
                            continue
                        transfer(data, value, dest, matches)
                        # A guarded operation can publish a view of its result.
                        # Require the recorded input/output alternative above
                        # and a real transfer to the inner result first.
                        if not matches and not repeated:
                            for base, steps in _views(self.engine.index.data, value):
                                inner = [edge for edge in edges[data] if edge[0] == base and
                                         (edge[1] != "field_relation" or (edge[2][0], edge[2][1]) == (key, slot))]
                                transfer(data, base, dest, inner, steps)
        return allowed_slots, allowed_edges, gaps

"""Bind a purpose to the actual occurrence of a carried field."""
from collections import Counter, defaultdict

from skillflow.propagation.forward.conditions import payload_input_indices
from skillflow.propagation.data.summary import content_options

from skillflow.processing.contracts.ranges import covers, prefix
from skillflow.propagation.facts.presence import range_presence


def request_sources(ops):
    """Match an observed exceptional invocation to its single common request.

    A request's purpose precedes its outcome. Only the *input* of that
    invocation can be shared, never a response or a downstream requirement.
    """
    groups = defaultdict(list)
    for key, op in ops.items():
        spec, case = op["spec"], op.get("case")
        if not case or spec["op"] != "deliver" or case.get("guard"):
            continue
        pos = op["position"]
        groups[pos["instruction_id"], pos.get("instance_index"), case["group"]].append(key)
    for keys in groups.values():
        normal = [k for k in keys if ops[k]["case"].get("phase") == "normal"]
        if len(normal) != 1:
            continue
        source = normal[0]
        request = ops[source]["spec"]
        for key in keys:
            case, spec = ops[key]["case"], ops[key]["spec"]
            if case.get("phase") not in {"post_request_error", "local_error"}:
                continue
            # The record includes all actual receiver and argument versions,
            # including their pairing in each feasible call frame.
            if (case["id"] != ops[source]["case"]["id"] and ops[key]["record"] == ops[source]["record"] and
                    all(spec.get(k) == request.get(k) for k in ("target", "receiver", "inputs"))):
                yield key, source


def direct_deliveries(engine):
    """Locate a unique request port for a Task goal on this very instruction's operand.

    Match the reference first. Equal data at another use never binds a goal.
    A matched exceptional outcome shares the normal request's input proof.
    """
    ports = defaultdict(set)
    for sink in engine.index.sinks:
        for key in engine.index.sink_operations(sink):
            op = engine.ops[key]
            if op["generated"] or op["spec"]["op"] not in {"deliver", "write"}:
                continue
            ir = op["position"]["instruction_id"]
            for slot in payload_input_indices(op["record"]):
                ref, role = engine.slots(key)[slot]
                if role == "value" and ref["kind"] == "input":
                    ports[ir, ref["index"]].add((engine.request_sources.get(key, key), slot))
    for (ir, index), matches in ports.items():
        if len(matches) != 1:
            continue
        op, slot = next(iter(matches))
        operand = engine.node_at("ir_input", ir, slot=index)
        versions = engine.ops[op]["record"]["inputs"][slot]
        if versions and set(versions).issubset(engine.nodes[operand]["data_ids"]):
            yield (ir, index), (op, slot)


def content_observations(use, rows, derivations, rule):
    """Upper bounds can prevent omission but cannot certify a positive use."""
    for i, row in rows:
        if row["property"] == "action":
            continue
        for ref in row["demand_refs"]:
            goal = derivations[ref]
            if not {rule, "task_expected_relation"}.intersection(goal["rules"]):
                continue
            proof = dict(requirement_id=goal["requirement_id"], demand_ref=ref,
                         source_assessment_id=use["id"], source_evidence=[i])
            if row["status"] != "required" or goal.get("conservative"):
                proof["remainder"] = "unresolved"
            yield row, goal.get("outcome_data_ids", goal["node"]["data_ids"]), proof


def _project(row, selected, destination):
    """Move a selector through a projection and the enclosing object keys."""
    path, holes = row["path"], row["excluded_paths"]
    if any(covers(p, selected) for p in holes):
        return
    if covers(path, selected):
        if len(path) < len(selected) and row["property"] != "value":
            return
        path = selected
    elif not prefix(selected, path):
        return
    return dict(path=destination + path[len(selected):], property=row["property"],
                excluded_paths=[destination + p[len(selected):] for p in holes if prefix(selected, p)])


class CarriedPurposes:
    """Follow occurrences, not just equal values. Never import a return goal."""

    def __init__(self, engine, demand, serialization, delivered, reviews=None):
        self.engine = engine
        self.serialized = serialization.sources
        self.delivered = delivered
        self.operands = defaultdict(list)
        self.calls = defaultdict(set)
        self.receivers = defaultdict(set)
        self.frames = {}
        self.cache = {}
        if not delivered or not self.serialized:
            return
        instructions = engine.index.instructions
        for use in demand["input_assessments"]:
            if use["node_kind"] != "ir_input":
                continue
            ir = use["instruction_id"]
            meta = instructions[ir].get("metadata", {})
            if "local_call" not in meta or not meta.get("source_instruction"):
                continue
            port = ir, use["input_index"]
            for review in (reviews or {}).get(port, ()):
                self.calls[(*meta.get("call_path", ()), meta["source_instruction"])].add(ir)
                self.operands[port].append((review, set(use["data_ids"]), dict(
                    requirement_id=review["requirement_id"], review_ref=review["review_ref"],
                    remainder=review["remainder"], source_assessment_id=use["id"])))
            for row, ids, proof in content_observations(
                    use, enumerate(use["ranges"]), demand["derivations"], "task_operand"):
                self.calls[(*meta.get("call_path", ()), meta["source_instruction"])].add(ir)
                self.operands[port].append((row, set(ids), proof))
        for sink in demand["sinks"]:
            for payload in sink["actual_payload"]:
                op = payload["operation_id"]
                record = engine.ops[op]["record"]
                for slot in payload_input_indices(record):
                    for version in record["inputs"][slot]:
                        if version in self.serialized:
                            self.receivers[version].add((op, slot))
        if self.operands:
            self.uses = Counter(arg["identifier"] for ir, instruction in instructions.items()
                                if engine.index.coverage.get(ir) != "infeasible"
                                for arg in instruction["inputs"] if arg["type"] == "result")

    def single_recipient(self, op, slot, version):
        return self.receivers.get(version) == {(op, slot)}

    def assigned(self, version, requirement):
        """An explicit destination of this very version disambiguates a shared encoder."""
        return any(requirement in self.delivered.get((op, slot, version), ())
                   for op, slot in self.receivers.get(version, ()))

    def goals(self, op, slot, version, encoder, encoder_slot, source_version):
        return tuple(g for g in self.project(op, slot, version, encoder, encoder_slot, source_version)
                     if "remainder" not in g)

    def project(self, op, slot, version, encoder, encoder_slot, source_version):
        """The carrier, successful encoding and delivery must actually coincide."""
        port = op, slot, version
        if (not self.operands or not self.delivered.get(port) or (op, slot) not in self.receivers.get(version, ())
                or (encoder, source_version) not in self.serialized.get(version, ())):
            return ()
        # A helper that returns this value to a caller has not thereby
        # given the caller's unrelated sends the purpose of its argument.
        sink_ir = self.engine.ops[op]["position"]["instruction_id"]
        path = tuple(self.engine.index.instructions[sink_ir].get("metadata", {}).get("call_path", ()))
        calls = {ir for i in range(1, len(path) + 1) for ir in self.calls.get(path[:i], ())}
        if not calls:
            return ()
        key = encoder, encoder_slot, source_version
        if key not in self.cache:
            source = self.engine.ops[encoder]
            ir = source["position"]["instruction_id"]
            matches = list(self._trace(ir, source["scope"], source["spec"]["inputs"][encoder_slot],
                                       {source_version}, [], [], True, frozenset()))
            # A purpose on a value does not say which of two copies in
            # the same wrapper is needed. Such a choice needs a port goal.
            def identity(goal):
                return goal.get("review_ref") or goal["demand_ref"]
            counts = Counter(identity(g) for g, _, _ in matches)
            self.cache[key] = [m for m in matches if counts[identity(m[0])] == 1]
        # An explicit recipient wins. A different requirement can describe
        # the content of a single-purpose invocation whose action is required.
        scopes = []
        for goal, ir, unique in self.cache[key]:
            if ir not in calls:
                continue
            if goal["requirement_id"] in self.delivered[port] or unique and self.single_recipient(*port):
                scopes.append(goal)
            elif ("demand_ref" in goal or goal.get("remainder") == "unresolved") and not self.assigned(
                    version, goal["requirement_id"]):
                # Ambiguous consumer. A different review cannot close this goal.
                scopes.append(dict(goal, remainder="unresolved"))
        return tuple(scopes)

    def _trace(self, ir, scope, ref, versions, prefix, selected, unique, seen):
        """Walk real bindings towards the caller, composing exact field maps."""
        if ref["kind"] == "input":
            slot = ref["index"]
            instruction = self.engine.index.instructions[ir]
            for row, ids, proof in self.operands.get((ir, slot), ()):
                mapped = _project(row, selected, prefix)
                if mapped and versions <= ids:
                    yield dict(**mapped, **proof, source_data_ids=sorted(versions)), ir, unique
                elif mapped and versions & ids and "demand_ref" in proof:
                    # A goal on one merged alternative precludes omission,
                    # but does not establish a need on the other alternatives.
                    yield dict(**mapped, **proof, remainder="unresolved"), ir, unique
            arg = instruction["inputs"][slot]
            if arg["type"] != "result" or arg["identifier"] in seen:
                return
            name = arg["identifier"]
            producer, output = self.engine.definitions[name]
            rules = self.engine.compiled["ir_semantics"].get(producer, {})
            for binding in rules.get("output_bindings", ()):
                if binding["output_index"] == output:
                    yield from self._trace(producer, None, binding["value"], versions, prefix, selected,
                                           unique and self.uses[name] == 1, seen | {name})
            return
        if ref["kind"] != "local":
            return
        node = self.engine.locals.get((ir, scope, ref["name"])) or self.engine.locals.get((ir, None, ref["name"]))
        if node is None:
            return
        key = self.engine.nodes[node]["operation_id"]
        if key is None or key in seen:
            return
        info = self.engine.ops[key]
        spec, record = info["spec"], info["record"]
        if not versions.issubset(record["outputs"][0]):
            return
        if spec["op"] == "build":
            # Read all alternatives of this particular output, including
            # joined versions. A goal on one alternative cannot cover another.
            shapes = [c for v in versions for c in content_options(self.engine.index.data, v)]
            if any(c["form"] != "known_parts" for c in shapes):
                return
            for part, member in zip(spec["parts"], record["members"]):
                path, slot = part["path"], member["value_input_index"]
                if slot is None or not (covers(path, selected) or covers(selected, path)):
                    continue
                inputs = {p["data"] for c in shapes for p in c.get("parts", ()) if p["path"] == path}
                if inputs and inputs.issubset(record["inputs"][slot]):
                    yield from self._trace(ir, info["scope"], part["value"], inputs,
                                           prefix + path[len(selected):], selected[len(path):], unique, seen | {key})
            return
        if spec["op"] == "select_part":
            slot, selected, operand = 0, spec["path"] + selected, spec["input"]
        elif spec["op"] == "compute":
            copy = self.engine.contracts.original_value(key, selected)
            if copy is None:
                return
            slot, selected = copy
            operand = spec["inputs"][slot]
        else:
            return
        if key not in self.frames:
            frames = self.frames[key] = defaultdict(list)
            for frame in record.get("alternatives") or [record]:
                for version in frame["outputs"][0]:
                    frames[version].append(frame["inputs"])
        inputs = {v for result in versions for frame in self.frames[key][result] for v in frame[slot]}
        if not inputs or spec.get("on_missing") is not None and any(
                range_presence(self.engine.index.data, v, spec["path"]) != "present" for v in inputs):
            return
        yield from self._trace(ir, info["scope"], operand, inputs, prefix, selected, unique, seen | {key})

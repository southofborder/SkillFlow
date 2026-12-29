"""Resolve source uncertainty against actual versions at a delivery."""
from collections import defaultdict

from skillflow.propagation.sensitivity import AccessIndex
from skillflow.propagation.backward.outcomes import intrinsic_exception
from skillflow.propagation.backward.constraints.control import ConstraintLimit
from skillflow.propagation.backward.constraints.ranges import ContentRanges
from skillflow.processing.contracts.ranges import covers, overlaps
from skillflow.processing.contracts.limitations import gap_id


def overlap_information(a, b):
    if not overlaps(a["path"], b["path"]):
        return False
    if any(covers(path, b["path"]) for path in a.get("excluded_paths", [])) or any(
            covers(path, a["path"]) for path in b.get("excluded_paths", [])):
        return False
    for parent, child in ((a, b), (b, a)):
        depth = len(child["path"]) - len(parent["path"])
        if parent["property"] == "presence" and depth > 0:
            return False
        if parent["property"] in {"shape", "cardinality"} and depth > 1:
            return False
    return a["property"] == "value" or b["property"] == "value" or a["property"] == b["property"]


def value_gaps(engine):
    """Only a modeled value limitation can be narrower than its CFG footprint."""
    if (engine.contracts.receipt or {}).get("review_status") != "compiled_fields":
        return {}
    return {gap_id(gap): gap for gap in engine.compiled.get("processing_gaps", ())
            if not gap.get("unmodeled") and not gap.get("control")
            and (gap.get("outputs") or gap.get("locations"))}


def value_gap(diagnostic, gaps):
    if diagnostic["code"] == "processing_gap":
        return gaps.get(diagnostic["reason"].partition(": ")[0])


def raised_sources(engine, sites=()):
    """Use actual intrinsic throw versions for both labels and missing labels."""
    producers = {g["instruction_id"] for g in engine.annotation.get("mapping", {}).get("sensitivity_entry_gaps", ())
                 if g["missing_from"] == "processing"} | set(sites)
    raised = defaultdict(set)
    if not producers:
        return raised
    for (ir, slot), (_, role) in engine.outcomes.slots.items():
        if ir not in producers or role != "throw":
            continue
        target = engine.node_at("ir_output", ir, slot=slot)
        for _, case, versions in engine.outcomes.candidates(ir, slot):
            if versions and intrinsic_exception(case.get("value")):
                raised[ir].update((target, v) for v in versions if v in engine.nodes[target]["data_ids"])
    return raised


def _separate_members(fields, signal, sensitivity, members, *, attribution=None):
    """A text value merges its inputs. Check all parent ranges before encoding."""
    if not members or not fields or not signal["parents"] or "explicit_declaration" in signal["rules"]:
        return False
    compared = fields if attribution is None else attribution
    for parent in signal["parents"]:
        source = sensitivity[parent]
        version = source["data_id"]
        if not fields.get(version) or any(overlap_information({**part, "property": "value"}, source)
                                          for part in compared.get(version, ())):
            return False
        # Unknown presence does not change a member's location if it is emitted.
        # A custom transform or a different frame has no corresponding member.
        if not any(member["data_id"] == version and
                   overlap_information({**member, "property": "value"}, source) for member in members):
            return False
    return True


class IngressLimits:
    def __init__(self, engine):
        self.engine = engine
        self.gaps = value_gaps(engine)
        self.ranges = {}
        self.cache = {}
        self.content = self.access = None
        self.opaque_responses = set()
        self.response_versions = set()
        self.sources = defaultdict(list)
        self.raised = raised_sources(engine)
        outputs = defaultdict(list)
        for node_id, node in engine.nodes.items():
            if node["kind"] == "ir_output":
                outputs[node["instruction_id"]].extend((node_id, data) for data in node["data_ids"])
            if node["kind"] != "op_output":
                continue
            info = engine.ops[node["operation_id"]]
            if info["spec"]["op"] == "receive":
                record = info["record"]
                for frame in record.get("alternatives") or [record]:
                    for output in frame["outputs"]:
                        for version in output:
                            origin = engine.index.data[version]["origin"]
                            if not origin.get("acquired_from"):
                                continue
                            self.response_versions.add(version)
                            inputs = {v for values in frame["inputs"] for v in values}
                            self.opaque_responses.update((d["data"], version) for d in origin.get("dependencies", ())
                                if d["relation"] == "possible" and d["data"] in inputs)
            if info["spec"]["op"] in {"receive", "read"}:
                self.sources[node["instruction_id"]].extend((node_id, data) for data in node["data_ids"])
        for ir, bound in outputs.items():
            if not self.sources.get(ir):
                self.sources[ir] = bound
        for ir, versions in self.raised.items():
            # A missing ingress and a labelled normal reply can belong to
            # the same call. Do not use the reply as a stand-in for the error.
            labelled = {d["value"].get("name") for d in engine.compiled["ir_semantics"][ir].get("sensitivity", [])
                        if d["value"]["kind"] == "local"}
            other = [(node, v) for node, v in self.sources[ir]
                     if (op := engine.nodes[node]["operation_id"]) and
                     engine.ops[op]["spec"].get("output") not in labelled]
            self.sources[ir] = [*sorted(versions), *other]

    def boundary_limits(self, limits, diagnostics, payloads):
        """A caught value matters only on paths that actually carry it."""
        result = set(limits)
        for key, diagnostic in diagnostics.items():
            ir = diagnostic["instruction_id"]
            if diagnostic["code"] == "missing_sensitivity_ingress" and ir in self.raised:
                slots, _, gaps = self._uses(ir)
                if any((p["operation_id"], i, v) in slots for p in payloads
                       for i, values in enumerate(p["inputs"]) for v in values):
                    result.add(key)
                elif not gaps:
                    result.discard(key)
            elif diagnostic["code"] == "unmapped_state_fields":
                fields = self._state_uses(diagnostic["operation_id"])
                if fields is not None:
                    if any(v in fields for p in payloads for ids in p["inputs"] for v in ids):
                        result.add(key)
                    else:
                        result.discard(key)
        return sorted(result)

    def _state_uses(self, operation, *, response_label=False):
        key = (operation, "content") if response_label else operation
        if key not in self.ranges:
            if self.content is None:
                self.content = ContentRanges(self.engine.index.data, engine=self.engine)
            versions = {v for ids in self.engine.ops[operation]["record"]["outputs"] for v in ids}
            try:
                self.ranges[key] = self.content.track(versions, [],
                    opaque_responses=self.opaque_responses if response_label else ())
            except ConstraintLimit:
                self.ranges[key] = None
        return self.ranges[key]

    def _response_label(self, signal, sensitivity, fields):
        """A request can influence an acquired value without supplying its label."""
        seen, pending = set(), list(signal["parents"])
        roots = set()
        while pending:
            ref = pending.pop()
            if ref in seen:
                continue
            seen.add(ref)
            row = sensitivity[ref]
            if "explicit_declaration" in row["rules"]:
                roots.add(row["data_id"])
            pending.extend(row["parents"])
        # A merged response can include versions reached from other states.
        # Only this state's reachable roots contribute to its content limits.
        return roots <= self.response_versions and not roots.isdisjoint(fields)

    def _uses(self, ir):
        if ir in self.cache:
            return self.cache[ir]
        starts = self.sources.get(ir)
        if not starts:
            self.cache[ir] = None
        else:
            if self.content is None:
                self.content = ContentRanges(self.engine.index.data, engine=self.engine)
            if self.access is None:
                self.access = AccessIndex(self.engine)
            slots, edges, gaps = self.access.trace(starts, self.content.edges)
            try:
                fields = self.content.track({data for _, data in starts}, [], allowed_edges=edges)
            except ConstraintLimit:
                # Lexical version identity still bounds the affected uses.
                fields = None
            self.cache[ir] = slots, fields, gaps
        return self.cache[ir]

    def _affected(self, gap):
        ir = gap["instruction_id"]
        versions = set()
        for slot in gap.get("outputs", ()):
            output = self.engine.node_at("ir_output", ir, slot=slot)
            if output:
                versions.update(self.engine.nodes[output]["data_ids"])
        for op in self.engine.ops.values():
            if op["position"]["instruction_id"] != ir:
                continue
            spec, record = op["spec"], op["record"]
            if spec["op"] == "write" and spec["target"] in gap.get("locations", ()):
                # A weak update can also retain the old value.
                for change in record["changes"]:
                    versions.update(set(change["after"]) - set(change["before"]))
        if versions:
            if self.content is None:
                self.content = ContentRanges(self.engine.index.data, engine=self.engine)
            try:
                return self.content.track(versions, [])
            except ConstraintLimit:
                return None

    def affects(self, diagnostic, operation, data, signal):
        if diagnostic["code"] == "unmapped_state_fields":
            fields = self._state_uses(diagnostic["operation_id"])
            return fields is None or any(overlap_information({**item, "property": "value"}, signal)
                                         for item in fields.get(data, ()))
        gap = value_gap(diagnostic, self.gaps)
        if not gap or gap["instruction_id"] == self.engine.ops[operation]["position"]["instruction_id"]:
            return True
        key = diagnostic["id"]
        if key not in self.ranges:
            self.ranges[key] = self._affected(gap)
        fields = self.ranges[key]
        return fields is None or any(overlap_information({**item, "property": "value"}, signal)
                                     for item in fields.get(data, ()))

    def filter(self, limitations, diagnostics, operation, slot, data, signal, relevant, *,
               serialization=None, sensitivity=None):
        result = []
        for identity in limitations:
            diagnostic = diagnostics[identity]
            if not self.affects(diagnostic, operation, data, signal):
                continue
            if diagnostic["code"] == "unmapped_state_fields" and serialization is not None:
                members = serialization.members(operation, slot, data)
                state = diagnostic["operation_id"]
                fields = self._state_uses(state)
                # Only an independently labelled response can use the narrower
                # view. Keep request echoes, explicit mappings and sink limits.
                attribution = None
                if members and fields and self.opaque_responses and self._response_label(signal, sensitivity, fields):
                    attribution = self._state_uses(state, response_label=True)
                if _separate_members(fields, signal, sensitivity, members, attribution=attribution):
                    continue
            if diagnostic["code"] == "missing_sensitivity_ingress":
                uses = self._uses(diagnostic["instruction_id"])
                if uses is not None:
                    slots, fields, gaps = uses
                    if (operation, slot, data) not in slots and not any(ir in relevant for ir, _, _ in gaps):
                        continue
                    if ((operation, slot, data) in slots and fields is not None and data in fields and
                            not any(overlap_information({**item, "property": "value"}, signal) for item in fields[data])):
                        continue
            result.append(identity)
        return result

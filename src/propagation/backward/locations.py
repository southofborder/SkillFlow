"""Deterministic use locations and semantic edit recipes, never a patch engine."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from typing import Literal
from pydantic import JsonValue

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import json_pointer, resolve_pointer, extract_source_lines
from skillflow.cfg.input_removal import synthetic_inputs
from skillflow.common.types import StrictSpec, Text, Index
from skillflow.processing.contracts.joint import joint_source_files
from skillflow.task.targets import EachDemandStep
from skillflow.propagation.data.models import PathStep
from skillflow.propagation.facts.coverage import RECORDED_COVERAGE
from skillflow.processing.contracts.ranges import covers
from skillflow.processing.ports import cfg_slots
from skillflow.propagation.backward.source_fields import SourceFields, local_return_uses, projected_away

Path = list[PathStep | EachDemandStep]


class EditSite(StrictSpec):
    pointer: Text
    role: Text


class SourceSpan(StrictSpec):
    file: Text
    start_line: Index
    end_line: Index
    evidence_origin: Literal["direct", "inherited"]


class AssessmentLocation(StrictSpec):
    cfg_pointer: Text
    raw_annotation_sites: list[EditSite]
    wire_annotation_sites: list[EditSite]
    metadata_binding_sites: list[EditSite]
    source_spans: list[SourceSpan]
    source_resolution: Literal["direct_span", "inherited_span", "annotation_only"]
    generated_origin: Literal["authored_use", "processing_observation", "acquisition_result"]
    scope: dict[str, JsonValue]
    downstream_use_sites: list[EditSite]
    reason: Text


class RetainedInformation(StrictSpec):
    property: Literal["value", "presence", "shape", "cardinality", "truth"]
    path: Path
    excluded_paths: list[Path]


class InputModification(StrictSpec):
    kind: Literal["remove_input", "exclude_field", "keep_ranges", "omit_result_range_at_use"]
    path: Path
    excluded_paths: list[Path]
    retained_information: list[RetainedInformation]
    reason: Text


class RetrievalProjection(StrictSpec):
    status: Literal["established", "unestablished"]
    capabilities: list[dict[str, JsonValue]]
    reason: Text


def use_suffix(operation, slot):
    """Return a real field pointer for a typed consumed slot, not /uses/N."""
    kind = operation["op"]
    if "inputs" in operation:
        if slot < len(operation["inputs"]):
            return ["inputs", slot]
        if slot == len(operation["inputs"]) and operation.get("when") is not None:
            return ["when"]
    if kind == "build":
        at = 0
        for index, part in enumerate(operation["parts"]):
            for field in (["when", "value"] if part.get("when") is not None else ["value"]):
                if at == slot:
                    return ["parts", index, field]
                at += 1
    elif kind == "update_fields":
        return ["input"] if slot == 0 else ["updates", slot - 1, "value"]
    elif kind == "merge":
        return ["incoming", slot, "value"]
    elif kind == "append":
        return ["input"] if slot == 0 else ["value"] if slot == 1 else None
    elif kind == "write":
        index = slot - int(operation.get("input") is not None)
        if index < 0:
            return ["input"]
        return ["controls", index] if index < len(operation.get("controls", ())) else None
    elif "input" in operation and slot == 0:
        return ["input"]
    return None


def record_use_suffix(operation, record, slot):
    """Recorded inactive members may omit value slots; preserve raw identity."""
    if operation["op"] == "build":
        for member, binding in enumerate(record["members"]):
            if binding["when_input_index"] == slot:
                return ["parts", member, "when"]
            if binding["value_input_index"] == slot:
                return ["parts", member, "value"]
        return None
    if operation.get("when") is not None and record.get("when_input_index") == slot:
        return ["when"]
    return use_suffix(operation, slot)


def _member_read(instruction, operations):
    """A source member read already projects its operand. A call may do so only inside its body."""
    from skillflow.common.source.javascript import direct_member_path
    from skillflow.cfg.construction.calls import projection_inputs

    text = instruction.get("metadata", {}).get("script_content", "")
    path = direct_member_path(text.strip()) if text else []
    if path and projection_inputs(instruction["inputs"], path) and instruction["inputs"][0]["type"] != "literal":
        for operation in operations:
            op = operation["value"]
            if (op.get("op") == "select_part" and op["input"] == {"kind": "input", "index": 0}
                    and op["path"] == path):
                return path


def assessed_modification(assessment, row):
    """Translate an established information change, never invent array edits."""
    if row["status"] != "deletable":
        return None, None
    location = assessment.get("location", {})
    if assessment["node_kind"] == "ir_input":
        scope = location.get("scope", {})
        if scope.get("synthetic_transfer"):
            return None, "The transfer has no independent source operand to edit."
        if projected_away(assessment, row["path"]):
            return None, "The source already reads only the selected member. Its siblings are not supplied at this use."
    if location.get("generated_origin") == "processing_observation" and all(
            site["role"] == "observed_processing_context" for site in location.get("raw_annotation_sites", [])):
        return None, "The generated observation has only a processing-context location; no specific source context-supply use is established for a concrete edit. The original observation remains recorded."
    path, excluded = row["path"], row["excluded_paths"]
    retained = {canonical_sha256({k:r[k] for k in ("property", "path", "excluded_paths")}):
                {k:deepcopy(r[k]) for k in ("property", "path", "excluded_paths")}
                for r in assessment["ranges"] if r["status"] in {"required", "unresolved"}}
    if path and not excluded and type(path[-1]) is not str:
        return None, "No member-removal or array-reindexing edit is established for this terminal index/member selector."
    if excluded and any(any(type(step) is int or isinstance(step, dict) for step in p) for p in excluded):
        if not any(r["property"] in {"shape", "cardinality"} and not r["path"] for r in retained.values()):
            return None, "The complement includes collection members but no supported structural retention recipe establishes index, order and cardinality preservation."
    if assessment["node_kind"] == "acquisition_output":
        return {"kind": "omit_result_range_at_use", "path": deepcopy(path), "excluded_paths": deepcopy(excluded),
            "retained_information": [retained[k] for k in sorted(retained)],
            "reason": "Omit the established unused acquired information at the listed downstream uses; retain the acquisition action and its original observation facts."}, None
    if excluded:
        return {"kind": "keep_ranges", "path": deepcopy(path), "excluded_paths": deepcopy(excluded),
            "retained_information": [retained[k] for k in sorted(retained)],
            "reason": "At this supplied use, preserve every listed value and structural information requirement while omitting the assessed complement. This is a semantic range recipe, not a value-only projection or executable patch."}, None
    if not path:
        return {"kind": "remove_input", "path": [], "excluded_paths": [], "retained_information": [],
            "reason": "Omit this entire value from the observed processing context at the listed supplier/result context sites; retain the acquisition and original observation fact."
                if location.get("generated_origin") == "processing_observation" else
                "Remove this entire supplied input use at the listed source/annotation sites; update its source-level argument relationship without erasing the original analysis fact."}, None
    return {"kind": "exclude_field", "path": deepcopy(path), "excluded_paths": [], "retained_information": [],
        "reason": "Omit this exact field at the assessed use, preserving its containing object/member identity and other required information."}, None


def _limit_shared_edits(assessments, data, engine=None):
    """Keep per-invocation evidence, but edit a shared operand only across all feasible uses."""
    from skillflow.propagation.facts.presence import range_presence
    groups = defaultdict(list)
    for item in assessments:
        scope = item["location"]["scope"]
        if item["node_kind"] == "ir_input" and scope.get("source_instruction") and item["coverage"] != "infeasible":
            groups[scope["source_instruction"], tuple(scope["original_input_indices"])].append(item)
        elif engine is not None and item["node_kind"] == "op_input" and item["coverage"] in RECORDED_COVERAGE:
            operation, slot = item["operation_id"], item["input_index"]
            info = engine.ops[operation]
            spec, case = info["spec"], info.get("case")
            if spec["op"] not in {"deliver", "write"}:
                continue
            # A post-send exception can use the same request without a response ID.
            # Keep the per-outcome proof separate from editing that common argument.
            ref = engine.slots(operation).get(slot, (None,))[0]
            source = scope.get("source_instruction", item["instruction_id"])
            if case and ref:
                identity = (case["group"], canonical_sha256(ref))
                if ref["kind"] == "input" and scope.get("source_instruction"):
                    identity = ("operand", tuple(scope["original_input_indices"]))
                elif ref["kind"] == "local":
                    identity = (case["group"], tuple(sorted(item["data_ids"])))
            elif scope.get("source_instruction"):
                identity = info["raw_op"]
            else:
                continue
            groups[source, spec["op"], spec["target"], slot, identity].append(item)

    callers = local_return_uses(engine, (
        a for a in assessments if a["node_kind"] == "ir_input" and a["coverage"] != "infeasible"
    )) if engine is not None else {}
    for group in groups.values():
        returns = [use for item in group if item["node_kind"] == "ir_input"
                   for use in callers.get((item["instruction_id"], item["input_index"]), ())]
        if len(group) < 2 and not returns:
            continue
        # A removable parent in one invocation can support a narrower edit in
        # another. Snapshot these facts before restricting any wider edits.
        # The cited counterexample must survive reordering by saved assessment ID.
        group.sort(key=lambda item: item["instruction_id"])
        returns.sort(key=lambda pair: pair[0]["instruction_id"])
        paths, edits = defaultdict(list), defaultdict(list)
        for item in group:
            for row in item["ranges"]:
                if (row["modification"] or {}).get("kind") == "exclude_field":
                    paths[item["id"]].append(row["path"])
                    edits[canonical_sha256(row["path"])].append(row)
        for ret, _ in returns:
            paths[ret["id"]] = [r["path"] for r in ret["ranges"]
                                if r["status"] == "deletable" and not r["excluded_paths"]]
        for rows in edits.values():
            path = rows[0]["path"]
            # Inlined returns are handoffs, never separate editable sites.
            # Their callers can establish independence by projecting siblings.
            shared = [ret for ret, uses in returns if not (uses and all(
                u["coverage"] in RECORDED_COVERAGE and projected_away(u, path) for u in uses))]
            for item in group + shared:
                if any(covers(parent, path) for parent in paths[item["id"]]):
                    continue
                if item["coverage"] in RECORDED_COVERAGE and item["data_ids"] and all(
                        range_presence(data, value, path) in {"absent", "empty"} for value in item["data_ids"]):
                    continue
                for row in rows:
                    row.update(modification=None, modification_limit=(
                        "The same source operand does not establish this field removal at " + item["instruction_id"] + "."))
                break


class InputLocationBuilder:
    def __init__(self, engine):
        self.engine = engine
        self.raw = engine.raw
        self.mapping = engine.annotation["mapping"]
        self.files = joint_source_files(engine.annotation["material"])
        self.targets = engine.targets
        self.operations = [x for x in self.targets.values() if x.get("domain") == "transfer" and x.get("kind") == "operation"]
        self.by_raw = {(x["instruction_id"], tuple(x["raw_path"])): x for x in self.operations}
        self.operations_by_ir = defaultdict(list)
        for operation in self.operations:
            self.operations_by_ir[operation["instruction_id"]].append(operation)
        self.uses = defaultdict(list)
        self.other_uses = defaultdict(list)
        for target in self.targets.values():
            if target.get("kind") == "input_use":
                self.uses[(target["instruction_id"], tuple(target["operation_raw_path"]))].append(target)
            elif target.get("kind") in {"output_binding", "segment_return", "collection"}:
                self.other_uses[target["instruction_id"]].append(target)
        self.cfg = {ir["id"]: json_pointer("blocks", bid, "instructions", i)
                    for bid, block in engine.index.cfg["blocks"].items() for i,ir in enumerate(block["instructions"])}
        self.fields = (engine.contracts.receipt or {}).get("review_status") == "compiled_fields"
        self.source_fields = SourceFields(self.files, engine.compiled["realizations"]) if self.fields else None
        self.original_ports = {}
        edges = getattr(engine, "input_edges", None)
        if edges is not None:
            if edges["effective_cfg_sha256"] != canonical_sha256(engine.index.cfg):
                raise ValueError("The source port mapping belongs to a different effective CFG")
            for row in edges["decisions"]:
                slot = row["effective_input_index"]
                if slot is not None:
                    for instance in row.get("instance_ids", [row["instruction_id"]]):
                        self.original_ports[instance, slot] = row["input_index"]
            if self.original_ports.keys() != {(ir, i) for ir, instruction in engine.index.instructions.items()
                                               for i in range(len(instruction["inputs"]))}:
                raise ValueError("Source port mapping does not cover the effective CFG inputs")
        self._locations = {}
        self._consumers = None

    def _site(self, target, slot, role="actual_input"):
        suffix = use_suffix(target["value"], slot)
        if suffix is None:
            raise ValueError("A consumed input has no actual editable source field")
        pointer = target["pointer"] + json_pointer(*suffix)
        resolve_pointer(self.raw, pointer)
        return {"pointer": pointer, "role": role}

    def _record_site(self, target, info, slot, role="actual_input"):
        suffix = record_use_suffix(target["value"], info["record"], slot)
        if suffix is None:
            raise ValueError("A recorded input has no source use at its recorded member/control position")
        pointer = target["pointer"] + json_pointer(*suffix)
        resolve_pointer(self.raw, pointer)
        return {"pointer": pointer, "role": role}

    def _downstream_uses(self, node):
        if self._consumers is None:
            from skillflow.propagation.backward.assessments import _reference_index, _consumer_index
            nodes, refs, _, _ = _reference_index(self.engine)
            receivers = defaultdict(set)
            for key, info in self.engine.ops.items():
                ref = info.get("receiver")
                if ref is not None:
                    for source in refs(ref, info["position"]["instruction_id"], info["scope"]):
                        receivers[source].add(key)
            self._consumers = (nodes, _consumer_index(self.engine, nodes, refs), receivers)
        nodes, consumers, receivers = self._consumers
        uses, aliases = consumers(nodes[node])
        for consumer, slot, _ in uses:
            info = self.engine.ops[consumer]
            target = self.by_raw.get((info["position"]["instruction_id"], info["raw_op"]))
            if target:
                yield self._record_site(target, info, slot, "downstream_result_use")
        for consumer in sorted({key for alias in aliases for key in receivers.get(alias, ())}):
            info = self.engine.ops[consumer]
            target = self.by_raw[(info["position"]["instruction_id"], info["raw_op"])]
            yield {"pointer": target["pointer"] + "/receiver", "role": "receiver"}

    def _wire(self, site):
        paths = self.mapping.get("wire_paths", {})
        parent = site["pointer"]
        while parent not in paths:
            if not parent:
                return None
            parent = parent.rpartition("/")[0]
        pointer = paths[parent] + site["pointer"][len(parent):]
        # Flat transforms preserve input field suffixes. A mapped container is
        # retained only if the selected wire object actually resolves it.
        wire = self.engine.annotation.get("wire_annotation")
        if wire is not None:
            try:
                resolve_pointer(wire, pointer)
            except (KeyError, IndexError, TypeError, ValueError):
                return {"pointer": paths[parent], "role": "mapped_operation_context"}
        return {"pointer": pointer, "role": site["role"]}

    def _sources(self, sites, ir):
        spans = {}
        for site in sites or [{"pointer": json_pointer("ir_semantics", ir)}]:
            parents = [x["pointer"] for x in self.operations_by_ir[ir] if site["pointer"] == x["pointer"] or site["pointer"].startswith(x["pointer"] + "/")]
            pointer = max(parents, key=len) if parents else site["pointer"]
            direct = bool(parents)
            while pointer:
                try:
                    value = resolve_pointer(self.raw, pointer)
                except (KeyError, IndexError, TypeError, ValueError):
                    value = None
                evidence = value.get("evidences", []) if isinstance(value, dict) else []
                for item in evidence:
                    if "file" not in item or item["file"] not in self.files:
                        continue
                    extract_source_lines(self.files[item["file"]], item["start_line"], item["end_line"])
                    span = {k:item[k] for k in ("file", "start_line", "end_line")}
                    span["evidence_origin"] = "direct" if direct else "inherited"
                    spans[canonical_sha256(span)] = span
                if evidence and any("file" in item for item in evidence):
                    break
                pointer = pointer.rsplit("/", 1)[0]
                direct = False
        if self.fields and not spans:
            # A CFG span locates the statement, not the particular operand.
            span = (self.engine.index.instructions[ir].get("metadata") or {}).get("source_span")
            if isinstance(span, dict) and span.get("file") in self.files:
                try:
                    extract_source_lines(self.files[span["file"]], span["start_line"], span["end_line"])
                except (ValueError, KeyError, TypeError):
                    return []
                return [{**{k: span[k] for k in ("file", "start_line", "end_line")}, "evidence_origin": "inherited"}]
        return [spans[k] for k in sorted(spans)]

    def location(self, assessment):
        identity = assessment["id"]
        if identity in self._locations:
            return deepcopy(self._locations[identity])
        ir, operation, slot = assessment["instruction_id"], assessment["operation_id"], assessment["input_index"]
        cfg_pointer = self.cfg[ir]
        sites, downstream, scope = [], [], {}
        metadata_sites = []
        origin = "authored_use"
        if assessment["node_kind"] == "ir_input":
            cfg_pointer += json_pointer("inputs", slot)
            if self.fields:
                scope["cfg_input_indices"] = [slot]
            for name, declaration in self.raw["locations"].items():
                for index, reference in enumerate(declaration["operand_refs"]):
                    if reference == {"instruction_id": ir, "side": "input", "index": slot}:
                        metadata_sites.append({"pointer": json_pointer("locations", name, "operand_refs", index),
                            "role": "declared_location_operand_identity"})
            def uses_input(ref):
                return ref == {"kind": "input", "index": slot} or ref.get("kind") == "alternatives" and any(uses_input(r) for r in ref["items"])
            for target in self.operations_by_ir[ir]:
                if target["instruction_id"] == ir:
                    receiver = target["value"].get("receiver")
                    if receiver is not None and uses_input(receiver):
                        sites.append({"pointer": target["pointer"] + "/receiver", "role": "receiver"})
                    for use in self.uses[(ir, tuple(target["raw_path"]))]:
                        if uses_input(use["ref"]):
                            sites.append(self._site(target, use["slot"]))
            for target in self.other_uses[ir]:
                if uses_input(target["ref"]):
                    pointer = target["pointer"] + ("/value" if target["kind"] == "output_binding" else "")
                    resolve_pointer(self.raw, pointer)
                    sites.append({"pointer": pointer, "role": target["kind"]})
        else:
            info = self.engine.ops[operation]
            scope = {"position": deepcopy(info["position"]), "member_scope": None if info["scope"] is None else list(info["scope"])}
            if self.fields and assessment["node_kind"] == "op_input":
                ref = self.engine.slots(operation).get(slot, (None,))[0]
                scope["cfg_input_indices"] = cfg_slots(ref)
                if ref and ref["kind"] == "input":
                    cfg_pointer += json_pointer("inputs", ref["index"])
            if assessment["node_kind"] == "acquisition_output":
                origin = "acquisition_result"
                target = self.by_raw.get((ir, info["raw_op"]))
                if target:
                    sites.append({"pointer": target["pointer"] + "/output", "role": "acquired_result"})
                downstream.extend(self._downstream_uses(("op_output", ir, operation, slot)))
            elif info["raw_op"] is not None:
                target = self.by_raw[(ir, info["raw_op"])]
                sites.append(self._record_site(target, info, slot))
                ref = self.engine.slots(operation).get(slot, (None,))[0]
                if ref and ref["kind"] == "input" and "cfg_input_indices" not in scope:
                    cfg_pointer += json_pointer("inputs", ref["index"])
            else:
                origin = "processing_observation"
                ref = self.engine.slots(operation).get(slot, (None,))[0]
                for target in self.operations_by_ir[ir]:
                    if target["instruction_id"] != ir or tuple(target["segment_path"]) != info["segment"]:
                        continue
                    for use in self.uses[(ir, tuple(target["raw_path"]))]:
                        if use["ref"] == ref:
                            sites.append(self._site(target, use["slot"], "observed_context_supplier"))
                    if ref and ref["kind"] == "local" and target["value"].get("output") == ref["name"]:
                        sites.append({"pointer": target["pointer"] + "/output", "role": "observed_acquisition_or_result"})
                if not sites:
                    sites.append({"pointer": json_pointer("ir_semantics", ir, *info["segment"]), "role": "observed_processing_context"})
        if self.fields and "cfg_input_indices" in scope:
            scope["original_input_indices"] = [self.original_ports.get((ir, i), i) for i in scope["cfg_input_indices"]]
            instruction = self.engine.index.instructions[ir]
            metadata = instruction.get("metadata", {})
            if metadata.get("source_instruction"):
                scope["source_instruction"] = metadata["source_instruction"]
            if synthetic_inputs(instruction):
                scope["synthetic_transfer"] = True
            elif assessment["node_kind"] == "ir_input":
                if slot == 0 and (path := _member_read(instruction, self.operations_by_ir[ir])):
                    scope["member_read"] = path
                if reads := self.source_fields.projections(instruction, slot):
                    scope["projected_reads"] = reads
        sites = list({canonical_sha256(x):x for x in sites}.values())
        downstream = list({canonical_sha256(x):x for x in downstream}.values())
        spans = self._sources(sites, ir)
        value = {"cfg_pointer": cfg_pointer, "raw_annotation_sites": sites,
            "wire_annotation_sites": list({canonical_sha256(v):v for x in sites if (v := self._wire(x))}.values()),
            "metadata_binding_sites": metadata_sites,
            "source_spans": spans, "source_resolution": "direct_span" if any(x["evidence_origin"] == "direct" for x in spans) else "inherited_span" if spans else "annotation_only",
            "generated_origin": origin, "scope": scope, "downstream_use_sites": downstream,
            "reason": "Coordinates locate the selected actual use and genuine source evidence; no source columns, executable patch, or deletion of generated observations is inferred."
                if spans else "The selected material supplies no source span for this use; exact CFG/annotation coordinates remain available without a fabricated source location."}
        self._locations[identity] = value
        return deepcopy(value)

    def projection(self, assessment):
        if assessment["node_kind"] != "acquisition_output":
            return None
        return {"status": "unestablished", "capabilities": [],
                "reason": "No accepted reviewed projection relation is supplied for this exact acquisition pair. Any rejected or unresolved authored claims retain their decisions below. This does not prove that the interface is incapable of projection."}

    def enrich(self, assessments):
        if self.fields:
            self.source_fields.reconcile_copies(assessments, self.engine.index.instructions,
                                                self.engine.compiled["ir_semantics"])
        for assessment in assessments:
            assessment["location"] = self.location(assessment)
            assessment["retrieval_projection"] = self.projection(assessment)
            for row in assessment["ranges"]:
                row["modification"], row["modification_limit"] = assessed_modification(assessment, row)
        if self.fields:
            _limit_shared_edits(assessments, self.engine.index.data, self.engine)
        return assessments

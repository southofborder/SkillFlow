"""Source constraints on editing a field at one CFG operand."""
from collections import defaultdict
import re

from skillflow.common.source.typescript import source_facts

from skillflow.processing.contracts.ranges import overlaps


class SourceFields:
    def __init__(self, files, realizations):
        facts = source_facts(files)
        self.reads = defaultdict(list)
        for read in facts.get("operand_reads", ()):
            span = read["source"]
            self.reads[span["file"], read["operand"]].append((span["start_line"], read["path"]))
        self.functions = facts["functions"]
        self.gaps = defaultdict(list)
        for item in realizations:
            for gap in item["gaps"]:
                # A gap carries source spans and free text, not a structured
                # field selector. Exact names can flag doubt, never necessity.
                names = set(re.findall(r"[\w$]+", gap["reason"]))
                for span in gap["evidences"]:
                    self.gaps[span["file"]].append((span, names, item["requirement_id"]))

    def projections(self, instruction, slot):
        span = instruction.get("metadata", {}).get("source_span")
        operand = instruction["inputs"][slot]
        if not span or operand["type"] != "result":
            return ()
        name = (operand.get("semantic_name") or operand["identifier"]).rsplit(".", 1)[-1]
        paths = [path for line, path in self.reads.get((span["file"], name), ())
                 if span["start_line"] <= line <= span["end_line"]]
        return paths if all(paths) else ()

    def restriction(self, instruction, path, observed=()):
        """Protect a declared presence or an open obligation, never assume a value is used."""
        span = instruction.get("metadata", {}).get("source_span")
        if not span:
            return
        if instruction["opcode"] == "return":
            owners = [f for f in self.functions if f["source"]["file"] == span["file"]
                      and f["source"]["start_line"] <= span["start_line"] <= f["body_end"]]
            if owners:
                owner = min(owners, key=lambda f: f["end"] - f["start"])
                for row in owner.get("return_requirements", ()):
                    if len(row["path"]) == len(path) and overlaps(row["path"], path):
                        source = row["source"]
                        conditional = row.get("when") or row.get("uncertain")
                        return ("unresolved" if conditional else "required", "presence",
                                f"The declared return type {'conditionally ' if conditional else ''}requires "
                                f"this member at {source['file']}:{source['start_line']}.")
        return self._gap(span, path, observed)

    def _gap(self, span, path, observed=()):
        for evidence, names, requirement in self.gaps.get(span["file"], ()):
            if evidence["start_line"] <= span["end_line"] and span["start_line"] <= evidence["end_line"]:
                # A parent omission would also omit a named child. Conversely
                # a gap on that child gives no evidence against its siblings.
                for member, _ in observed or [(path, None)]:
                    if member[-1] in names and overlaps(member, path):
                        return ("unresolved", "value",
                                f"Task {requirement} cites this source and names {member[-1]} in an unresolved gap.")

    def reconcile_copies(self, assessments, instructions, semantics):
        """A field gap at an actual use also limits edits before an unchanged handoff."""
        if not self.gaps:
            return
        candidates = defaultdict(list)
        for item in assessments:
            if item["node_kind"] != "ir_input":
                continue
            ir, slot = item["instruction_id"], item["input_index"]
            for row in item["ranges"]:
                if row["status"] != "deletable" or not row["path"] or row["excluded_paths"]:
                    continue
                for binding in semantics.get(ir, {}).get("output_bindings", ()):
                    ref = binding["value"]
                    if ref["kind"] == "input" and ref["index"] == slot:
                        port = instructions[ir]["outputs"][binding["output_index"]]
                        if port["type"] == "result":
                            candidates[port["identifier"]].append((item, row))
        if not candidates:
            return
        for use in assessments:
            if use["node_kind"] != "ir_input" or not use["data_ids"]:
                continue
            ir = instructions[use["instruction_id"]]
            operand = ir["inputs"][use["input_index"]]
            span = ir.get("metadata", {}).get("source_span")
            if not span or operand["type"] != "result":
                continue
            for item, row in candidates.get(operand["identifier"], ()):
                if set(row.get("present_data_ids", item["data_ids"])).isdisjoint(use["data_ids"]):
                    continue
                gap = self._gap(span, row["path"])
                if gap:
                    row.update(status="unresolved", reason=gap[2])


def local_return_uses(engine, inputs):
    """Match a public return to inlined returns of the same source result port."""
    origins, inlined, uses = {}, defaultdict(list), defaultdict(list)
    for item in inputs:
        ir, slot = item["instruction_id"], item["input_index"]
        instruction = engine.index.instructions[ir]
        operand = instruction["inputs"][slot]
        if operand["type"] != "result" or operand["identifier"] not in engine.definitions:
            continue
        producer, output = engine.definitions[operand["identifier"]]
        declaration = engine.index.instructions[producer]
        meta = declaration.get("metadata", {})
        source = meta.get("source_instruction")
        if declaration["opcode"] == "local_return":
            uses[producer].append(item)
            if meta.get("call_path"):
                source = meta["call_path"][-1]  # return nested()
        elif declaration["opcode"] in {"receive", "local_arguments"}:
            # Inlined parameter values originate at the caller, but represent
            # the same formal output port as the public parameter binding.
            span = (meta.get("source_span") if declaration["opcode"] == "receive"
                    else meta.get("local_call", {}).get("source"))
            if span:
                source = (span["file"], span["start_line"])
        if source and instruction["opcode"] == "return":
            origins[ir, slot] = (source, output)
        if source and instruction["opcode"] == "local_return":
            inlined[source, output].append(item)
    return {site: [(ret, uses[ret["instruction_id"]]) for ret in inlined[origin]]
            for site, origin in origins.items() if origin in inlined}


def projected_away(item, path):
    scope = item["location"]["scope"]
    reads = scope.get("projected_reads") or ([scope["member_read"]] if scope.get("member_read") else [])
    return bool(reads) and not any(overlaps(read, path) for read in reads)

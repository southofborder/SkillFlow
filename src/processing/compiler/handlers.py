"""Compile exception-handler transfers and the selected caught value."""
from collections import defaultdict

from skillflow.cfg.construction.python_handlers import BYPASS, MATCH, _handler
from skillflow.common.source.python_exceptions import throwing_producer


def handler_transfers(cfg, files):
    """Derive authoritative wire records from typed incoming edges and the actual except clause."""
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for edge in cfg["edges"]:
        incoming[edge["target_block_id"]].append(edge["source_block_id"])
        outgoing[edge["source_block_id"]].append(edge)
    blocks = cfg["blocks"]
    transfers = {}

    def recv(ir, pred, port):
        indexes = [i for i, value in enumerate(ir["inputs"]) if value.get("identifier") == port and value["type"] == "result"]
        if len(indexes) != 1:
            raise ValueError("A handler predecessor must supply one actual exception input")
        return {"predecessor": pred, "value": {"kind": "input", "index": indexes[0]}}

    def merged(block, extra=None):
        op = block["instructions"][0]
        rows = []
        for pred in incoming[block["block_id"]]:
            if extra and pred == extra[0]:
                rows.append(recv(op, pred, extra[1]))
                continue
            producer = throwing_producer(blocks[pred], block["block_id"])
            if not producer:
                raise ValueError("Exceptional entry requires its protected producer's throw edge")
            outputs = {v["identifier"] for v in producer["outputs"]}
            matched = [v["identifier"] for v in op["inputs"] if v.get("identifier") in outputs]
            if len(matched) != 1:
                raise ValueError("Exceptional entry requires an unambiguous producer result")
            rows.append(recv(op, pred, matched[0]))
        return {"op": "merge", "incoming": rows, "output": "exception"}

    def record(ir, op=None, value=None):
        evidence = [{**ir["metadata"]["source_span"], "reason": "The source clause and incoming control edge select this exception."}]
        result = {"evidences": evidence}
        if op:
            result["segments"] = [{"mode": "local", "ops": [{**op, "evidences": evidence}], "returns": []}]
        if value:
            result["output_bindings"] = [{"output_index": 0, "value": value}]
        transfers[ir["id"]] = result

    for key, block in blocks.items():
        ins = block["instructions"]
        if len(ins) != 2 or ins[0]["opcode"] != "python_handler_merge":
            continue
        merge, end = ins
        found = _handler(end.get("metadata", {}).get("source_span"), files)
        if not found or not found[0]:
            raise ValueError("Python exception admission requires a supported physical except clause")
        targets = {edge["condition_text"]: edge["target_block_id"] for edge in outgoing[key]}
        if (set(targets) != {MATCH, BYPASS} or len(end["inputs"]) != 1 or len(merge["outputs"]) != 1
                or end["inputs"][0] != merge["outputs"][0]):
            raise ValueError("Python handler must dispatch the merged thrown value to matching and bypass successors")
        typed = {"path": [], "tests": [{"kind": "python_exception", "classes": found[0]}], "outcome": 0}
        record(merge, merged(block), {"kind": "local", "name": "exception"})
        record(end, {"op": "branch", "input": {"kind": "input", "index": 0}, "predicate": "selector",
                     "selector": typed, "true_target": targets[MATCH], "false_target": targets[BYPASS]})
        outer = blocks[targets[BYPASS]]
        first = outer["instructions"][0]
        path = end["metadata"].get("call_path", [])
        if first["metadata"].get("call_path", [])[:len(path)] != path:
            # The caller handles failure by control alone. Its continuation
            # belongs to the caller and need not read the thrown value.
            continue
        if (first["opcode"] == "local_return" and first["metadata"].get("completion") == "throw"
                and merge["outputs"][0] in first["inputs"]):
            continue  # The inlined return already selects the exception on this edge.
        if len(outer["instructions"]) == 1:
            escape = outer["instructions"][0]
            if (escape["opcode"] != "return" or escape["inputs"] != merge["outputs"]
                    or escape["metadata"].get("disposition") not in {"raise", "throw", "propagate"}):
                raise ValueError("A direct nonmatching exit must propagate the same exception")
            record(escape)
            # A real handler body can perform arbitrary source effects, including a
            # combined caught binding and output. Its processing remains source-owned.
            continue
        bind = blocks[targets[MATCH]]["instructions"][0]
        if bind["inputs"] != merge["outputs"] or len(bind["outputs"]) != 1:
            raise ValueError("Python handler binding must forward the selected exception")
        record(bind, value={"kind": "input", "index": 0})
        record(outer["instructions"][0], merged(outer, (key, merge["outputs"][0]["identifier"])),
               {"kind": "local", "name": "exception"})
    return transfers


def assemble_handler_transfers(value, material, *, fixed=(), check_existing=True):
    from skillflow.processing.compiler.arguments import argument_transfers
    planned = argument_transfers(material["cfg"])
    argument_ids = set(planned)
    handlers = any(b["instructions"] and b["instructions"][0]["opcode"] == "python_handler_merge"
                   for b in material["cfg"]["blocks"].values())
    if not planned and not handlers:
        return
    from skillflow.common.source.files import task_source_files
    from skillflow.common.validation import structural_error
    files = task_source_files(material["source"])
    try:
        if handlers:
            planned.update(handler_transfers(material["cfg"], files))
    except (KeyError, ValueError, IndexError) as error:
        raise structural_error("python_handler_admission", "/ir_semantics", str(error)) from error
    records = value["ir_semantics"]
    resolved = set()
    for owner, record in planned.items():
        if owner in fixed:
            continue
        if owner in records:
            if not check_existing:
                continue
            # Compare executable relations, preserving authored evidence and sensitivity.
            def executable(spec):
                sections = []
                for segment in spec.get("segments", []):
                    ops = [{k: v for k, v in op.items() if k != "evidences"} for op in segment.get("ops", [])]
                    sections.append((segment.get("kind", "processing"), segment.get("mode"), ops, segment.get("returns", [])))
                return spec.get("output_bindings", []), spec.get("order", "fixed"), sections
            if executable(records[owner]) != executable(record):
                if owner in argument_ids:
                    raise structural_error("python_argument_presence", "/ir_semantics/" + owner,
                                           "Use the actual snapshot's omission test and the supplied/default arm bindings.")
                raise structural_error("python_handler_admission", "/ir_semantics/" + owner,
                                       "Handler transfers must use the actual predecessor, exception class and matched/escape routes.")
            continue
        gaps = [g for g in value.get("processing_gaps", []) if g["instruction_id"] == owner]
        if any(g.get("locations") or g.get("origin") == "validation" for g in gaps):
            continue
        records[owner] = record
        resolved.add(owner)
    if resolved:
        value["processing_gaps"] = [g for g in value.get("processing_gaps", []) if g["instruction_id"] not in resolved]

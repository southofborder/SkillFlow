"""A boundary is judged before chains are assembled. Only proven copies join findings."""
from collections import Counter, defaultdict
from html import escape
import json

from skillflow.doe.boundaries.sensitivity import sensitivity_status
from skillflow.cfg.ir.entries import entry_roots
from skillflow.cfg.ir.references import target_key
from skillflow.doe.necessity.compare import _at_version
from skillflow.processing.contracts.ranges import overlaps
from skillflow.propagation.backward.overlap import demand_overlap


def _must_pass_write(index, writer, reader):
    """A single reaching writer may still be bypassed by an entry carrying old state."""
    a, b = (index.operations[k]["position"]["instruction_id"] for k in (writer, reader))
    if a == b:
        return not index.may_before(reader, writer)
    start, end = index.ir_block[a], index.ir_block[b]
    if start == end:
        return index.ir_offset[a] < index.ir_offset[b]
    roots, visited, pending = entry_roots(index.cfg), {start}, [end]
    while pending:
        block = pending.pop()
        if block in roots:
            return False
        if block not in visited:
            visited.add(block)
            pending.extend(index.predecessors.get(block, ()))
    return True


def _previous(engine, row, ports):
    """Start at the used operand. A shared source or a matching ID alone cannot link two uses."""
    key, slot = row["operation_id"], row["input_index"]
    path = row["path"]
    if row["property"] != "value" or row["excluded_paths"] or any(isinstance(p, dict) for p in path):
        return None
    if row["view"] != "payload":
        key = row.get("source_operation")
        if key not in engine.ops:
            return None
        slots = [i for i, ids in enumerate(engine.ops[key]["record"]["inputs"]) if row["source_data_id"] in ids]
        if len(slots) != 1:
            return None
        slot = slots[0]
    ir = engine.ops[key]["position"]["instruction_id"]
    sources = engine.value_origins(engine.node_at("op_input", ir, key, slot), path)
    if len(sources) != 1:
        return None
    origin, selector = next(iter(sources))
    node = engine.nodes.get(origin)
    if not node or node["kind"] != "op_output" or len(node["data_ids"]) != 1:
        return None
    key = node["operation_id"]
    op = engine.ops[key]
    relation = {"receive": "request_response", "read": "saved_read"}.get(op["spec"]["op"])
    if not relation:
        return None
    links = [engine.index.links[i] for i in engine.index.incoming.get(key, ())
             if engine.index.links[i]["kind"] == relation]
    if len(links) != 1:
        return None
    link = links[0]
    sender = link["source"]
    previous = engine.ops[sender]
    path = json.loads(selector)
    if relation == "saved_read":
        version = node["data_ids"][0]
        if (previous["spec"].get("mode") != "replace" or version not in link["data_ids"]
                or previous.get("case") or previous["record"].get("may_state")
                or [c["update"] for c in previous["record"]["changes"]] != ["strong"]
                or not _must_pass_write(engine.index, sender, key)):
            return None
        slot = 0
    else:
        copy = engine.contracts.original_value(key, path)
        if not copy:
            return None
        slot, path = copy
        values = op["record"]["inputs"][slot]
        if len(values) != 1 or values[0] not in link["data_ids"]:
            return None
        version = values[0]
    candidates = ports.get((sender, slot, version, target_key(path)), ())
    if len(candidates) == 1:
        return next(iter(candidates)), relation, key


def _chains(groups, parents):
    # A summary cannot claim an order around a cycle, or across alternatives.
    parent = {item: next(iter(p)) for item, p in parents.items() if len(p) == 1 and None not in p}
    chains = defaultdict(list)
    for item in groups:
        path = []
        current = item["id"]
        while current in parent and current not in path:
            path.append(current)
            current = parent[current][0]
        if current in path:
            current = item["id"]
        elif path:
            before, relation, via = parent[item["id"]]
            item["continued_from"] = dict(item=before, relation=relation, through=via)
        chains[current].append((len(path), item["id"]))
    return [dict(first=first, items=[i for _, i in sorted(ids)]) for first, ids in chains.items()]


def _carries_input(engine, ir, row):
    """Sibling use alone says nothing about fixed values introduced by the operation."""
    if sensitivity_status(row) == "confirmed":
        return True
    port = engine.node_at("op_input", ir, row["operation_id"], row["input_index"])
    for origin, _ in engine.value_origins(port, row["path"]):
        if origin == "literal":
            continue
        node = engine.nodes[origin]
        if node["kind"] == "op_output":
            op = engine.ops[node["operation_id"]]["spec"]
            if op["op"] == "compute" and not op["inputs"]:
                continue
        return True
    return False


def _narrower_use(row, assessment, derivations, purposes):
    """A named field delivered alongside a narrower use can merit audit
    even when an opaque consumer prevents proving a safe source edit.
    A silent port or a whole-object upper bound alone supplies no such use.
    """
    if (row["view"] != "payload" or row["presence"] != "present" or not assessment
            or row["basis"] not in {"retention_bound", "missing_evidence"}):
        return []
    # A missing information binding in this recipient's own scope can
    # explain the apparent difference between two siblings.
    if any(p["remainder"] == "unresolved" and overlaps(p["path"], row["path"])
           for p in purposes.get((row["operation_id"], row["input_index"]), ())):
        return []
    refs = set()
    version = row["data_id"]
    for _, use in _at_version(assessment, version, derivations):
        for ref in use["demand_refs"]:
            goal = derivations[ref]
            if version not in goal.get("outcome_data_ids", goal["node"]["data_ids"]):
                continue
            if demand_overlap(row, goal) != "none":
                if not goal["conservative"] or goal["path"]:
                    return []
            elif (not goal["conservative"] and goal["property"] == "value" and not goal["each"]
                  and goal["path"] and isinstance(goal["path"][-1], str) and goal["path"][:-1] == row["path"][:-1]
                  and {"task_value", "processing_boundary"}.intersection(goal["rules"])):
                refs.add(ref)
    return sorted(refs)


def exposure_summary(result, engine, demand=None):
    """Report at delivery ports. Keep the raw indices for verification, not a second proof graph."""
    groups, ports, occurrences = {}, defaultdict(set), []
    assessments = {a["id"]: a for a in (demand or {}).get("input_assessments", ()) if a["node_kind"] == "op_input"}
    by_view = Counter()
    proofs = 0
    for sink in result["sinks"]:
        b = sink["boundary"]
        ir = b["instruction_id"]
        meta = engine.index.instructions[ir].get("metadata", {})
        for offset, r in enumerate(sink["necessity"]):
            refs = []
            if r["status"] == "Excess":
                basis = r["basis"]
                proofs += 1
            elif (r["status"] == "Unresolved" and r["property"] == "value" and r["path"]
                  and isinstance(r["path"][-1], str) and not r["excluded_paths"]
                  and r["basis"] in {"retention_bound", "missing_evidence", "conditional_presence"}
                  and r.get("member_contract") != "required" and not r.get("purposes")):
                if r.get("independent_refs") and (r["presence"] == "present" or
                        r["presence"] == "conditional" and r.get("member_evidence", {}).get("present")):
                    basis = "independent_content"
                else:
                    refs = _narrower_use(r, assessments.get(r.get("assessment_id")),
                                         (demand or {}).get("derivations", {}), engine.purpose_ranges)
                    if not refs or not _carries_input(engine, ir, r):
                        continue
                    basis = "narrower_use"
            else:
                continue
            by_view[r["view"]] += 1
            fields = {k: r[k] for k in ("input_index", "view", "carrier_path", "part_index",
                                        "source_input_index", "property", "path", "excluded_paths") if k in r}
            at = (sink["id"], target_key(fields))
            if at not in groups:
                groups[at] = dict(id=f"D{len(groups)+1}", target=b["target"], instruction_id=ir,
                    source=meta.get("source_span"), call_path=meta.get("call_path", []), **fields,
                    presence=r["presence"], bases=[], requirements=[], sensitivity={},
                    evidence={"sink": sink["id"], "ranges": []})
            item = groups[at]
            if r["presence"] == "conditional":
                item["presence"] = "conditional"
            purposes = {p["requirement_id"] for p in r.get("purposes", ())}
            purposes.update(x.split("/")[0] for x in r.get("independent_refs", ()))
            if refs:
                purposes.update(demand["derivations"][ref]["requirement_id"] for ref in refs)
                evidence = item["evidence"]
                evidence["demand_refs"] = sorted(set(evidence.get("demand_refs", ())).union(refs))
            item["requirements"] = sorted(purposes.union(item["requirements"]))
            item["bases"] = sorted({basis, *item["bases"]})
            item["evidence"]["ranges"].append(offset)
            labels = item["sensitivity"]
            grade = sensitivity_status(r)
            labels[grade] = labels.get(grade, 0) + 1
            if (r["property"] == "value" and r["view"] == "payload" and not r["excluded_paths"]
                    and not any(isinstance(p, dict) for p in r["path"])):
                ports[r["operation_id"], r["input_index"], r["data_id"], target_key(r["path"])].add(item["id"])
            occurrences.append((item["id"], r))
    items = list(groups.values())
    parents = defaultdict(set)
    if len(items) > 1 and ports:
        for identity, r in occurrences:
            parents[identity].add(_previous(engine, r, ports))
    chains = _chains(items, parents)
    return dict(status="complete", detected=bool(items), counts=dict(boundary_items=len(items), chains=len(chains),
        continuations=len(items)-len(chains), source_patterns=len({_pattern(i) for i in items}),
        excess_ranges=proofs, risk_ranges=sum(by_view.values())),
        by_view=dict(by_view), items=items, chains=chains)


def _pattern(item):
    # For presentation only. A common source statement does not prove a continuation.
    return target_key([item["source"] or item["instruction_id"], item["target"], item["input_index"],
                       item["view"], item.get("carrier_path"), item.get("part_index"), item["property"],
                       item["path"], item["excluded_paths"]])


def _display_path(item):
    path = ".".join(str(x) if isinstance(x,str) else "[*]" if isinstance(x,dict) else f"[{x}]"
                    for x in item["path"]).replace(".[", "[")
    if item["excluded_paths"]:
        path += " except " + json.dumps(item["excluded_paths"], ensure_ascii=False)
    return f'{item["view"]} {path or "整体"} ({item["property"]})'


def _place(item):
    span = item["source"]
    if not span:
        return item["instruction_id"]
    first, last = span["start_line"], span["end_line"]
    return f'{span["file"]} L{first}' + (f"–{last}" if first != last else "")


def report_chunks(summary, *, markdown=False):
    """Render verified groups. Source-level folding never changes either count."""
    c = summary["counts"]
    title = "数据过度暴露（DOE）"
    if markdown:
        yield f"# {title}\n\n"
    else:
        yield ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
               '<meta name="viewport" content="width=device-width,initial-scale=1">'
               f'<title>SkillFlow · {title}</title><style>'
               'body{font:16px/1.75 system-ui;margin:auto;max-width:58rem;padding:2rem;color:#17324a;'
               'overflow-wrap:anywhere}h1,h2{line-height:1.4}h2{font-size:1.1rem;margin-top:2em;'
               'border-top:1px solid #c8d3dd;padding-top:1.2em}details{margin:1rem 0}'
               'summary,a{color:#075973}summary{cursor:pointer}li{margin:.7em 0}ul{padding-left:1.3rem}'
               f'</style></head><body><h1>{title}</h1>')

    def text(value):
        value = escape(value.replace("\n", " ").replace("\r", " "), quote=False)
        if markdown:
            value = "".join(("\\" if ch in "\\[*_]!#~" or ord(ch)==96 else "") + ch for ch in value)
        return value

    def paragraph(value):
        return text(value) + "\n\n" if markdown else "<p>" + text(value) + "</p>"

    if not c["boundary_items"]:
        yield paragraph("未检出 DOE 风险。")
    else:
        yield paragraph(f'检出 {c["boundary_items"]} 项 DOE 风险，涉及 {c["source_patterns"]} 种源码位置与字段组合，'
                         f'共 {c["risk_ranges"]} 条范围证据。静态调用上下文的数量不代表运行次数。')
    yield paragraph(f'有证据的连续转交 {c["continuations"]} 处。归并后展示 {c["chains"]} 组，'
                    '没有可证明传递关系的事项分别显示。')
    grades = dict(confirmed="敏感原值", possible="关联敏感来源", influence="仅有派生影响",
                  unlabelled="无敏感标注", unreviewed="未标注")
    items = {a["id"]: a for a in summary["items"]}
    batches = defaultdict(list)
    for chain in summary["chains"]:
        batches[_pattern(items[chain["first"]])].append(chain)
    for batch in batches.values():
        root = items[batch[0]["first"]]
        heading = text(f'{_place(root)} · {root["target"]} · {_display_path(root)}')
        yield f"## {heading}\n\n" if markdown else f"<h2>{heading}</h2>"
        if len(batch) > 1:
            label = f'同一源码位置的 {len(batch)} 组记录，分别保留调用上下文'
            yield paragraph(label) if markdown else f"<details><summary>{text(label)}</summary>"
        for chain in batch:
            if not markdown:
                yield "<ul>"
            for i in chain["items"]:
                x = items[i]
                previous = x.get("continued_from")
                origin = "本组首次检出" if not previous else "延续自 " + previous["item"]
                when = "仅在成员存在时" if x["presence"] == "conditional" else "在对应交付发生时"
                if "joint_omission" in x["bases"]:
                    basis = "保持必要行为无需该信息"
                elif "narrower_use" in x["bases"]:
                    basis = "交付包含同一输入所需字段之外的信息，列入人工审计"
                else:
                    basis = "超出已核定用途"
                labels = "、".join(f"{grades[k]} {n}" for k, n in sorted(x["sensitivity"].items()))
                uses = "涉及 " + "、".join(x["requirements"]) + "。" if x["requirements"] else ""
                body = (f'{i} · {origin} · {_place(x)} · {x["instruction_id"]} · 输入 {x["input_index"]} → '
                        f'{x["target"]} · {_display_path(x)}。{when}，{basis}。{uses}证据中{labels}。')
                yield "- " + text(body) + "\n" if markdown else "<li>" + text(body) + "</li>"
            if not markdown:
                yield "</ul>"
        if not markdown and len(batch) > 1:
            yield "</details>"
        yield "\n"
    yield paragraph("逐项证据可由 evidence 定位到审计记录。ranges 是对应边界的 necessity 下标。")
    if markdown:
        yield "[查看结构化结论](doe-result.json)\n"
    else:
        yield '<p><a href="doe-result.json">查看结构化结论</a></p></body></html>'

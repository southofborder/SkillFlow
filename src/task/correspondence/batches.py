"""Split only an oversized mapping request. One Task, one validation and correction budget."""
from skillflow.common.llm.prompt_format import compact_json
from skillflow.common.llm.request_errors import ModelRequestFailure
from skillflow.common.llm.sections import INPUT_MARKER, pack_fragment_material
from skillflow.common.source.evidence import _json_object
from skillflow.processing.assembly.material import fragment_prompt_parts


def _components(task):
    """Never split one promise, its associations or the parties to a common issue."""
    groups = [{r["id"]} for r in task["requirements"]]
    for issue in task["issues"]:
        linked = set(issue["requirement_ids"])
        indices = [i for i, group in enumerate(groups) if group & linked]
        for i in reversed(indices[1:]):
            groups[indices[0]].update(groups.pop(i))
    return groups


def batches(prompt, limit):
    """Plan all deliveries before sending any. Never truncate an indivisible input."""
    parts = fragment_prompt_parts(prompt)
    if not parts:
        return []
    prefix, payload, suffix = parts
    task = payload.get("task", {})
    if (payload["owner"] != "task-correspondence" or not task.get("requirements")
            or "repair_context" in payload):
        return []
    correction = payload.get("correction", {})
    slots = correction.get("records")
    if slots:
        # A replacement can change requirement_id. Keep the complete Task and slot
        # coordinates, cutting only between independent records.
        groups = [{key} for key in slots]
    else:
        groups = _components(task)
    notice = ("\nMap exactly the requirements shown in this slice of the same sealed Task. "
              "Its original IDs and digest are unchanged. Other slices are assembled by the program. "
              "Use the complete source, graph and operation coordinates below.\n")

    def plan(groups):
        if len(groups) < 2:
            return []
        prompts = []
        for chunk in (groups[:len(groups) // 2], groups[len(groups) // 2:]):
            ids = set.union(*chunk)
            if slots:
                selected = {k: v for k, v in slots.items() if k in ids}
                view = dict(payload, correction=dict(correction, records=selected))
            else:
                view = dict(payload, task=dict(task,
                    requirements=[r for r in task["requirements"] if r["id"] in ids],
                    issues=[x for x in task["issues"] if not x["requirement_ids"]
                            or set(x["requirement_ids"]) <= ids]))
            text = prefix + ("" if slots else notice) + INPUT_MARKER
            text += compact_json(pack_fragment_material(view)) + suffix
            if len(text) <= limit:
                prompts.append(text)
            elif smaller := plan(chunk):
                prompts.extend(smaller)
            else:
                return []
        return prompts

    return plan(groups)


def combine(answers):
    """Restore one fragment in original coordinates before ordinary structural checks."""
    merged, operations = {}, {}
    for answer in answers:
        row = _json_object(answer)
        for name, records in row.items():
            if not isinstance(records, list):
                raise ModelRequestFailure(f"Expected a record list for {name} in correspondence batch")
            target = merged.setdefault(name, [])
            if name != "operation_demands":
                target.extend(records)
                continue
            seen = set()
            for record in records:
                # Share an operation across batches only. Invalid rows and duplicate
                # records within one reply still go to the ordinary validator.
                match record:
                    case {"instruction_id": str(ir), "operation_path": list(path),
                          "demands": list(goals)} if len(record) == 3 and goals:
                        key = ir, compact_json(path)
                        if key in operations and key not in seen:
                            operations[key].extend(goals)
                        else:
                            operations.setdefault(key, goals)
                            target.append(record)
                        seen.add(key)
                    case _:
                        target.append(record)
    return compact_json(merged)

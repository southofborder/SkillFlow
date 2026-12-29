"""Resolve paths against existing forward versions and alternatives."""
from __future__ import annotations

from skillflow.propagation.backward.overlap import unstable_collection_offsets
from skillflow.propagation.data import is_definitely_empty_collection
from skillflow.propagation.facts.members import member_versions
from skillflow.propagation.facts.ranges import covers, prefix


def range_presence(data, data_id, path, seen=None):
    """Known absence is not an opaque remainder. Never allocate a missing part."""
    if not path:
        return "present"
    seen = set() if seen is None else seen
    if data_id in seen:
        return "unknown"
    content = data[data_id]["content"]
    if type(path[0]) is int and content["form"] in {"accumulated_collection", "loop_summary"}:
        positions = member_versions(data, data_id, path[0])
        if positions is not None:
            members, missing = positions
            statuses = {range_presence(data, member, path[1:], seen | {data_id}) for member in members}
            if missing:
                statuses.add("absent")
            return _alternative_presence(statuses)
    return _content_presence(data, data_id, path, content, seen | {data_id})


def _alternative_presence(statuses):
    if "present" in statuses:
        return "present"
    if not statuses or "unknown" in statuses:
        return "unknown"
    if all(status == "empty" for status in statuses):
        return "empty"
    if all(status in {"absent", "empty"} for status in statuses):
        return "absent"
    return "invalid"


def _content_presence(data, data_id, path, content, seen):
    form = content["form"]
    if form == "loop_summary":
        statuses = set()
        for variant in content["variants"]:
            status = _content_presence(data, data_id, path, variant["content"], seen)
            if status == "present":
                return status
            statuses.add(status)
        return _alternative_presence(statuses)
    if form == "selection":
        return range_presence(data, content["base"], content["path"] + path, seen)
    if form == "accumulated_collection":
        if type(path[0]) is str:
            return "invalid"
        from skillflow.propagation.backward.constraints.control import collection_size
        selected, suffix = path[0], path[1:]
        size = collection_size(data, content["base"]) if type(selected) is int else None
        statuses = []
        if type(selected) is not int or size is None or selected < size:
            status = range_presence(data, content["base"], path, seen)
            if status == "present":
                return status
            statuses.append(status)
        if type(selected) is not int or size is None or selected >= size:
            if content["mode"] == "item":
                if type(selected) is not int or size is None or selected == size:
                    statuses.append(range_presence(data, content["added"], suffix, seen))
            else:
                shifted = selected - size if type(selected) is int and size is not None else {"kind": "each"}
                statuses.append(range_presence(data, content["added"], [shifted, *suffix], seen))
        return _alternative_presence(statuses) if statuses else "absent"
    if isinstance(path[0], dict) and path[0].get("kind") == "each" and is_definitely_empty_collection(data, data_id):
        return "empty"
    if form == "literal":
        def literal(value, steps):
            if not steps:
                return "present"
            step, remaining = steps[0], steps[1:]
            if isinstance(step, dict):
                if type(value) is not list:
                    return "invalid"
                statuses = [literal(child, remaining) for child in value]
                if not statuses or all(status == "empty" for status in statuses):
                    return "empty"
                return "present" if "present" in statuses else "absent"
            if type(step) is str and type(value) is dict:
                return literal(value[step], remaining) if step in value else "absent"
            if type(step) is int and type(value) is list:
                return literal(value[step], remaining) if step < len(value) else "absent"
            return "invalid"
        return literal(content["value"], path)
    if form == "mapped_collection":
        if type(path[0]) is str:
            return "invalid"
        statuses = [range_presence(data, value, path[1:], set(seen))
                    for member in content["members"]
                    if unstable_collection_offsets(data, content["base"])
                    or isinstance(path[0], dict) or member["selector"] == path[0]
                    or isinstance(member["selector"], dict) for value in member["values"]]
        if "present" in statuses:
            return "present"
        if "unknown" in statuses:
            return "unknown"
        return "absent" if statuses else ("empty" if is_definitely_empty_collection(data, data_id) else "unknown")
    if form == "whole_except":
        if any(covers(excluded, path) for excluded in content["excluded_parts"]):
            return "absent"
        return range_presence(data, content["base"], path, seen)
    if form == "field_updates":
        for update in content["updates"]:
            if covers(update["path"], path):
                return range_presence(data, update["data"], path[len(update["path"]):], seen)
        if any(covers(path, update["path"]) for update in content["updates"]):
            return "present"
        return range_presence(data, content["base"], path, seen)
    if form == "subset_view":
        # Selection can be empty. Presence in a source is at most possible in
        # the subset, while a field impossible in every source cannot appear.
        source = range_presence(data, content["base"], path, seen)
        return source if source in {"absent", "invalid", "empty"} else "unknown"
    if form == "known_parts":
        statuses = []
        for part in content["parts"]:
            if prefix(part["path"], path):
                statuses.append(range_presence(data, part["data"], path[len(part["path"]):], seen))
            elif prefix(path, part["path"]):
                statuses.append("present")
        if "present" in statuses:
            return "present"
        if "unknown" in statuses:
            return "unknown"
        if "invalid" in statuses:
            return "invalid"
        if statuses and all(status == "empty" for status in statuses):
            return "empty"
        if statuses or content["parts_complete"]:
            return "absent"
    return "unknown"

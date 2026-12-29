"""Compare demands and available information at one actual use."""
from __future__ import annotations

from skillflow.propagation.facts.ranges import covers, prefix


def _demand_range(demand):
    start = [{"kind": "each"}] if demand["each"] else []
    return [*start, *demand["path"]], [[*start, *p] for p in demand["excluded_paths"]]


def comparison_limitations(signal, demands, limitations, diagnostics, problem_refs):
    """Keep local contract gaps only on overlapping actual demand ancestry.

    The boundary retains its complete limitation inventory. Generic material
    limitations remain applicable; this narrows only already scoped contracts.
    """
    applicable = set()
    for identity, demand in demands:
        if demand_overlap(signal, demand) != "none":
            applicable.update(problem_refs.get(identity, ()))
    return sorted(identity for identity in limitations
                  if not diagnostics[identity]["code"].startswith("input_contract_") or identity in applicable)


def unstable_collection_offsets(data, identity, seen=None):
    seen = set() if seen is None else seen
    if identity in seen:
        return True
    seen = {*seen, identity}
    content = data[identity]["content"]
    if content["form"] == "loop_summary":
        return True  # Static contribution families are not runtime offsets.
    if content["form"] == "selection":
        return unstable_collection_offsets(data, content["base"], seen)
    if content["form"] == "subset_view":
        return True
    if content["form"] == "whole_except" and any(len(path) == 1 for path in content["excluded_parts"]):
        return True
    return (content["form"] in {"whole_except", "field_updates", "mapped_collection", "accumulated_collection"}
            and unstable_collection_offsets(data, content["base"], seen))


def mapped_selector(data, content, member):
    """A filtered source retains occurrence identity without output offsets."""
    return ({"kind": "each"} if unstable_collection_offsets(data, content["base"])
            else member["selector"])


def demand_overlap(signal, demand):
    """Return preservation of this property, a structural restriction, or none.

    Conservative dependencies retain the affected range regardless of a narrow
    property spelling. A scalar truth requirement is not a license to invent a
    new classifier. Structure/presence do not automatically demand field values.
    """
    path, exclusions = _demand_range(demand)
    sensitive = signal["path"]
    if any(covers(p, sensitive) for p in exclusions):
        return "none"
    if any(covers(p, path) for p in signal["excluded_paths"]):
        return "none"
    if demand.get("selector_ref"):
        from skillflow.propagation.backward.selectors import shifts_tested_index
        if shifts_tested_index(sensitive, path):
            return "structure"
    if not (prefix(path, sensitive) or prefix(sensitive, path)):
        return "none"
    if (demand.get("selector_ref") and demand["property"] != "cardinality"
            and prefix(path, sensitive) and len(sensitive) > len(path)):
        # A member deletion can change a count, but not its parent's literal type or presence.
        return "none"
    if demand["conservative"] and not demand.get("information_bound", False):
        return "retain"
    prop, wanted = signal["property"], demand["property"]
    if wanted == "value":
        return "retain"
    if wanted == "action":
        return "none"
    if wanted == "presence" and prefix(path, sensitive) and len(sensitive) > len(path):
        # Removing a descendant field leaves the containing value present.
        # This also applies to uncertain necessity when review certifies this
        # exact information bound; generic conservative dependencies stay broad.
        return "none"
    if wanted in {"shape", "cardinality"} and prefix(path, sensitive) and len(sensitive) > len(path) + 1:
        # A nested field leaves the outer container's direct keys and count intact.
        return "none"
    if wanted == prop:
        return "retain"
    if wanted == "truth":
        return "retain"  # Existing computation still consumes its operand.
    if prop in {"presence", "cardinality", "shape"}:
        # Do not invent an independence rule between structural observations.
        return "retain"
    return "structure"

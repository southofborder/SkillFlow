"""Resolve sensitivity on the information ranges already selected for a recipient."""
from skillflow.propagation.backward.observations import origins
from skillflow.propagation.facts.ranges import covers


def _declarations(signals, refs, data):
    pending, seen, result, dependencies = list(refs), set(), {}, []
    while pending:
        ref = pending.pop()
        if ref in seen:
            continue
        seen.add(ref)
        node = signals[ref]
        if "explicit_declaration" in node.get("rules", ()) and node["property"] == "value":
            result.setdefault(node["data_id"], []).append((ref, node["path"]))
        elif node.get("rules") == ["possible"] and data[node["data_id"]]["origin"].get("acquired_from"):
            # A request can affect an acquired reply. Without a copy relation
            # this edge cannot witness the original argument in the reply.
            dependencies.append(ref)
        else:
            pending.extend(node.get("parents", ()))
    return result, dependencies


def match(row, review, signal, signals, data, hits):
    """Match one actual review to one field. The outer encoded string can be opaque."""
    path = row["path"]
    raw = row["view"] == "payload"
    refs = [] if raw else [p for p in signal["parents"] if
        signals[p]["data_id"] == row["source_data_id"] and hits(signals[p], path, row["excluded_paths"])]
    if not raw and not refs:
        return
    candidates = [signal] if raw else [signals[p] for p in refs]
    proof = dict(review_ref=review, relation="possible")
    if all(p.get("relation") == "derived" for p in candidates):
        return dict(proof, relation="derived")
    exact = any(p.get("relation") == "direct" and p["property"] == row["property"]
                and len(p["path"]) == len(path) and covers(p["path"], path)
                and not row["excluded_paths"] and not p["excluded_paths"] for p in candidates)
    if raw:
        if exact and row["presence"] == "present":
            proof["relation"] = "direct"
        return proof
    # Use the same actual item versions as the encoder. Absent slots supply
    # no content. A fallback *inside* an emitted member is still an alternative.
    items, suffix = [row["source_data_id"]], path
    if row.get("member_evidence"):
        items = row["member_evidence"].get("present", ())
        if not items:
            return proof
        suffix = path[next(i for i, key in enumerate(path) if type(key) is int) + 1:]
    declarations, dependencies = _declarations(signals, refs, data)
    if dependencies and not declarations:
        return dict(proof, dependency_refs=sorted(dependencies))
    def declaration(version, path):
        for ref, declared in declarations.get(version, ()):
            if covers(declared, path):
                return ref, len(declared) < len(path)

    matches = {m for item in items for m in origins(data, item, suffix, declaration)}
    sources = sorted({m[0] for m in matches if m})
    if sources:
        proof["source_refs"] = sources
        if None in matches:
            proof["mixed"] = True
        if any(m and m[1] for m in matches):
            proof["subfield"] = True
        if (exact and row["presence"] != "unknown"
                and not proof.get("mixed") and not proof.get("subfield")):
            proof["relation"] = "direct"
    elif exact and not row.get("member_evidence") and row["presence"] == "present":
        # The compiler can prove a copy even when the value itself is opaque.
        if any("field_relation_direct" in node.get("rules", ()) for node in candidates):
            proof["relation"] = "direct"
    return proof


def sensitivity_status(row):
    """Only a matching declared property can confirm sensitivity of an excess range."""
    relations = {"derived" if p.get("dependency_refs") else p["relation"]
                 for p in row.get("sensitivity_evidence", ())}
    if "direct" in relations:
        return "confirmed"
    if "possible" in relations:
        return "possible"
    if "derived" in relations:
        return "influence"
    return "unreviewed" if row.get("sensitivity_refs") else "unlabelled"

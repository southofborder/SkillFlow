"""Apply scoped changes to the matching requirements only."""
from collections import defaultdict
from copy import deepcopy

from pydantic import ValidationError

from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import _json_object, json_pointer, resolve_pointer
from skillflow.common.validation import StructuralValidationError, schema_error, structural_error
from skillflow.processing.assembly.revision import CORRESPONDENCE_IDENTITY


def _correspondence_groups(fragment):
    groups = {row["requirement_id"]: {"realization": row, "demands": [], "operation_demands": []}
              for row in fragment["realizations"]}
    for row in fragment.get("demands", []):
        groups[row["requirement_id"]]["demands"].append(row)
    for row in fragment.get("operation_demands", []):
        per_requirement = defaultdict(list)
        for goal in row["demands"]:
            per_requirement[goal["requirement_id"]].append(goal)
        for requirement, goals in per_requirement.items():
            groups[requirement]["operation_demands"].append({**row, "demands": goals})
    return groups


def _correspondence_owners(target, fragment):
    for prefix in ("annotation:", "fragment:task-correspondence:"):
        if target.startswith(prefix):
            pointer = target[len(prefix):]
            break
    else:
        return set()
    tokens = pointer.split("/")
    if len(tokens) < 3:
        return set()
    try:
        if tokens[1] in {"realizations", "demands"}:
            return {resolve_pointer(fragment, "/".join(tokens[:3]))["requirement_id"]}
        if tokens[1] == "operation_demands":
            row = resolve_pointer(fragment, "/".join(tokens[:3]))
            if len(tokens) >= 5 and tokens[3] == "demands":
                return {resolve_pointer(row, "/" + "/".join(tokens[3:5]))["requirement_id"]}
            return {goal["requirement_id"] for goal in row["demands"]}
        if tokens[1] == "ir_semantics":
            for row in fragment.get("operation_demands", []):
                prefix = json_pointer("ir_semantics", row["instruction_id"], *row["operation_path"], "demands")
                if pointer == prefix:
                    return {goal["requirement_id"] for goal in row["demands"]}
                if pointer.startswith(prefix + "/"):
                    index = pointer[len(prefix) + 1:].split("/", 1)[0]
                    return {resolve_pointer(row, "/demands/" + index)["requirement_id"]}
    except (KeyError, ValueError, TypeError):
        return set()
    return set()


def correspondence_scope(old_cfg, new_cfg, old_processing, new_processing, old_task, new_task, findings,
                         prior_correspondence, *, old_validation_gaps=(), new_validation_gaps=()):
    """Reuse checked requirement records only within an identical operation universe."""
    if (old_cfg != new_cfg or old_processing != new_processing
            or list(old_validation_gaps) != list(new_validation_gaps)):
        return None
    relevant_task_fields = {"task_sha256", "requirements", "issues"}
    if ({key: value for key, value in old_task.items() if key not in relevant_task_fields}
            != {key: value for key, value in new_task.items() if key not in relevant_task_fields}):
        return None
    old = {row["id"]: row for row in old_task["requirements"]}
    new = {row["id"]: row for row in new_task["requirements"]}
    changed = {req for req in old.keys() | new.keys() if old.get(req) != new.get(req)}
    before_issues = {row["id"]: row for row in old_task["issues"]}
    after_issues = {row["id"]: row for row in new_task["issues"]}
    for issue_id in before_issues.keys() | after_issues.keys():
        before, after = before_issues.get(issue_id), after_issues.get(issue_id)
        if before == after:
            continue
        issues = [row for row in (before, after) if row is not None]
        if any(not row["requirement_ids"] for row in issues):
            return None
        changed.update(req for row in issues for req in row["requirement_ids"])

    located = defaultdict(list)
    for finding in findings:
        if finding.get("domain", "annotation") != "annotation" or finding.get("owner") != "task-correspondence":
            continue
        for target in finding["target_ids"]:
            owners = _correspondence_owners(target, prior_correspondence)
            if not owners or not owners <= old.keys():
                return None
            for owner in owners:
                located[owner].append({"target_id": target, "source_refs": deepcopy(finding.get("source_refs", []))})
    previous = _correspondence_groups(prior_correspondence)
    slots = {req: {"requirement": deepcopy(new[req]), "previous": deepcopy(previous.get(req)),
                   "source_rechecks": located[req], "allow_keep": req not in changed and req in previous}
             for req in sorted((changed | located.keys()) & new.keys())}
    plan = {"identity": CORRESPONDENCE_IDENTITY, "candidate_sha256": canonical_sha256(prior_correspondence),
        "cfg_sha256": canonical_sha256(new_cfg), "processing_sha256": canonical_sha256(new_processing),
        "validation_gaps_sha256": canonical_sha256(list(new_validation_gaps)),
        "old_task_sha256": canonical_sha256(old_task), "new_task_sha256": canonical_sha256(new_task),
        "findings_sha256": canonical_sha256(findings), "slots": slots,
        "removed_requirement_ids": sorted(old.keys() - new.keys())}
    return {**plan, "scope_sha256": canonical_sha256(plan)}


def merge_correspondence_revision(previous, scope, response):
    """Merge whole requirement records without changing another requirement's goals."""
    from skillflow.task.correspondence.response import CorrespondenceFragment

    body = {key: value for key, value in scope.items() if key != "scope_sha256"}
    if (scope.get("identity") != CORRESPONDENCE_IDENTITY or scope.get("scope_sha256") != canonical_sha256(body)
            or scope.get("candidate_sha256") != canonical_sha256(previous)):
        raise ValueError("Task correspondence revision scope does not bind the exact prior fragment")
    try:
        response = _json_object(response)
    except (TypeError, ValueError) as error:
        raise structural_error("correspondence_revision_json", "", str(error)) from error
    if set(response) != {"slots"} or not isinstance(response["slots"], list):
        raise structural_error("correspondence_revision_envelope", "", "Return the authorized slots array only.")
    slots, replacements, supplied = scope["slots"], {}, set()
    for index, row in enumerate(response["slots"]):
        path = json_pointer("slots", index)
        if not isinstance(row, dict) or not isinstance(row.get("requirement_id"), str):
            raise structural_error("correspondence_revision_shape", path, "Each slot requires its explicit requirement_id.")
        req = row["requirement_id"]
        if req not in slots or req in supplied:
            raise structural_error("correspondence_revision_identity", path + "/requirement_id",
                "Use each authorized requirement_id at most once.")
        supplied.add(req)
        if set(row) == {"requirement_id", "keep"} and row["keep"] is True and slots[req]["allow_keep"]:
            continue
        if set(row) != {"requirement_id", "realization", "demands", "operation_demands"}:
            raise structural_error("correspondence_revision_shape", path,
                "Supply a complete realization and both demand arrays, or explicitly keep an unchanged allowed requirement.")
        patch = CorrespondenceFragment.bind_port({"realizations": [row["realization"]],
            "demands": row["demands"], "operation_demands": row["operation_demands"]})
        try:
            parsed = CorrespondenceFragment.model_validate(patch)
        except ValidationError as error:
            raise schema_error(error, path, candidate=patch, schema=CorrespondenceFragment.model_json_schema()) from error
        goals = [*parsed.demands, *(goal for group in parsed.operation_demands for goal in group.demands)]
        if parsed.realizations[0].requirement_id != req or any(goal.requirement_id != req for goal in goals):
            raise structural_error("correspondence_revision_owner", path,
                "The realization and every submitted goal must belong to this exact requirement slot.")
        replacements[req] = patch
    missing = slots.keys() - supplied
    if missing:
        raise StructuralValidationError([{"code": "correspondence_revision_missing", "path": "/slots",
            "message": "The revision omitted a requested requirement slot.", "context": {"requirement_id": req}}
            for req in sorted(missing)])
    invalidated = set(scope["removed_requirement_ids"]) | replacements.keys()
    result = deepcopy(previous)
    result["realizations"] = [deepcopy(replacements[row["requirement_id"]]["realizations"][0])
        if row["requirement_id"] in replacements else row for row in result["realizations"]
        if row["requirement_id"] not in scope["removed_requirement_ids"]]
    present = {row["requirement_id"] for row in result["realizations"]}
    result["realizations"].extend(deepcopy(replacements[req]["realizations"][0]) for req in sorted(replacements.keys() - present))
    demands = [row for row in result.get("demands", []) if row["requirement_id"] not in invalidated]
    operations = {}
    for operation in result.get("operation_demands", []):
        key = operation["instruction_id"], tuple(operation["operation_path"])
        retained = [goal for goal in operation["demands"] if goal["requirement_id"] not in invalidated]
        if retained:
            operations[key] = {**operation, "demands": retained}
    for patch in replacements.values():
        demands.extend(deepcopy(patch["demands"]))
        seen = set()
        for operation in patch["operation_demands"]:
            key = operation["instruction_id"], tuple(operation["operation_path"])
            if key in seen:
                raise structural_error("correspondence_revision_operation", "/slots",
                    "Use one operation demand record per exact operation within a requirement slot.", requirement_id=req)
            seen.add(key)
            group = operations.setdefault(key, {**operation, "demands": []})
            group["demands"].extend(deepcopy(operation["demands"]))
    if demands or "demands" in result:
        result["demands"] = demands
    if operations or "operation_demands" in result:
        result["operation_demands"] = list(operations.values())
    return result

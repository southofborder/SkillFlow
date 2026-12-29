"""Map execution occurrences to their original definition and ports."""



def template_instances(cfg):
    """Return distinct invocation IDs with the source ID of the processing to instantiate."""
    instructions = [ir for b in cfg["blocks"].values() for ir in b["instructions"]]
    by_ref = {ir.get("draft_instruction_id"): ir for ir in instructions if ir.get("draft_instruction_id")}
    copies = {}
    for ir in instructions:
        ref = ir.get("metadata", {}).get("activation_source")
        source = by_ref.get(ref) if isinstance(ref, str) else None
        if (source and source["opcode"] == ir["opcode"] and source["id"] != ir["id"]
                and all(len(source[k]) == len(ir[k]) for k in ("inputs", "outputs"))):
            copies[ir["id"]] = source["id"]
    return copies


def definition_groups(cfg):
    """Index each invocation by the same group used to expand source obligations."""
    groups = {}
    for instance, definition in template_instances(cfg).items():
        groups.setdefault(definition, [definition]).append(instance)
    return {ir: group for group in groups.values() for ir in group}

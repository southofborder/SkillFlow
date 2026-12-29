"""Execution roots and shared-state handoffs, distinct from control-flow edges."""


def entry_roots(cfg):
    """Start every independent component, including the designated entry on a cycle."""
    incoming = {edge["target_block_id"] for edge in cfg["edges"]}
    return {cfg["entry_block_id"]} | (cfg["blocks"].keys() - incoming)


def initial_state_sources(cfg):
    """Locate the normal module exit in the effective graph using its stable draft ref."""
    blocks = cfg["blocks"]
    ends = {b["instructions"][-1].get("draft_instruction_id"): name for name, b in blocks.items()
            if b["instructions"]}
    result = {}
    for name in entry_roots(cfg) - {cfg["entry_block_id"]}:
        rows = blocks[name]["instructions"]
        ref = rows and rows[0].get("metadata", {}).get("initial_state_from")
        if isinstance(ref, str) and ref in ends:
            result[name] = ends[ref]
    return result

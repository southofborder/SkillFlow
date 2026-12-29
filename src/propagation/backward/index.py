"""Task targets and the provenance of shared backward demands."""
from collections import defaultdict

from skillflow.task.correspondence.index import build_demand_target_index, target_id_for

__all__ = ["build_demand_target_index", "target_id_for", "seed_projection"]


def seed_projection(rows, *, shared=()):
    """Project the solved graph onto goals, including late parents and cycles."""
    children, roots = defaultdict(list), defaultdict(list)
    for key, seed, parents in rows:
        # Old records carry their own seed even on a root with a back edge.
        # New solves leave ordinary transfers unowned until the fixed point.
        if seed is not None:
            roots[seed].append(key)
        for parent in parents:
            children[parent].append(key)
    # Record a single owner only where unambiguous. The existing trace
    # index carries the many-to-many membership without copying the proof.
    owner, projection = {}, {}
    for seed, pending in roots.items():
        seen = set()
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            owner[key] = None if key in owner else seed
            pending.extend(children.get(key, ()))
        projection[seed] = seen
    # The additional declaration points to the same physical proof. Extend
    # its trace only through this actual occurrence, never its author's other
    # sites (one declaration can bind several loop iterations or operations).
    for seed, root in shared:
        pending = [root]
        seen = projection[seed]
        while pending:
            key = pending.pop()
            if key not in seen:
                seen.add(key)
                pending.extend(children.get(key, ()))
    return owner, projection

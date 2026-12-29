"""Check that a table distinguishes its promised identities and values."""
from collections import defaultdict

from skillflow.cfg.ir.references import target_key


def positional_tables(paths, *, declared=()):
    """Find fixed positions and parallel projections within a repeated row.

    A single nested collection is not by itself evidence of a table. For
    parallel vectors compare projections with the same suffix in the same
    row. No name is interpreted as a label, a measure or a source promise.
    """
    columns = defaultdict(list)
    for path in paths:
        row = None
        for i, step in enumerate(path):
            if isinstance(step, str):
                continue
            if row is not None and i > row + 1:
                key = target_key(path[:row]), target_key(path[i + 1:])
                columns[key].append((path, row, i))
            row = i if isinstance(step, dict) else None
    for group in columns.values():
        parallel = len({tuple(path[row + 1:i]) for path, row, i in group}) > 1
        for path, row, i in group:
            table = path[:max(0, row - 1)]
            if type(path[i]) is int or parallel or target_key(table) in declared:
                yield table, path


def unpaired(goals, tables, *, structured):
    paths = (g.get("path", []) for g in goals if g["preserve"] == "value" and g.get("expected") is None)
    for table, column in positional_tables(paths, declared=tables):
        evidence = tables.get(target_key(table))
        if not evidence or not evidence.get("aligned", not structured):
            yield table, column

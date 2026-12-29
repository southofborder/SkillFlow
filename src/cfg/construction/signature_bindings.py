"""Use the package signature for each proven slot, retaining independent evidence."""
from skillflow.common.source.signatures import _TS_EXTENSIONS


def bind_requirements(files, span, rows=()):
    if not span["file"].endswith(_TS_EXTENSIONS):
        return list(rows)
    from skillflow.common.source.typescript import signature_requirements

    inferred = signature_requirements(files, span)
    if inferred is None:
        return list(rows)

    def key(row):
        return row["index"], tuple(row.get("path", ()))

    # A package union may have several guarded alternatives at the same path.
    # A second, unguarded description of that field would make all of them mandatory.
    bound = {key(row) for row in inferred}
    return [*inferred, *(row for row in rows if key(row) not in bound and
                        (row.get("path") or row["property"] != "presence"))]

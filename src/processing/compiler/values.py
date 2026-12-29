"""Compile simple source expressions into the existing local value operations."""
from skillflow.common.source.typescript import bind_value


def value_transfer(ir, files):
    from skillflow.processing.compiler.records import _input, _row
    value = bind_value(ir, files)
    if not value or any(p["type"] not in {"literal", "result"} for p in ir["inputs"]):
        return
    ops = []

    def emit(op, **fields):
        name = f"value_{len(ops)}"
        ops.append(dict(op=op, output=name, **fields))
        return dict(kind="local", name=name)

    def lower(item):
        if "literal" in item:
            return dict(kind="literal", value=item["literal"])
        if "input_index" in item:
            ref = _input(item["input_index"])
            if not item["path"]:
                return ref
            missing = {"on_missing": "absent"} if len(item["path"]) == 1 else {}
            return emit("select_part", input=ref, path=item["path"], **missing)
        if "fields" in item:
            base = lower(item["base"]) if item["base"] else None
            members = [dict(path=[key], value=lower(child)) for key, child in item["fields"]]
            if base:
                return emit("update_fields", input=base, updates=members) if members else base
            return emit("build", container="object", parts=members)
        if "index" in item:
            source = item["collection"]
            field = dict(copy_from=dict(source, path=[*source["path"], {"kind": "each"}]),
                         depends=[dict(item["index"], property="value")])
            reason = "The index chooses a collection member. Only the selected member supplies the content."
        else:
            refs = [dict(input_index=part["input_index"], path=part["path"], property="value")
                    for part in item["parts"] if "input_index" in part]
            field = dict(depends=refs)
            reason = "The written text contains the referenced interpolations and literal fragments only."
        return emit("relate", inputs=[_input(i) for i in range(len(ir["inputs"]))],
                    fields=[dict(field, path=[], property="value")], reason=reason)

    return _row(ir, ops, [lower(value)])

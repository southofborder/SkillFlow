"""Bind literal arguments and named operands before expanding calls."""



def _parameters(value):
    """Recoverable inputs of a standalone constructor, including unused fields."""
    if "operand" in value:
        yield value.get("parameter")
    if value.get("base"):
        yield from _parameters(value["base"])
    if "index" in value:
        yield None  # A dynamic choice needs its authored collection and key ports.
    for item in value.get("fields", ()):
        yield from _parameters(item["value"])
    for part in value.get("parts", ()):
        yield from _parameters(part)


def bind_source_arguments(blocks, files):
    """Keep whole supplied formals and inline aggregate arguments at their source call."""
    from skillflow.common.source.typescript import calls_at, function_at, source_facts
    from skillflow.cfg.construction.facts import instruction_ref
    from skillflow.cfg.construction.exceptions import _name

    params = {}
    occupied = set()
    for block in blocks:
        for op in block["operations"]:
            occupied.update([op["ref"], *op["outputs"]])
        if "function" in block and block["operations"]:
            site = function_at(block["function"]["source"], files)
            first = block["operations"][0]
            if site and first["opcode"] == "receive":
                params[site["id"]] = {p["name"]: name for p, name in zip(site["params"], first["outputs"])}
    values = {(v["source"]["file"], v["start"]): v for v in source_facts(files).get("values", ())}
    if not values and not params:
        return

    def ports(value):
        scope = params.get(value["owner"], {})
        names = dict.fromkeys(_parameters(value["value"]))
        if all(n in scope for n in names):
            return [{"result": scope[n]} for n in names]

    for block in blocks:
        ordered = []
        for op in block["operations"]:
            ordered.append(op)
            if op["opcode"] == "receive" or op["metadata"].get("transfer_predecessors"):
                continue
            span = op["source"]
            calls = calls_at(span, files)
            args = op["inputs"]
            if not calls and op["opcode"] == "value":
                rows = [v for v in values.values() if v["source"] == span and not v["argument"]]
                if (len(rows) == 1 and "fields" in rows[0]["value"] and (actual := ports(rows[0]))
                        and all(a in actual or "literal" in a for a in args)):
                    # A missing member can be supplied by a known formal even
                    # when that formal was dropped from the initializer row.
                    args.extend(a for a in actual if a not in args)
                continue
            if len(calls) != 1 or calls[0]["source"] != span or not calls[0]["direct"]:
                continue
            call = calls[0]
            scope = params.get(call["owner"], {})
            unique = sum(row["source"] == span for row in block["operations"]) == 1
            offset = int(bool(call["receiver"]) and len(args) == len(call["args"]) + 1)
            if unique and len(args) == len(call["args"]) + offset:
                for i, name in call.get("whole_args", ()):
                    if name in scope and "result" in args[offset+i]:
                        args[offset+i] = {"result": scope[name]}
                for i, start in call.get("object_args", ()):
                    obj = values.get((span["file"], start))
                    if not obj or args[offset+i] not in (ports(obj) or []):
                        continue
                    source = obj["source"]
                    if (source["end_line"] + 1 == span["start_line"] and not any(
                            p["source"] == source for b in blocks for p in b["operations"])):
                        raise ValueError(f"Build {obj['name']} at {source['file']} line {source['start_line']} "
                                         f"and pass its whole result to {op['ref']} argument {i}.")
            if len(call["args"]) != 1 or call["receiver"] and not offset:
                continue
            value = values.get((span["file"], call["arg_sources"][0]["start"]))
            if not value or not value["argument"] or not ({"fields", "parts"} & value["value"].keys()):
                continue
            if len(args) == offset + 1 and (result := args[offset].get("result")):
                producer = next((p for p in ordered[:-1] if p["source"] == value["source"]
                                 and p["outputs"] == [result] and p["opcode"] == "value"), None)
                if producer:
                    producer["metadata"]["value_start"] = value["start"]
                    continue
            if not unique:
                continue
            actual = ports(value)
            if actual is None or not all(a in actual or "literal" in a for a in args[offset:]):
                continue
            name = _name(occupied, op["ref"] + ".argument")
            occupied.add(name)
            ordered.insert(-1, dict(ref=name, opcode="value", source=value["source"],
                inputs=actual, outputs=[name], metadata={"origin_ref": instruction_ref(block["ref"], name),
                                                       "value_start": value["start"]}))
            op["inputs"] = [*args[:offset], {"result": name}]
        block["operations"] = ordered

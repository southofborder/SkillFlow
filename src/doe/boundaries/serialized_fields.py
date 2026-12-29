"""Read a structured view of recorded text at an actual delivery.

The text and its demands stay intact. A member is a path in the input of
a successful standard serialization, never a property of the output string.
"""
from collections import defaultdict

from skillflow.common.source.typescript import calls_at, source_facts, text_sources
from skillflow.processing.contracts.joint import joint_source_files
from skillflow.propagation.data.summary import _select, collection_length, content_options
from skillflow.propagation.forward.selectors import _values
from skillflow.processing.units.literals import _select_literal, _MISSING, _UNKNOWN

from skillflow.propagation.facts.members import member_versions
from skillflow.processing.contracts.ranges import covers, overlaps
from skillflow.propagation.backward.observations import origins


def _matching_call(instruction, op, files):
    # The span can include an enclosing write. Use the actual arguments to
    # distinguish its formatter from other expressions in that statement.
    span = instruction.get("metadata", {}).get("source_span")
    matches = []
    for call in calls_at(span, files):
        if not call.get("json_encoding") or len(call["args"]) != len(op["inputs"]):
            continue
        first = op["inputs"][0]
        if first["kind"] == "input":
            operand = instruction["inputs"][first["index"]]
            name = operand.get("semantic_name", "").split(".")[-1]
            if not call["direct"] and name != call["args"][0]:
                continue
        elif not call["direct"]:
            continue
        matches.append(call["json_encoding"])
    return matches[0] if len(matches) == 1 else None


def _arrays(data, source, prefix, seen=frozenset()):
    """Keep the actual array identity through enclosing objects and overlays."""
    if not prefix:
        yield source
        return
    if source in seen:
        yield None
        return
    for c in content_options(data, source):
        for part in c.get("updates", c.get("parts", ())):
            key = tuple(part["path"])
            if prefix[:len(key)] == key:
                yield from _arrays(data, part["data"], prefix[len(key):], seen | {source})
                break
            if key[:len(prefix)] == prefix:
                yield None
                break
        else:
            if c["form"] == "field_updates":
                yield from _arrays(data, c["base"], prefix, seen | {source})
            else:
                yield None


def _optional_scalar(values, declared):
    # Absence and a value-bearing alternative must both be supported.
    # An opaque alternative alone cannot prove it can survive serialization.
    return (_MISSING in values and any(v is not _MISSING for v in values)
            and (declared or all(v is not _UNKNOWN for v in values)))


def _member_evidence(data, source, path, objects, typed, optionals):
    position = next((i for i, key in enumerate(path) if type(key) is int), None)
    if position is None:
        return
    # Projecting an optional array can discard a missing branch from the
    # list of concrete arrays. Such a projection is not a complete mapping.
    if any(v is _MISSING for v in _values(data, source, list(path[:position]))):
        return
    suffix = path[position+1:]
    evidence = defaultdict(set)
    for array in _arrays(data, source, path[:position]):
        mapped = member_versions(data, array, path[position]) if array else None
        if mapped is None:
            return
        items, missing = mapped
        if missing:
            evidence["missing_index"].add(array)
        for item in items:
            values = list(_values(data, item, list(suffix)))
            # JSON keeps the slot itself even for undefined. Named members
            # need their own proof on every alternative of the same item.
            if suffix and values and all(v is _MISSING for v in values):
                state = "absent"
            elif suffix and _optional_scalar(values, suffix in optionals.get(item, ())):
                # The same item version can supply a value or omit the key.
                state = "optional"
            elif suffix and (not values or _MISSING in values or
                    _UNKNOWN in values and not _encoded(data, item, suffix, objects, typed)):
                state = "unknown"
            else:
                state = "present"
            evidence[state].add(item)
    return {state: sorted(ids) for state, ids in evidence.items()}


def _encoded(data, source, path, objects, typed=False, seen=frozenset()):
    """A present scalar is emitted, but its type alone cannot establish membership."""
    if source in seen or any(type(k) not in (int, str) for k in path):
        return False
    typed = typed or path in objects.get(source, ())

    def child(version, suffix):
        return _encoded(data, version, suffix, objects, typed, seen | {source})

    def check(c):
        form = c["form"]
        if form == "opaque" and path in objects.get(source, ()):
            return True
        if form == "loop_summary":
            return bool(c["variants"]) and all(check(v["content"]) for v in c["variants"])
        if form == "literal":
            return _select_literal(c["value"], path) is not _MISSING
        if not path and typed:
            return True
        if form == "selection":
            return child(c["base"], (*c["path"], *path))
        if not path:
            return (form in {"field_updates", "accumulated_collection"} or
                    form == "known_parts" and bool(c.get("parts_complete")))
        if form == "accumulated_collection" and type(path[0]) is int:
            from skillflow.propagation.backward.constraints.control import collection_size
            size = collection_size(data, c["base"])
            if size is None:
                return False
            if path[0] < size:
                return child(c["base"], path)
            if c["mode"] == "item":
                return path[0] == size and child(c["added"], path[1:])
            return child(c["added"], (path[0] - size, *path[1:]))
        if form in {"known_parts", "field_updates"}:
            for part in c.get("parts", c.get("updates", ())):
                size = len(part["path"])
                if tuple(part["path"]) == path[:size]:
                    return child(part["data"], path[size:])
            return form == "field_updates" and child(c["base"], path)
        if form == "whole_except":
            return child(c["base"], path)
        return False
    return check(data[source]["content"])


def _paths(data, source, encoding, objects=None, optionals=None):
    from skillflow.propagation.facts.fields import _field_paths
    custom = set(map(tuple, encoding["custom"]))
    if () in custom:
        return
    scalars = set(map(tuple, encoding["scalars"]))
    optional_scalars = set(map(tuple, encoding.get("optional_scalars", ())))
    choices = content_options(data, source)
    opened = any(c["form"] != "literal" and not c.get("parts_complete") for c in choices)
    # Array positions are preserved, even where undefined becomes null.
    paths = {tuple(p) for p in _field_paths(data, source) if p and all(type(k) in (int, str) for k in p)}
    # Named-field enumeration does not itself include terminal array slots.
    for path in [(), *paths]:
        for value in _values(data, source, list(path)):
            if isinstance(value, list):
                paths.update((*path, i) for i in range(len(value)))
    parents = {path[:i] for path in paths for i in range(1, len(path))}
    for path in sorted(paths - parents, key=str):
        if any(path[:len(prefix)] == prefix for prefix in custom):
            continue
        evidence = _member_evidence(data, source, path, objects or {}, path in scalars, optionals or {})
        if evidence:
            if "unknown" in evidence or "optional" in evidence:
                presence = "unknown"
            elif "present" not in evidence:
                continue
            else:
                presence = "conditional" if len(evidence) > 1 else "present"
            yield {"path": list(path), "presence": presence, "member_evidence": evidence,
                   "optional": "optional" in evidence and "unknown" not in evidence,
                   "open": opened or presence == "unknown" or bool(custom)}
            continue
        values = list(_values(data, source, list(path)))
        array_slot = type(path[-1]) is int
        if not values or all(value is _MISSING for value in values) and not array_slot:
            continue
        unknown = any(v is _UNKNOWN for v in values) and not _encoded(
            data, source, path, objects or {}, path in scalars)
        # An existing slot is encoded even when its value becomes null.
        # Across variants the array itself may end before this slot.
        may_skip = (not array_slot or len(values) > 1) and (unknown or any(v is _MISSING for v in values))
        # An unmapped array index has no corresponding item witness.
        optional = may_skip and all(type(k) is str for k in path) and _optional_scalar(
            values, path in optional_scalars or _encoded(data, source, path, optionals or {}))
        yield {"path": list(path), "presence": "unknown" if may_skip else "present", "optional": optional,
               "open": opened or unknown or bool(custom)}


def _inline_sources(instructions, files):
    """Recover a split argument from an actual def-use link in older graphs."""
    values = {out["identifier"]: ir for ir in instructions.values() if ir.get("opcode") == "value"
              for out in ir.get("outputs", ()) if out["type"] == "result"}
    starts = {}
    for consumer in instructions.values():
        span = consumer.get("metadata", {}).get("source_span")
        inputs = consumer.get("inputs", ())
        for index, operand in enumerate(inputs):
            producer = values.get(operand.get("identifier"))
            if not span or not producer or producer.get("metadata", {}).get("source_span") != span:
                continue
            calls = calls_at(span, files)
            if len(calls) != 1:
                continue
            call = calls[0]
            offset = len(inputs) - len(call["args"])
            if 0 <= offset <= int(bool(call["receiver"])) and index >= offset:
                starts[producer["id"]] = call["arg_sources"][index - offset]["start"]
    return starts


def _interpolations(spec, templates, ir, contract):
    """Source fragments supply content. The contract disambiguates multiple expressions."""
    ports = {ref["index"]: i for i, ref in enumerate(spec["inputs"]) if ref["kind"] == "input"}
    if not templates or not ports:
        return []
    rules = contract.get("rules", ())
    literal_slots = {slot for port, slot in ports.items() if ir["inputs"][port]["type"] == "literal"}
    origins = {(row["input_index"], tuple(map(str, use["path"])))
               for rule in rules for row in rule["inputs"] if row["input_index"] not in literal_slots
               for use in row["required"]}
    matches = []
    for template in templates:
        parts = [(i, ports.get(p["input_index"]), p) for i, p in enumerate(template["parts"])
                 if "input_index" in p]
        if not parts or any(slot is None for _, slot, _ in parts):
            continue
        if len(templates) > 1 and origins != {(slot, tuple(map(str, part["path"]))) for _, slot, part in parts}:
            continue
        matches.append(parts)
    return matches[0] if len(matches) == 1 else []


class SerializationIndex:
    """Index the actual compute alternatives by serialized output version once."""

    def __init__(self, engine):
        self.engine = engine
        self.sources = defaultdict(set)
        self.encoding = {}
        self.objects = {}
        self.optionals = {}
        self.booleans = {}
        self.fixed_keys = {}
        self.arrays = {}
        self.outputs = defaultdict(dict)
        self.reply_members = {}
        self.cache = {}
        self.fragments = defaultdict(set)
        material = (getattr(engine, "annotation", None) or {}).get("material", {})
        if not material.get("source", {}).get("files"):
            return
        files = joint_source_files(material)
        from skillflow.propagation.backward.contracts import typed_calls
        for key, kind, record, contract, call in typed_calls(engine, files):
            if kind == "deliver":
                if call and len(call["args"]) == len(record["inputs"]):
                    for field in call.get("array_inputs", ()):
                        self.arrays[key, field["input_index"], tuple(field["path"])] = field["scalars"]
                continue
            for versions in record["outputs"]:
                for version in versions:
                    for path in contract.get("output_paths", ()):
                        self.outputs[version][tuple(path)] = "interface", contract["evidences"]
                    for path in call.get("output_paths", ()):
                        self.outputs[version].setdefault(tuple(path), (call["output_basis"], [call["output_source"]]))
                    if call.get("output_members"):
                        self.reply_members[version] = call
        for version, fields in self.outputs.items():
            self.objects[version] = set(fields)
        def record_shape(versions, shape):
            self.objects.update(dict.fromkeys(versions, frozenset(map(tuple, shape["scalars"]))))
            self.optionals.update(dict.fromkeys(versions, frozenset(map(tuple, shape.get("optional_scalars", ())))))
            if shape.get("booleans"):
                self.booleans.update(dict.fromkeys(versions, frozenset(map(tuple, shape["booleans"]))))

        shapes = defaultdict(list)
        for obj in source_facts(files).get("json_objects", ()):
            span = obj["source"]
            shapes[span["file"], span["start_line"], span["end_line"]].append(obj)
        inline = _inline_sources(engine.index.instructions, files)
        rules = getattr(engine, "compiled", {}).get("ir_semantics", {})
        texts = {}
        for key, op in engine.ops.items():
            spec = op["spec"]
            if spec["op"] == "append" and spec["mode"] == "item" and op["record"]["outputs"]:
                ir = engine.index.instructions[op["position"]["instruction_id"]]
                span = ir.get("metadata", {}).get("source_span")
                items = [c["json_item"] for c in calls_at(span, files) if c.get("json_item")]
                if len(items) == 1 and not items[0]["custom"]:
                    record_shape(op["record"]["inputs"][1], items[0])
                continue
            if spec["op"] in {"build", "compute"} and shapes:
                ir_id = op["position"]["instruction_id"]
                ir = engine.index.instructions[ir_id]
                span = ir.get("metadata", {}).get("source_span")
                matches = span and shapes.get((span["file"], span["start_line"], span["end_line"]))
                # A nested build in the same statement has its own member types.
                bindings = rules.get(ir_id, {}).get("output_bindings", ())
                if (matches and len(matches) == 1 and len(bindings) == 1
                        and bindings[0]["value"] == {"kind": "local", "name": spec.get("output")}):
                    shape = matches[0]
                    versions = [v for outputs in op["record"]["outputs"] for v in outputs]
                    if spec["op"] == "build" and not shape["custom"]:
                        record_shape(versions, shape)
                    elif shape.get("keys") and spec["op"] == "compute" and hasattr(engine, "contracts"):
                        # A lowered compute may retain the field map but have
                        # opaque forward content. Match its actual output only.
                        contract = (engine.contracts.entry(key) or {}).get("contract", {})
                        keys = frozenset(shape["keys"])
                        parts = contract.get("output_parts", ())
                        if parts and all(p["path"] and isinstance(p["path"][0], str) for p in parts) and (
                                {p["path"][0] for p in parts} == keys):
                            self.fixed_keys.update(dict.fromkeys(versions, keys))
            if spec["op"] == "build":
                continue
            if spec["op"] != "compute" or not spec["inputs"] or (op.get("case") or {}).get("disposition") == "throw":
                continue
            ir_id = op["position"]["instruction_id"]
            ir = engine.index.instructions[ir_id]
            encoding = _matching_call(ir, spec, files)
            if not encoding and ir_id not in texts:
                source = ir
                if ir_id in inline and "value_start" not in ir["metadata"]:
                    source = dict(ir, metadata=dict(ir["metadata"], value_start=inline[ir_id]))
                texts[ir_id] = text_sources(source, files)
            parts = []
            if not encoding and texts[ir_id]:
                contract = spec.get("demand_transfer", {})
                if len(texts[ir_id]) > 1 and hasattr(engine, "contracts"):
                    contract = (engine.contracts.entry(key) or {}).get("contract", contract)
                parts = _interpolations(spec, texts[ir_id], ir, contract)
            if not encoding and not parts:
                continue
            self.encoding[key] = encoding
            record = op["record"]
            for frame in record.get("alternatives") or [record]:
                if not frame["outputs"] or not frame["inputs"]:
                    continue
                for result in frame["outputs"][0]:
                    if encoding:
                        self.sources[result].update((key, item) for item in frame["inputs"][0])
                    for i, slot, part in parts:
                        for item in frame["inputs"][slot]:
                            self.fragments[result].add((key, slot, item, i, tuple(part["path"]),
                                                        part.get("opaque", False)))

    def required_when_present(self, item, goal):
        """Match an actual projection, never invent a response row or its index."""
        if (not self.reply_members or item["presence"] != "present" or goal["excluded_paths"]
                or not covers(item["path"], goal["path"]) or goal["property"] not in {"value", "cardinality"}):
            return

        def lookup(version, path):
            call = self.reply_members.get(version)
            if call and any(m["property"] == goal["property"] and len(m["path"]) == len(path)
                            and covers(m["path"], path) for m in call["output_members"]):
                return dict(data_id=version, path=path, basis=call["output_basis"], source=call["output_source"])

        matches = list(origins(self.engine.index.data, item["data_id"], goal["path"], lookup))
        if matches and all(matches):
            distinct = {(m["data_id"], str(m["path"])): m for m in matches}
            return [distinct[k] for k in sorted(distinct)]

    def value_basis(self, item, goal):
        """When a property fixes the emitted value, identify the supporting fact."""
        path, prop = item["path"], goal["property"]
        if (prop not in {"truth", "cardinality"} or len(goal["path"]) != len(path)
                or not covers(goal["path"], path) or any(overlaps(h, path) for h in goal.get("excluded_paths", ()))
                or item["presence"] == "unknown" and not item.get("optional")):
            return None
        data = self.engine.index.data
        encoding = self.encoding.get(item.get("operation_id")) or {}

        def determined(version, suffix):
            # A partial array may have [] as a shape witness in _values.
            # Use the actual alternatives and require exact length instead.
            options = _select(data, version, suffix, frozenset())
            if not options:
                return False
            if prop == "cardinality":
                return (all(c["form"] in {"literal", "mapped_collection", "accumulated_collection"} for c in options)
                        and collection_length(data, options) == 0)
            # JSON omits undefined object members. A raw slot can still contain undefined.
            typed = (tuple(suffix) in self.booleans.get(version, ())
                     and (bool(encoding) or tuple(suffix) not in self.optionals.get(version, ())))
            typed = typed or path in encoding.get("booleans", ())
            return all(c["form"] == "literal" and type(c["value"]) is bool
                       or c["form"] == "opaque" and typed and not c.get("known_object") for c in options)

        members = item.get("member_evidence")
        if members:
            # The recorded index can have different producers in different loop iterations.
            versions = [*members.get("present", ()), *members.get("optional", ())]
            suffix = path[next(i for i, step in enumerate(path) if type(step) is int) + 1:]
            if not versions or members.get("unknown") or not all(determined(v, suffix) for v in versions):
                return None
        elif not determined(item["data_id"], path):
            return None
        return "boolean" if prop == "truth" else "empty_array"

    def text_members(self, data_id):
        """Report interpolations only for the text actually carried by this version."""
        if not self.fragments:
            return
        def visit(version, prefix):
            for key, slot, item, i, path, opaque in sorted(self.fragments.get(version, ()), key=str):
                yield dict(operation_id=key, input_index=slot, data_id=item, path=list(path),
                           presence="unknown" if opaque else "present", part_index=i,
                           carrier_path=prefix)
            content = self.engine.index.data[version]["content"]
            if content["form"] == "known_parts":
                for member in content["parts"]:
                    yield from visit(member["data"], prefix + member["path"])
        yield from visit(data_id, [])

    def response_fields(self, source, path):
        """Concrete fields of this opaque reply, common to all copied alternatives."""
        if not self.outputs:
            return []
        data = self.engine.index.data

        def declared(version, selected):
            if version in self.outputs and data[version]["content"]["form"] == "opaque":
                return {p[len(selected):] for p in self.outputs[version]
                        if len(p) > len(selected) and p[:len(selected)] == tuple(selected)}

        choices = list(origins(data, source, path, declared))
        if not choices or not all(choices):
            return []
        fields = set.intersection(*choices)
        parents = {p[:i] for p in fields for i in range(1, len(p))}
        return [path + list(p) for p in sorted(fields - parents, key=str)]

    def _json_fields(self, source, encoding):
        fields = list(_paths(self.engine.index.data, source, encoding, self.objects, self.optionals))
        for member in fields or [{"path": []}]:
            path = member["path"]
            parts = [] if encoding["custom"] else self.response_fields(source, path)
            if parts:
                # The return contract guarantees these values, not a closed record.
                yield dict(path=path, presence="unknown", excluded_paths=parts)
                for part in parts:
                    yield dict(path=part, presence="present")
            elif fields:
                yield member

    def members(self, operation_id, slot, data_id):
        if data_id not in self.sources or data_id not in self.engine.ops[operation_id]["record"]["inputs"][slot]:
            return []
        result = []
        for key, source in sorted(self.sources[data_id]):
            if (key, source) not in self.cache:
                self.cache[key, source] = list(self._json_fields(source, self.encoding[key]))
            encoding = self.encoding[key]
            for member in self.cache[key, source]:
                item = dict(member, operation_id=key, input_index=0, data_id=source)
                # Requiring a wrapper key does not require every descendant.
                for mode in ("required", "optional"):
                    if member["path"] in encoding.get(mode + "_paths", ()):
                        item["member_contract"] = mode
                        break
                for field in encoding.get("member_types", ()):
                    if field["path"] == member["path"]:
                        item["member_type"] = field["type"]
                        break
                result.append(item)
        return result

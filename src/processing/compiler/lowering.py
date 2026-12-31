"""Bind computation units in order and lower them to execution records."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from itertools import count

from pydantic import ValidationError

from skillflow.cfg.ir.references import cfg_instructions
from skillflow.common.llm.recording import canonical_sha256
from skillflow.common.source.evidence import json_pointer
from skillflow.common.validation import structural_error
from skillflow.processing.compiler.choices import _choice_ops, _field_references, _port, _relation_ops, inherited_updates
from skillflow.processing.compiler.relations import response_rows
from skillflow.processing.compiler.scope import (
    _invocation_phases, _is_unit, _local_control, _nested_choices, _rename_refs, _scope_unit,
    _source, _split_choices, _unbound_raises,
)
from skillflow.processing.generation import response as flat
from skillflow.processing.units.models import Relation, Unit


def _unresolved_argument(row, target, evidence):
    missing = f"Remaining interface requirements for argument {row['input_index']} at {target} are unspecified."
    row.update(remainder="unresolved", gap={"code": "missing_interface", "reason": row.get("reason") or missing,
        "missing": missing, "resolution": "Identify the parameter requirements of this target.", "evidences": evidence})


def _interface(effect, reason, evidence):
    from skillflow.processing.compiler.declared_inputs import with_declared
    contract = _invocation(effect, reason, evidence)
    if effect.get("relations"):
        contract["result_needs"] = response_rows(effect["relations"], effect["fields"], reason, evidence)
    return with_declared(effect, contract, evidence)


def _invocation(effect, reason, evidence):
    from skillflow.processing.compiler.declared_inputs import add_required
    results = {"result_needs": effect["result_needs"]} if effect.get("result_needs") else {}
    if effect.get("input_contract") is not None:
        contract = deepcopy(effect["input_contract"])
        add_required(contract["inputs"], effect.get("required") or ())
        return {**contract, **results}
    rows = [{"input_index": i, "required": [], "remainder": "independent", "reason": reason}
            for i in range(len(effect["fields"]))]
    add_required(rows, effect.get("required") or ())
    for row in rows:
        # Positive claims cover only those paths. A whole-value requirement
        # already exhausts its argument, including when presence is conditional.
        if any(r["property"] == "value" and not r.get("path") for r in row["required"]):
            continue
        _unresolved_argument(row, effect["target"], evidence)
    return {"inputs": rows, "reason": reason, "evidences": evidence, **results}


def _unit(record, ir, locations, evidence, unique, *, direct=False):
    unit = Unit.model_validate(record).model_dump(mode="json", by_alias=True)
    # Do not strip null from literal values (including nested JSON).
    for item in [unit, *unit["effects"], *unit["relations"]]:
        for key in [k for k, v in item.items() if v is None]:
            del item[key]
    citations = unit["evidences"] or evidence
    sources = [{**e, "reason": e.get("reason") or "The cited source defines this operation."}
               for e in citations if "file" in e]
    reason = unit.get("reason") or next((e["reason"] for e in sources if e.get("reason")),
                                       "The cited source defines this field mapping.")
    inputs, ops, responses = [], [], {}
    effects = unit["effects"]
    raw = unit.get("inputs", range(len(ir["inputs"])))
    for ref in raw:
        if isinstance(ref, dict) and "source" in ref:
            location = ref["source"]
            kind = locations.get(location, {}).get("kind")
            op = {"op": "read", "location": location, "output": ref["name"]}
            if kind not in {"storage", "runtime_context"}:
                op.update(op="receive", inputs=[])
                if kind in {"tool", "remote"}:
                    op["input_contract"] = _interface({"target": location, "fields": []}, reason, sources)
            ops.append(op)
            ref = ref["name"]
        elif isinstance(ref, dict) and "response" in ref:
            index = ref["response"]
            if index >= len(effects) or effects[index]["kind"] != "deliver" or index in responses:
                raise ValueError("A response must identify one distinct delivery in this unit")
            responses[index] = ref["name"]
            ref = ref["name"]
        inputs.append(_port(ref))
    resources = set()
    for i, ref in enumerate(inputs):
        if ref["kind"] == "input":
            if ref["index"] >= len(ir["inputs"]):
                raise ValueError(f"CFG input {ref['index']} does not exist")
            if ir["inputs"][ref["index"]]["type"] == "external_resource":
                resources.add(i)
    if direct and not any("if" in field or "expression" in field for field in unit["relations"]):
        from skillflow.processing.compiler.source_fields import refine_fields
        refine_fields(ir, unit, inputs)
    pending = defaultdict(list)
    for row in unit["relations"]:
        name = row.pop("output")
        pending[name].append(row)
    split = len(pending) > 1
    actions = ir.get("metadata", {}).get("source_actions", [])
    shared = (len(actions) > 1 and not split and not effects and "action" not in unit
              and all((a.get("role") or a["kind"]) == "value" for a in actions))

    def emit(name):
        if name not in pending:
            return
        fields = pending.pop(name)
        for field in fields:
            if "expression" not in field:
                continue
            if not field["path"] and len(fields) != 1:
                raise ValueError(f"An exact expression defines {name} once")
            expression = field.pop("expression")
            refs = []
            def bind(node):
                if node["op"] == "ref":
                    ref = node["value"]
                    actual = resolve(ref["index"] if ref["kind"] == "input" else ref)
                    if actual not in refs:
                        refs.append(actual)
                    node["value"] = actual
                for key in ("arg", "left", "right"):
                    if key in node:
                        bind(node[key])
                for arg in node.get("args", ()):
                    bind(arg)
            bind(expression)
            output = unique() if field["path"] else name
            ops.append(dict(op="compute", inputs=refs, output=output, dependencies=["derived"] * len(refs),
                            expression=dict(expression=expression, evidences=sources)))
            if not field["path"]:
                return
            field.update(property="value", depends=[], uncertain=[], copy_from=dict(input_index=len(inputs), path=[]))
            inputs.append(_port(output))
        base = None
        roots = [row for row in fields if not row["path"]]
        if (any(r.get("copy_from") for r in roots)
                and any(r["path"] and r.get("property", "value") == "value" for r in fields)):
            root = roots[0]
            if len(roots) != 1 or root["property"] != "value" or root["depends"] or root["uncertain"]:
                raise ValueError("Use a single whole copy as the base of an object update")
            fields.remove(root)
            fields = inherited_updates(root["copy_from"], fields)
            if len(fields) != 1 or fields[0]["path"]:
                base = resolve(root["copy_from"])
        if base is not None or any("if" in field for field in fields):
            def accept(group, ordinary):
                emit_fields(group, ordinary, split=True)
            _choice_ops(name, fields, ir, unique, resolve, accept, ops, base=base)
            return
        emit_fields(name, fields, split=split, shared=shared)

    def emit_fields(name, fields, *, split, shared=False):
        # The request cannot consume its own future response. Only a generated
        # subcomputation may narrow its own slots, never the unit's arguments.
        unavailable = set(responses.values())
        available = [i for i, v in enumerate(inputs) if i not in resources
                     and (v.get("kind") != "local" or v["name"] not in unavailable)]
        remap = {i: j for j, i in enumerate(available)}
        for field in fields:
            for ref in _field_references(field):
                index = ref["input_index"]
                if index not in remap:
                    raise ValueError(f"Field {name} depends on unavailable input {index}")
                ref["input_index"] = remap[index]
        ops.extend(_relation_ops(name, fields, [inputs[i] for i in available], reason, unique,
                                 split=split, shared=shared))

    def resolve(ref):
        if isinstance(ref, dict) and "input_index" in ref:
            value = resolve(ref["input_index"])
            path = ref["path"]
            if not path:
                return value
            if any(type(k) not in (str, int) for k in path):
                raise ValueError("Use a field relation for a member selection")
            name = unique()
            ops.append({"op": "select_part", "input": value, "path": path, "output": name})
            return _port(name)
        port = _port(ref, inputs)
        if port["kind"] == "local":
            emit(port["name"])
            if port["name"] in responses.values():
                raise ValueError("A response is not available before its request")
        return port

    for index, effect in enumerate(effects):
        target = effect["target"]
        if effect["kind"] == "deliver":
            # Resolve before releasing this effect's response. A receiver can
            # come from an earlier call, but never from its own result.
            receiver = resolve(effect["receiver"]) if "receiver" in effect else None
            fields = [resolve(ref) for ref in effect["fields"]]
            if ((effect.get("relations") or effect.get("result_needs"))
                    and (index not in responses or locations.get(target, {}).get("kind") not in {"tool", "remote"})):
                raise ValueError("Response relations require a tool or remote delivery with a response")
            if index in responses:
                op = {"op": "call", "location": target, "output": responses.pop(index), "inputs": fields}
            else:
                op = {"op": "deliver", "target": target, "inputs": fields}
            if receiver is not None:
                op["receiver"] = receiver
            if locations.get(target, {}).get("kind") in {"tool", "remote"}:
                op["input_contract"] = _interface(effect, reason, sources)
            # A user emission has no callable interface. Its actual fields
            # still constitute the complete payload, regardless of optional
            # interface notes supplied with the unit.
            elif (locations.get(target, {}).get("kind") != "user"
                  and ("required" in effect or "input_contract" in effect)):
                raise ValueError("Only a tool or remote receiver has interface requirements")
        else:
            after = effect["after"]
            op = {"op": "write", "target": target}
            if effect.get("controls"):
                op["controls"] = [resolve(ref) for ref in effect["controls"]]
            if after == {"absent": True}:
                op["mode"] = "delete"
            elif isinstance(after, dict) and "append" in after:
                op.update(mode="append", input=resolve(after["append"]))
            else:
                op.update(mode="replace", input=resolve(after))
            if effect["may"]:
                op["may"] = True
        ops.append(op)
    for name in list(pending):
        emit(name)
    outputs = [resolve(ref) for ref in unit["outputs"]]
    segment = {"mode": unit["mode"], "ops": ops, "evidences": citations}
    if unit["mode"] == "model":
        # Selection or construction may not use every supplied field. The
        # model nevertheless saw those arguments before any projection.
        visible = [v for i, v in enumerate(inputs[:len(raw)]) if i not in resources
                   and not (isinstance(raw[i], dict) and ("source" in raw[i] or "response" in raw[i]))]
        if visible:
            segment["model_inputs"] = visible
    if unit["mode"] == "local":
        segment["returns"] = [resolve(ref) for ref in unit.get("returns", [])]
    elif "returns" in unit:
        raise ValueError("Only local processing can declare returned model-visible values")
    return segment, outputs


def _bindings(record, ir, owners, processing):
    """Actions own whole units, never a model-authored list of generated paths."""
    from skillflow.processing.compiler.actions import action_coordinates, recover_linear_bindings
    actions = ir.get("metadata", {}).get("source_actions") or record.get("source_actions", [])
    if len(actions) < 2 or "action_bindings" in record:
        return
    if not owners:
        from skillflow.cfg.construction.facts import source_action_role
        if (all(source_action_role(a) == "value" for a in actions) and
                len(record["segments"]) == 1 and
                [op.get("op") for op in record["segments"][0].get("ops", [])] == ["relate"]):
            shared = ["segments", 0, "ops", 0]
            binding = {a["ref"]: [shared] for a in actions}
            binding[actions[-1]["ref"]] = [list(p) for p, _ in action_coordinates(record)]
            record["action_bindings"] = binding
            return
        binding, _ = recover_linear_bindings(record, ir, processing)
        if binding:
            record["action_bindings"] = binding
        return
    bindings = {a["ref"]: [] for a in actions}
    producers = {}
    for pos, _ in action_coordinates(record):
        if pos[0] == "segments":
            name = owners.get(pos[1])
            if name is None:
                raise ValueError("Name each action in this multi-action unit sequence")
            if pos[2] == "ops":
                op = record["segments"][pos[1]]["ops"][pos[3]]
                if "output" in op:
                    producers[op["output"]] = name
            elif "output" in record["segments"][pos[1]]:
                producers[record["segments"][pos[1]]["output"]] = name
        else:
            value = record["output_bindings"][pos[1]]["value"]
            name = producers.get(value.get("name"), actions[-1]["ref"])
        if name not in bindings:
            raise ValueError(f"Unknown source action {name}")
        bindings[name].append(list(pos))
    if ir["opcode"] in {"return", "dispatch"}:
        bindings[actions[-1]["ref"]].append(["terminator"])
    record["action_bindings"] = bindings


def lower_record(record, ir, processing, *, arrays=()):
    """Direct unit for a single IR, or ordered units in CFG case/member scopes."""
    identifiers = set()
    def collect_names(value):
        if isinstance(value, str):
            identifiers.add(value)
        elif isinstance(value, dict):
            for child in value.values():
                collect_names(child)
        elif isinstance(value, list):
            for child in value:
                collect_names(child)
    collect_names(record)
    serial = count()
    def unique():
        name = f"unit_part_{next(serial)}"
        while name in identifiers:
            name += "_"
        identifiers.add(name)
        return name

    locations = processing.get("locations") or {}
    evidence = record.get("evidences") or _source(ir)
    actions = ir.get("metadata", {}).get("source_actions") or record.get("source_actions", [])
    owners = {}
    if _is_unit(record):
        if record.get("action") is not None and (len(actions) != 1 or actions[0]["ref"] != record["action"]):
            raise ValueError("Action references belong on the individual segments of a composite IR")
        segment, ports = _unit(record, ir, locations, evidence, unique, direct=True)
        active = any(segment.get(key) for key in ("ops", "returns", "model_inputs"))
        lowered = {"evidences": evidence, "segments": [segment] if active else [],
                   "output_bindings": [{"output_index": i, "value": port} for i, port in enumerate(ports)]}
    else:
        from skillflow.cfg.construction.calls import RAW_RESPONSE
        lowered = deepcopy(record)
        lowered.setdefault("evidences", evidence)
        def visit(segments, inherited, names, top=False):
            empty = set()
            for i, item in enumerate(segments):
                cite = item.get("evidences") or inherited
                if top and "action" in item:
                    owners[i] = item.pop("action")
                if _is_unit(item) or "action" in item or "segments" in item and "evidences" not in item:
                    segment, ports = _unit(item, ir, locations, cite, unique)
                    _scope_unit(segment, ports, names, unique)
                    if top and ports:
                        bindings = lowered.setdefault("output_bindings", [])
                        for value in ports:
                            bindings.append({"output_index": len(bindings), "value": value})
                    if not top and ports:
                        raise ValueError("Nested results escape only through the case or member yield")
                    if ((not top or len(actions) <= 1) and segment["mode"] != "model"
                            and not any(segment.get(k) for k in ("ops", "returns", "model_inputs"))):
                        empty.add(i)
                    segments[i] = segment
                else:
                    if _local_control(item):
                        item["returns"] = []
                    for case in _unbound_raises(item):
                        del case["raise"]
                    for case in item.get("cases", []):
                        local = names.copy()
                        _rename_refs(case.get("guard"), names)
                        visit(case.get("segments", []), case.get("evidences") or cite, local)
                        for key in ("yield", "raise"):
                            _rename_refs(case.get(key), local)
                    if "body" in item:
                        local = names.copy()
                        _rename_refs(item.get("collection"), names)
                        visit(item["body"], cite, local)
                        _rename_refs(item.get("yield"), local)
                    _rename_refs(item.get("ops"), names)
                if top and i in owners and len(actions) == 1 and owners[i] != actions[0]["ref"]:
                    # The former composite action can survive on a no-op output
                    # alias after the successor has taken ownership of selection.
                    # RAW_RESPONSE validation still checks the actual result.
                    if not (actions[0]["kind"] == RAW_RESPONSE and owners[i] == actions[0]["ref"] + ".projection"
                            and i in empty and len(ports) == 1 and ports[0].get("kind") == "local"):
                        raise ValueError(f"Unknown source action {owners[i]}")
            if empty:
                # Keep the enclosing yield, throw or output alias even when it does no work.
                segments[:] = [s for i, s in enumerate(segments) if i not in empty]
        names = {}
        explicit = list(lowered.get("output_bindings", []))
        visit(lowered.get("segments", []), evidence, names, True)
        _rename_refs(explicit, names)
        if len(actions) == 1 and actions[0]["kind"] == RAW_RESPONSE:
            # The normal successor owns the projection. A trailing local
            # selection that neither escapes nor feeds an effect is dead.
            for group in lowered["segments"]:
                for case in group.get("cases", []):
                    steps = case.get("segments")
                    if not steps or not case.get("yield") or steps[-1].get("mode") != "local":
                        continue
                    ops = steps[-1].get("ops", [])
                    if (len(ops) == 1 and ops[0].get("op") == "select_part" and not steps[-1].get("returns")
                            and ops[0]["input"] == case["yield"]):
                        steps.pop()
    expanded, assigned = [], {}
    for i, item in enumerate(lowered["segments"]):
        if "body" in item:
            item["body"] = [step for child in item["body"] for step in _split_choices(child)]
        for step in (*_nested_choices(item, unique), *_split_choices(item)):
            if i in owners:
                assigned[len(expanded)] = owners[i]
            expanded.append(step)
    lowered["segments"] = expanded
    from skillflow.processing.compiler.conditions import normalize_choices
    aliases = normalize_choices(ir, expanded, arrays, evidence)
    if ir.get("opcode") == "receive":
        # A whole copy of a caller operand includes the supplied-or-omitted snapshot.
        for binding in lowered.get("output_bindings", []):
            ref = binding["value"]
            if ref.get("kind") == "local" and ref["name"] in aliases:
                source, path = aliases[ref["name"]]
                if not path and source["kind"] == "input":
                    binding["value"] = source
    _invocation_phases(expanded)
    _bindings(lowered, ir, assigned, processing)
    return lowered


def uses_units(item):
    if not isinstance(item, dict):
        return False
    if (_is_unit(item) or _local_control(item) or _unbound_raises(item)
            or "action" in item or "segments" in item and "evidences" not in item):
        return True
    return any(uses_units(child) for key in ("segments", "cases", "body")
               if isinstance(item.get(key), list) for child in item[key])


def location_references(record):
    """Collect symbolic locations at the revision boundary before expansion."""
    if isinstance(record, dict):
        if _is_unit(record):
            for ref in record.get("inputs") or []:
                if isinstance(ref, dict) and isinstance(ref.get("source"), str):
                    yield ref["source"]
            for effect in record.get("effects") or []:
                if isinstance(effect, dict) and isinstance(effect.get("target"), str):
                    yield effect["target"]
        for key in ("segments", "body", "cases"):
            if isinstance(record.get(key), list):
                for child in record[key]:
                    yield from location_references(child)


def _one_way_completion(record, ir, locations, consumed):
    """An unused normal slot of a protected emission can carry completion.

    Only the producer's completion/exception remain observable. Never supply a
    fictional response (including a JSON null) to a consumer of a real result.
    """
    if ir["opcode"] != "call" or record.get("output_bindings") or len(record.get("segments", [])) != 1:
        return None
    group = record["segments"][0]
    outcome = group.get("outcome")
    if outcome is None or outcome.get("completion_index") is not None:
        return None
    flat.FlatOutcome.model_validate(outcome)
    slots = set(range(len(ir["outputs"]))) - {outcome.get("exception_index")}
    if len(slots) != 1:
        return None
    slot, = slots
    if ir["outputs"][slot]["identifier"] in consumed or outcome.get("return_index", slot) != slot:
        return None
    operand = {"instruction_id": ir["id"], "side": "output", "index": slot}
    if any(operand in loc.get("operand_refs", []) for loc in locations.values()):
        return None
    normal = [c for c in group.get("cases", []) if c.get("disposition") == "return"]
    if not normal:
        return None
    placeholders = []
    for case in normal:
        steps = case.get("segments", [])
        effects = [effect for step in steps for effect in step.get("effects", [])]
        if (len(effects) != 1 or effects[0].get("kind") != "deliver"
                or locations.get(effects[0]["target"], {}).get("kind") != "user"
                or any(isinstance(v, dict) and "response" in v for s in steps for v in s.get("inputs") or [])):
            return None
        if "return_index" in outcome:
            ref = case.get("yield") or {}
            if ref.get("kind") != "local":
                return None
            matches = [(s, row) for s in steps for row in s.get("relations", []) if row.get("output") == ref["name"]]
            if len(matches) != 1:
                return None
            step, row = matches[0]
            field = Relation.model_validate(row)
            if field.depends or field.uncertain or field.copy_from or field.path or field.property != "value":
                return None
            placeholders.append((case, step, row))
        elif case.get("yield") is not None:
            return None
    for case, step, row in placeholders:
        del case["yield"]
        step["relations"].remove(row)
    outcome.pop("return_index", None)
    outcome["completion_index"] = slot
    return slot


def _bind_unit_expression(row, supplement, authored):
    """Resolve a unit-level expression only when its input fields identify one derived scalar."""
    target = supplement["target"].get("path")
    if (not isinstance(target, list) or len(target) != 2 or target[0] != "segments"
            or type(target[1]) is not int or target[1] < 0):
        return False

    def refs(expr, path=(), prop="value"):
        if expr["op"] == "ref":
            yield expr["value"], list(path), prop
        elif expr["op"] == "field":
            yield from refs(expr["arg"], (*expr["path"], *path), prop)
        elif expr["op"] in {"count", "present"}:
            yield from refs(expr["arg"], prop="cardinality" if expr["op"] == "count" else "presence")
        elif expr["op"] != "literal":
            for arg in expr.get("args", []):
                yield from refs(arg)
            for key in ("left", "right", "arg"):
                if key in expr:
                    yield from refs(expr[key])

    units = [authored] if _is_unit(authored) else authored.get("segments", [])
    expr = deepcopy(supplement["expression"])
    # Resolve identical copies in the authored coordinates, before empty forwarding
    # segments disappear. A redundant identity supplies no new computation.
    if target[1] < len(units) and expr["op"] == "ref":
        fields = units[target[1]].get("relations", [])
        if len(fields) == 1:
            field = fields[0]
            copy = field.get("copy_from")
            if (copy and not copy.get("path") and field.get("property", "value") == "value"
                    and not any(field.get(k) for k in ("path", "depends", "uncertain"))):
                return expr["value"] == _port(copy["input_index"])
    if target[1] >= len(row.get("segments", [])):
        return False
    actual = list(refs(expr))
    if target[1] < len(units) and units[target[1]].get("inputs") is not None:
        # A unit may take an earlier result as input 0, independent of IR port 0.
        inputs = units[target[1]]["inputs"]
        for ref, _, _ in actual:
            if ref.get("kind") != "input":
                continue
            if ref["index"] >= len(inputs):
                return False
            source = inputs[ref["index"]]
            ref.clear()
            ref.update(_port(source["name"] if isinstance(source, dict) and "name" in source else source))
    matches = []
    for i, op in enumerate(row["segments"][target[1]].get("ops", [])):
        if op.get("op") != "relate" or len(op.get("fields", [])) != 1:
            continue
        field = op["fields"][0]
        if (field.get("path") or field.get("property") != "value" or field.get("copy_from")
                or field.get("uncertain") or field.get("needs")):
            continue
        # A shared relation represents several source actions. A single
        # expression cannot choose which action it describes.
        if sum([*target, "ops", i] in paths for paths in row.get("action_bindings", {}).values()) > 1:
            continue
        expected = [(op["inputs"][ref["input_index"]], ref.get("path", []), ref["property"])
                    for ref in field["depends"]]
        if actual and all(ref in expected for ref in actual) and all(ref in actual for ref in expected):
            matches.append(op)
    if len(matches) != 1:
        return False
    op, = matches
    # A precise expression already supplies reverse transfer. Keep the
    # operation and its actual inputs, without a second overlapping contract.
    used = {ref["input_index"] for ref in op["fields"][0]["depends"]}
    del op["fields"], op["reason"]
    op.update(op="compute", dependencies=["derived" if i in used else "possible" for i in range(len(op["inputs"]))],
              expression={"expression": expr, "evidences": supplement["evidences"]})
    return True


def _explicit_missing_interfaces(record):
    """An explicitly unresolved remainder already states the disposition."""
    if not isinstance(record, dict):
        return
    for effect in record.get("effects", []):
        contract = effect.get("input_contract") or {}
        for arg in contract.get("inputs", []):
            if (arg.get("remainder") == "unresolved" and "gap" not in arg
                    and arg.get("reason") and contract.get("evidences")):
                _unresolved_argument(arg, effect["target"], contract["evidences"])
    for key in ("segments", "body", "cases"):
        for child in record.get(key, []):
            _explicit_missing_interfaces(child)


def lower_units(processing, cfg, *, cache=None, files=None, origins=None):
    """Return a fresh fragment and record-local diagnostics for corrections."""
    rows = processing.get("ir_semantics")
    if not isinstance(rows, dict) or not any(uses_units(row) for row in rows.values()):
        return processing, []
    value, errors = deepcopy(processing), []
    instructions = cfg_instructions(cfg)
    from skillflow.processing.compiler.conditions import array_results
    from skillflow.processing.compiler.projections import bind_unit_receiver
    arrays = array_results(cfg, files)
    definitions = {ir["outputs"][0]["identifier"]: ir for ir in instructions.values() if len(ir["outputs"]) == 1}
    consumed = {v["identifier"] for ir in instructions.values() for v in ir["inputs"] if v["type"] == "result"}
    completions = {}
    if cache is not None:
        locations = processing.get("locations")
        scope = {key: item.get("kind") for key, item in locations.items()
                 if isinstance(item, dict)} if isinstance(locations, dict) else {}
        if scope != cache.get("scope"):
            cache.clear()
            cache.update(scope=scope, records={})
    for owner, record in rows.items():
        if owner not in instructions or not uses_units(record):
            continue
        try:
            ir = instructions[owner]
            candidate = value["ir_semantics"][owner]
            if files:
                from skillflow.processing.compiler.source_fields import refine_member_sources
                from skillflow.processing.compiler.declared_inputs import bind_declarations
                refine_member_sources(ir, candidate, files)
                bind_declarations(ir, candidate, files, value.get("locations", {}))
            if files and _is_unit(candidate) and candidate.get("relations"):
                from skillflow.processing.compiler.expressions import (
                    bind_runtime_operands, refine_member_expressions,
                )
                bind_runtime_operands(candidate, ir, files, value.setdefault("locations", {}))
                refine_member_expressions(candidate, ir, files)
            _explicit_missing_interfaces(candidate)
            locations = value.get("locations") or {}
            slot = _one_way_completion(candidate, ir, locations, consumed)
            saved = cache["records"].get(owner) if cache is not None else None
            identity = canonical_sha256(candidate) if cache is not None else None
            if saved is not None and saved[0] == identity:
                row = deepcopy(saved[1])
            else:
                row = lower_record(candidate, ir, value, arrays=arrays)
                if cache is not None:
                    cache["records"][owner] = identity, deepcopy(row)
            if files:
                from skillflow.processing.compiler.source_fields import direct_map
                direct_map(ir, row, files)
            bind_unit_receiver(ir, row, locations, definitions, files)
            if ir["metadata"].get("protected_action"):
                from skillflow.processing.compiler.outcomes import complete_outcomes
                complete_outcomes(ir, row, locations)
            value["ir_semantics"][owner] = row
            if slot is not None:
                completions[owner] = slot
        except (ValidationError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            message = str(error)
            if isinstance(error, ValidationError):
                message = " | ".join(f"{r['loc']}: {r['msg']}" for r in error.errors(include_url=False))
            errors.extend(structural_error("computation_unit", json_pointer("ir_semantics", owner),
                "Correct this unit: " + message).diagnostics)
            # Keep the owner for coverage. Never validate or accept this
            # diagnostic-only projection as a successful unit.
            value["ir_semantics"][owner] = {"evidences": record.get("evidences") or _source(instructions[owner])}
    if isinstance(value.get("expressions"), list):
        remaining = []
        for index, supplement in enumerate(value["expressions"]):
            if origins is not None:
                origins[json_pointer("expressions", len(remaining))] = json_pointer("expressions", index)
            try:
                parsed = flat.FlatSupplement.model_validate(supplement)
            except ValidationError:
                remaining.append(supplement)
                continue
            owner = getattr(parsed.target, "instruction_id", None)
            # A standalone unit is its instruction's only authored segment.
            if _is_unit(rows.get(owner)) and supplement["target"].get("path") == []:
                supplement["target"]["path"] = ["segments", 0]
            if not (uses_units(rows.get(owner)) and owner in instructions
                    and supplement["target"].get("path", [])[:1] == ["segments"]):
                remaining.append(supplement)
            elif not _bind_unit_expression(value["ir_semantics"][owner], supplement, rows[owner]):
                errors.extend(structural_error("expression_target_capability", json_pointer("expressions", index, "target"),
                    "Choose the unit whose input paths identify exactly one derived scalar.",
                    record_id=json_pointer("expressions", index), present=True).diagnostics)
        value["expressions"] = remaining
    if completions and isinstance(value.get("processing_gaps"), list):
        def resolved(gap):
            try:
                cited = flat.FlatProcessingGap.model_validate(gap)
            except ValidationError:
                return False
            return (cited.instruction_id in completions and not cited.unmodeled and not cited.control and not cited.locations
                    and cited.outputs == [completions[cited.instruction_id]])
        value["processing_gaps"] = [gap for gap in value["processing_gaps"] if not resolved(gap)]
    return value, errors

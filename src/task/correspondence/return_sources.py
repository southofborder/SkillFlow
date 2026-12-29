"""Exact returns behind an observation. Carriage alone never establishes use."""

from collections import defaultdict

from skillflow.cfg.ir.entries import entry_roots
from skillflow.cfg.ir.references import cfg_instructions
from skillflow.cfg.instantiation.templates import template_instances
from skillflow.processing.sensitivity.entries import _operations


def _frame(row):
    return tuple(row.get("metadata", {}).get("call_path", ()))


def _normal(row):
    return row.get("metadata", {}).get("completion") != "throw"


class ReturnSources:
    """Follow only unmodified projections, within the same invocation."""

    def __init__(self, cfg, processing):
        self.instructions = cfg_instructions(cfg)
        self.specs = processing.get("ir_semantics", {})
        self.producer = {p["identifier"]: (ir, n) for ir, row in self.instructions.items()
                         for n, p in enumerate(row.get("outputs", ())) if p.get("type") == "result"}
        self.exits = {}
        public, old = {}, []
        for ir, row in self.instructions.items():
            if not _normal(row):
                continue
            meta = row.get("metadata", {})
            if row.get("opcode") == "return" and not _frame(row):
                if source := meta.get("source_instruction"):
                    public[source] = ir
            elif row.get("opcode") == "local_return" and "return_sources" not in meta:
                old.append(ir)
        for ir, row in self.instructions.items():
            if row.get("opcode") != "local_return" or not _normal(row):
                continue
            for i, ref in enumerate(row.get("metadata", {}).get("return_sources", ())):
                if ref in public:
                    self.exits[ir, i] = public[ref]
        if old and public and "entry_block_id" in cfg:
            self._archived_exits(cfg, old, set(public.values()))

    def _producer(self, ir, index):
        inputs = self.instructions[ir].get("inputs", ())
        if index < len(inputs) and inputs[index].get("type") == "result":
            return self.producer.get(inputs[index]["identifier"])

    def _binding(self, ir, slot):
        return next((x["value"] for x in self.specs.get(ir, {}).get("output_bindings", ())
                     if x["output_index"] == slot), None)

    def _archived_exits(self, cfg, old, public):
        # Before return_sources was recorded the call site, definition entry,
        # producer template, output slot and relative invocation must all agree.
        calls, returns, successors = defaultdict(set), defaultdict(set), defaultdict(list)
        for row in self.instructions.values():
            meta = row.get("metadata", {})
            if meta.get("local_call") and meta.get("source_instruction"):
                calls[_frame(row) + (meta["source_instruction"],)].add(meta["local_call"]["entry"])
        for edge in cfg["edges"]:
            successors[edge["source_block_id"]].append(edge["target_block_id"])
        for block in entry_roots(cfg):
            entry = cfg["blocks"][block].get("block_name")
            pending, seen = [block], set()
            while pending:
                key = pending.pop()
                if key not in seen:
                    seen.add(key)
                    pending.extend(successors[key])
                    returns[entry].update(r["id"] for r in cfg["blocks"][key]["instructions"]
                                          if r["id"] in public)
        templates = template_instances(cfg)

        def anchor(ir):
            root = _frame(self.instructions[ir])
            seen = set()
            while ir not in seen and len(self.instructions[ir]["inputs"]) == 1:
                seen.add(ir)
                step = self._producer(ir, 0)
                if not step:
                    return
                ir, slot = step
                row = self.instructions[ir]
                path = _frame(row)
                if path[:len(root)] != root or not _normal(row):
                    return
                if row["opcode"] != "local_return":
                    return templates.get(ir, ir), slot, path[len(root):]
                if self._binding(ir, slot) != {"kind": "input", "index": 0}:
                    return

        matches = defaultdict(list)
        for ir in old:
            entry = calls[_frame(self.instructions[ir])]
            if len(entry) == 1 and len(choices := returns[next(iter(entry))]) == 1:
                source = next(iter(choices))
                match = anchor(ir)
                if match and match == anchor(source):
                    matches[_frame(self.instructions[ir]), source].append(ir)
        for (_, source), handoffs in matches.items():
            if len(handoffs) == 1:
                self.exits[handoffs[0], 0] = source

    def _parts(self, target):
        """Yield destination prefix, original exit, selected part and later writes.

        A later write shadows only the overwritten paths. Unknown writes,
        alternate branches and derived values cannot certify a shared result.
        """
        ir = target.get("instruction_id")
        if target.get("side") != "input" or ir not in self.instructions:
            return
        pending = [(ir, {"kind": "input", "index": target["index"]}, [], [], [], frozenset())]
        while pending:
            ir, ref, before, at, excluded, seen = pending.pop()
            if not ref or any(at[:len(x)] == x for x in excluded):
                continue
            if ref["kind"] == "input":
                origin = self._producer(ir, ref["index"])
                if not origin or origin in seen:
                    continue
                ir, slot = origin
                binding = self._binding(ir, slot)
                row = self.instructions[ir]
                if row.get("opcode") == "local_return":
                    if not _normal(row):
                        continue
                    if binding and binding["kind"] == "input":
                        source = self.exits.get((ir, binding["index"]))
                        if source:
                            yield at, source, before, excluded
                pending.append((ir, binding, before, at, excluded, seen | {origin}))
            elif ref["kind"] == "local":
                ident = ir, ref["name"]
                if ident in seen:
                    continue
                seen = seen | {ident}
                matches = [(op, scope or case) for _, scope, case, op in _operations(self.specs[ir].get("segments", ()))
                           if op.get("output") == ref["name"]]
                if len(matches) != 1 or matches[0][1]:
                    continue
                op = matches[0][0]
                if op["op"] == "select_part" and op.get("on_missing") in (None, "absent"):
                    pending.append((ir, op["input"], op["path"] + before, at, excluded, seen))
                if op["op"] not in ("build", "update_fields", "exclude_parts"):
                    continue
                parts = op.get("parts", op.get("updates", ()))
                for part in parts:
                    path = part["path"]
                    if part.get("when") not in (None, {"kind": "literal", "value": True}):
                        continue
                    if path[:len(before)] == before:
                        pending.append((ir, part["value"], [], at + path[len(before):], excluded, seen))
                    elif before[:len(path)] == path:
                        pending.append((ir, part["value"], before[len(path):], at, excluded, seen))
                replaced = op.get("paths") or [item["path"] for item in parts]
                if op["op"] != "build" and not any(before[:len(p)] == p for p in replaced):
                    shadowed = [at + x[len(before):] for x in replaced if x[:len(before)] == before]
                    pending.append((ir, op["input"], before, at, excluded + shadowed, seen))

    def components(self, target):
        """Only whole, unchanged components may be treated as aliases."""
        for at, source, before, excluded in self._parts(target):
            if not any(x[:len(at)] == at for x in excluded):
                yield at, source, before

    def projections(self, target, templates, *, resolve=None):
        """Group candidate fields by actual destination subtree. Preserve provenance."""
        from skillflow.processing.contracts.ranges import overlaps
        for at, source, before, excluded in self._parts(target):
            if resolve:
                resolve(at, source)
            for goal in templates.get(source, ()):
                path = goal.get("path", [])
                if path[:len(before)] == before:
                    projected = at + path[len(before):]
                    if not any(overlaps(x, projected) for x in excluded):
                        yield at, source, dict(goal, target=target, path=projected)


def return_templates(goals):
    templates = defaultdict(list)
    for goal in goals:
        target = goal["target"]
        if (target.get("side") == "input" and target["index"] == 0 and goal.get("scope") == "definition"
                and not goal.get("expected") and goal["preserve"] != "action"):
            # Scope selects the source declaration. Instantiated goals belong to one port.
            templates[target["instruction_id"]].append({k: v for k, v in goal.items() if k != "scope"})
    return templates

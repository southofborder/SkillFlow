"""Explicit Python handler admission for source-located exceptional continuations."""
import ast, textwrap
from functools import lru_cache

from skillflow.cfg.construction.calls import _edges, source_span
from skillflow.cfg.construction.entries import _body_owner
from skillflow.common.source.python_exceptions import builtin_exception


MATCH = "matches Python handler"
BYPASS = "does not match Python handler"


@lru_cache(maxsize=64)
def _parsed(text):
    try:
        tree = ast.parse(text)
    except (ValueError, SyntaxError):
        return None, set()
    # Only resolve an unshadowed name to a Python built-in. Unresolved classes
    # and exception groups need separate source semantics.
    bound = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            bound.add(n.id)
        elif isinstance(n, ast.arg):
            bound.add(n.arg)
        elif isinstance(n, ast.alias):
            bound.add(n.asname or n.name.split(".")[0])
        elif isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            bound.add(n.name)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            bound.add(n.name)
        elif isinstance(n, ast.Name) and n.id in {"exec", "globals", "locals", "__builtins__"}:
            bound.add("*")
    return tree, bound


@lru_cache(maxsize=64)
def _handlers(text):
    tree, bound = _parsed(text)
    if tree is None:
        return {}
    result = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            continue
        for handler in node.handlers:
            if handler.type is None:
                continue
            types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
            exact = (type(node) is ast.Try and len(node.handlers) == 1 and not node.finalbody and types
                     and "*" not in bound and all(isinstance(t, ast.Name) and t.id not in bound
                                                  and builtin_exception(t.id) for t in types))
            names = list(dict.fromkeys(t.id for t in types)) if exact else []
            result[handler.lineno] = (names, handler, node.body)
    return result


# These built-ins construct their own exact type with zero or literal positional
# arguments. In particular OSError can construct a different concrete subclass
# and specialized constructors can raise TypeError before the raise executes.
_SIMPLE_RAISES = frozenset({"Exception", "BaseException", "ValueError", "TypeError", "RuntimeError",
                            "KeyboardInterrupt", "SystemExit", "GeneratorExit", "IndexError", "KeyError",
                            "LookupError", "ZeroDivisionError", "ArithmeticError", "AssertionError"})


def qualify_raised_classes(candidate, files):
    for block in candidate["blocks"]:
        for ir in block["instructions"][:-1]:
            meta = ir["metadata"]
            span = meta.get("source_span")
            if not span or not span["file"].endswith(".py") or len(meta.get("source_actions", [])) != 1:
                continue
            raw = meta["script_content"]
            if not raw.lstrip().startswith("raise"):
                continue
            try:
                statements = ast.parse(textwrap.dedent(raw)).body
            except SyntaxError:
                continue
            if len(statements) != 1 or not isinstance(statements[0], ast.Raise) or statements[0].cause:
                continue
            exc = statements[0].exc
            if isinstance(exc, ast.Call) and not exc.keywords and all(isinstance(a, ast.Constant) for a in exc.args):
                exc = exc.func
            tree, bound = _parsed(files[span["file"]])
            if (tree is not None and isinstance(exc, ast.Name) and exc.id in _SIMPLE_RAISES
                    and exc.id not in bound and "*" not in bound
                    and any(isinstance(n, ast.Raise) and n.lineno == span["start_line"]
                            and n.end_lineno == span["end_line"] for n in ast.walk(tree))):
                meta["python_raised_class"] = exc.id


def _handler(span, files):
    if not span or not span["file"].endswith(".py") or span["start_line"] != span["end_line"]:
        return None
    return _handlers(files.get(span["file"], "")).get(span["start_line"])


def _incoming(blocks, target):
    return [b for b in blocks.values() if target in _edges(b)]


def complete_python_routes(facts, files):
    """Lower a simple typed except before checking a local caller's exits.

    An ordered graph describes the handler body. The Python clause supplies
    the type test and its unmatched exception, even when the body is pass.
    """
    from skillflow.cfg.construction.exceptions import _name
    from skillflow.cfg.construction.calls import _text
    blocks = {b["ref"]: b for b in facts["blocks"]}
    groups = {}
    for block in blocks.values():
        end = block["exit"]
        pos = source_span(end)
        if not pos or not pos["file"].endswith(".py"):
            continue
        if end["kind"] == "return" and not end["values"] and _text(pos, files).split("#")[0].strip() == "return":
            end["values"] = [{"literal": None}]
        if end["kind"] != "outcome_dispatch" or end["on_throw"] not in blocks:
            continue
        body = blocks[end["on_throw"]]
        site = source_span((body["operations"] or [body["exit"]])[0])
        if not site or site["file"] != pos["file"]:
            continue
        handlers = _handlers(files.get(pos["file"], ""))
        for line, (classes, handler, suite) in handlers.items():
            if (not classes or not any(s.lineno <= pos["start_line"] <= pos["end_line"] <= s.end_lineno for s in suite)
                    or not handler.lineno <= site["start_line"] <= handler.end_lineno):
                continue
            if body["exit"]["kind"] == "branch" and source_span(body["exit"]) == site and site["start_line"] == line:
                continue  # An explicit match is checked by split_handler_admission.
            tree, _ = _parsed(files[pos["file"]])
            if any(isinstance(t, ast.Try) and t.lineno < suite[0].lineno and handler.end_lineno <= t.end_lineno
                   and handler not in t.handlers for t in ast.walk(tree)):
                continue  # The enclosing continuation is not a direct exit.
            groups.setdefault((body["ref"], pos["file"], line), []).append(block)
    names = {name for b in blocks.values() for op in b["operations"] for name in op["outputs"]}
    for (target, file, line), incoming in groups.items():
        body = blocks[target]
        span = dict(file=file, start_line=line, end_line=line)
        first = body["operations"][0] if body["operations"] else None
        merge = first and first.get("metadata", {}).get("transfer_predecessors")
        if merge and (len(first["outputs"]) != 1 or not _throw_inputs(incoming, target, first["inputs"])):
            continue
        if merge and {pred["operations"][-1].get("metadata", {}).get("throw_output") for pred in incoming} != {
                v["result"] for v in first["inputs"]}:
            continue
        ports = []
        for pred in incoming:
            op = pred["operations"][-1]
            port = op.setdefault("metadata", {}).get("throw_output")
            if not port:
                port = _name(names, pred["ref"] + ".raised")
                names.add(port)
                op["metadata"]["throw_output"] = port
                op["outputs"].append(port)
            ports.append({"result": port})
        if merge:
            bind = body["operations"].pop(0)
            thrown, = bind["outputs"]
        else:
            thrown = _name(names, target + ".incoming")
            names.add(thrown)
            bind = dict(ref="incoming_exception", inputs=ports, outputs=[thrown],
                        metadata={"transfer_predecessors": [p["ref"] for p in incoming]})
        bind.update(opcode="python_handler_merge", role="value", source=span)
        gate = _name(blocks, target + ".exception_match")
        bypass = _name(blocks, target + ".unmatched")
        for pred in incoming:
            pred["exit"]["on_throw"] = gate
        blocks[gate] = dict(ref=gate, source_kind="normal", operations=[bind], exit=dict(
            kind="branch", source=span, conditions=[{"result": thrown}],
            arms=[dict(target=target, condition=MATCH), dict(target=bypass, condition=BYPASS)]))
        blocks[bypass] = dict(ref=bypass, source_kind="normal", operations=[], exit=dict(
            kind="return", source=span, values=[{"result": thrown}],
            metadata=dict(completion="throw", disposition="propagate")))
    facts["blocks"] = list(blocks.values())


def _throw_inputs(rows, target, inputs):
    """Require a unique result of the typed failing producer for each predecessor."""
    values = []
    for block in rows:
        end = block["exit"]
        if end["kind"] != "outcome_dispatch" or end["on_throw"] != target:
            return None
        producer = next((op for op in block["operations"] if op["ref"] == end["producer"]), None)
        matches = [v for v in inputs if producer and v.get("result") in producer["outputs"]]
        if len(matches) != 1:
            return None
        values.extend(matches)
    return values if values and len(values) == len(inputs) and len({v["result"] for v in values}) == len(values) else None


def _protected(pred, blocks, span, body, files):
    """Check this activation enters through the protected suite or a local call in it."""
    caller = _body_owner(span, files)
    callee = _body_owner(source_span(pred["exit"]), files)
    todo, seen = [pred], set()
    reached = False
    while todo:
        block = todo.pop()
        if block["ref"] in seen:
            continue
        seen.add(block["ref"])
        site = source_span(block["exit"])
        if not site or site["file"] != span["file"]:
            return False
        owner = _body_owner(site, files)
        if owner == caller:
            suites = [s for s in body if s.lineno <= site["start_line"] <= site["end_line"] <= s.end_lineno]
            if not suites:
                return False
            if callee != caller and not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                    and n.func.id == callee.name and site["start_line"] <= n.lineno <= n.end_lineno <= site["end_line"]
                    for suite in suites for n in ast.walk(suite)):
                return False
            reached = True
        else:
            parents = _incoming(blocks, block["ref"])
            if callee is None or owner != callee or not parents:
                return False
            todo.extend(parents)
    return reached


def _direct_escape(block, value, span, files):
    end = block["exit"]
    site = source_span(end)
    return (not block["operations"] and end["kind"] == "return" and end["values"] == [{"result": value}]
            and site and site["file"] == span["file"] and _body_owner(site, files) == _body_owner(span, files)
            and end.get("metadata", {}).get("disposition") in {"raise", "throw", "propagate"})


def _handler_body(block, value, span, handler, files):
    """A concrete entry in this handler may bind e together with formatting/delivery, or only perform effects."""
    rows = [*block["operations"], block["exit"]]
    places = [source_span(row) for row in rows]
    if not all(p and p["file"] == span["file"] and handler.lineno <= p["start_line"] <= p["end_line"] <= handler.end_lineno
               and _body_owner(p, files) == _body_owner(span, files) for p in places):
        return False
    if not any(p["end_line"] >= handler.body[0].lineno for p in places):
        return False
    uses_name = handler.name and any(isinstance(n, ast.Name) and n.id == handler.name and isinstance(n.ctx, ast.Load)
                                    for stmt in handler.body for n in ast.walk(stmt))
    return (not uses_name or any({"result": value} in row.get("inputs", row.get("values", [])) for row in rows))


def _explicit_admission(block, blocks, incoming, values, span, classes, handler, files):
    bind, end = block["operations"][0], block["exit"]
    if len(block["operations"]) != 1 or source_span(end) != span:
        return ("exit",), "The handler match must follow just its exception merge at the cited except clause."
    value, = bind["outputs"]
    bindings = bind.get("metadata", {}).get("predecessor_bindings")
    if bindings is not None:
        expected = {b["ref"]: v["result"] for b, v in zip(incoming, values)}
        if bindings != expected and bindings != {pred: {value: v} for pred, v in expected.items()}:
            return ("operations", 0, "metadata"), "Each predecessor must bind this merge to its own thrown output."
    if (bind.get("role", bind["opcode"]) != "value" or bind.get("source_actions")
            and any(a.get("role", a["kind"]) != "value" for a in bind["source_actions"])):
        return ("operations", 0), "Handler admission cannot move other actions into the incoming exception merge."
    conditions = end["conditions"]
    kind = end.get("metadata", {}).get("predicate")
    types = [{"external_resource": "builtins." + name} for name in classes]
    if (kind not in (None, "exception_type_matches") or conditions[:1] != [{"result": value}]
            or conditions[1:] != types and not (kind == "exception_type_matches" and len(conditions) == 1)):
        return ("exit",), "Use the merged thrown object and its source-resolved Python handler type in the exception match."
    arms = end["arms"]
    if (len(arms) != 2 or any(a["target"] not in blocks for a in arms) or arms[0]["target"] == arms[1]["target"]
            or not _handler_body(blocks[arms[0]["target"]], value, span, handler, files)):
        return ("exit",), "The matching successor must enter this source handler and the other successor must propagate."
    outer = blocks[arms[1]["target"]]
    if not _direct_escape(outer, value, span, files):
        return ("exit",), "The nonmatching successor must propagate this same exception to the caller."
    # Class identity is a control specification from the physical clause, not
    # another Data input. Canonicalize the actual predicate and keep both targets.
    bind.update(opcode="python_handler_merge", role="value")
    end["conditions"] = [{"result": value}]
    end.setdefault("metadata", {})["predicate"] = "exception_type_matches"
    arms[0]["condition"], arms[1]["condition"] = MATCH, BYPASS
    return None


def split_handler_admission(facts, files):
    """Split only a physical handler with proved exceptional predecessors and outer continuation."""
    blocks = {block["ref"]: block for block in facts["blocks"]}
    outputs = {name for b in blocks.values() for op in b["operations"] for name in op["outputs"]}
    for target, block in list(blocks.items()):
        if not block["operations"]:
            continue
        bind = block["operations"][0]
        span = source_span(bind)
        found = _handler(span, files)
        if not found or len(bind["outputs"]) != 1 or bind["opcode"] == "python_handler_merge":
            continue
        incoming = _incoming(blocks, target)
        if not any(p["exit"].get("on_throw") == target for p in incoming):
            continue
        values = _throw_inputs(incoming, target, bind["inputs"])
        if not values:
            yield target, ("operations", 0, "inputs"), "Handler entry must receive the actual thrown output from each protected predecessor."
            continue
        classes, handler, body = found
        if not classes:
            yield target, ("exit",), "Handler type resolution, ordered clauses, or cleanup requires an explicit source-backed route."
            continue
        if not all(_protected(p, blocks, span, body, files) for p in incoming):
            yield target, ("exit",), "The protected try suite cannot catch an exception from outside its activation."
            continue
        if block["exit"]["kind"] == "branch" and source_span(block["exit"]) == span:
            issue = _explicit_admission(block, blocks, incoming, values, span, classes, handler, files)
            if issue:
                yield target, *issue
            continue
        # A failure inside this handler already escapes to its enclosing continuation.
        # Follow only this actual handler body, never a same-line copy in another invocation.
        pending, seen, escapes = [target], set(), set()
        while pending:
            ref = pending.pop()
            if ref in seen or ref not in blocks:
                continue
            seen.add(ref)
            end = blocks[ref]["exit"]
            pos = source_span(end)
            if not pos or pos["file"] != span["file"] or not handler.lineno <= pos["start_line"] <= pos["end_line"] <= handler.end_lineno:
                continue
            if end["kind"] == "outcome_dispatch":
                escapes.add(end["on_throw"])
                pending.append(end["on_return"])
            elif end["kind"] == "jump":
                pending.append(end["target"])
        outer = blocks.get(next(iter(escapes))) if len(escapes) == 1 else None
        merge = outer["operations"][0] if outer and len(outer["operations"]) == 1 else None
        if (not merge or len(merge["outputs"]) != 1 or outer["exit"]["kind"] != "return"
                or outer["exit"]["values"] != [{"result": merge["outputs"][0]}]
                or not _throw_inputs(_incoming(blocks, outer["ref"]), outer["ref"], merge["inputs"])):
            yield target, ("exit",), "Add a source-backed match decision and carry its nonmatching value to the enclosing exceptional continuation."
            continue
        gate = target + ".exception_match"
        thrown = bind["outputs"][0] + ".incoming"
        if gate in blocks or thrown in outputs:
            yield target, ("operations", 0, "outputs"), "Handler admission needs distinct block and exception result references."
            continue
        if any(op.get("metadata", {}).get("predecessor_bindings") for op in (bind, merge)):
            yield target, ("operations", 0, "metadata"), "Update the explicit predecessor rows for the matched and unmatched routes."
            continue
        facts["blocks"].append({"ref": gate, "source_kind": "normal", "operations": [{
            "ref": "incoming_exception", "opcode": "python_handler_merge", "role": "value",
            "inputs": bind["inputs"], "outputs": [thrown], "source": span}],
            "exit": {"kind": "branch", "source": span, "conditions": [{"result": thrown}],
                     "arms": [{"target": target, "condition": MATCH}, {"target": outer["ref"], "condition": BYPASS}]}})
        for pred in incoming:
            pred["exit"]["on_throw"] = gate
        bind["inputs"] = [{"result": thrown}]
        merge["inputs"].append({"result": thrown})
        outputs.add(thrown)

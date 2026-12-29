"""Source-backed call arguments, returned values and local response projections."""
import ast, posixpath, re
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache

from skillflow.cfg.construction.entries import _body_owner as _entry_owner
from skillflow.common.source.javascript import _ID
from skillflow.common.source.signatures import (
    _EXTENSIONS, _JS_NONCODE, _TS_EXTENSIONS, _masked_js, _signatures as _entry_signatures,
    _source_span,
)


CALL_RULES = (
    "Define each statically identified local function once. Mark only its entry with "
    "function={source:<declaration span>, public:<independently callable>}. For parameters start with "
    "one context receive in declaration order, one output per formal (optional keys end in ?). "
    "No formals means no receive. Each independent entry needs reachable inputs. Inline pure constants "
    "where identity is irrelevant and read shared state at its use.\n"
    "In function.requirements give each required formal (path=[]) and each required member its own row "
    'with zero-based index, path, property presence or shape, known type and package source. For two '
    'parameters of the same record type, repeat paths such as ["id"] at both indexes. A type string '
    "alone supplies no member paths. Signature constraints alone never require the original value.\n"
    "A TypeScript position x: T | undefined requires an argument slot. Only x?: T or a default "
    "allows trailing omission. Keep explicit undefined in its original slot. A declared default "
    "applies to omission and undefined, never to null or false. The program applies literal JS/TS "
    "parameter defaults at public entries and calls. Use the formal directly. Keep computed or effectful "
    "initializers on their real missing-argument path. For a separate JavaScript value "
    "operation producing only undefined, use no inputs, one output and metadata.value_kind=undefined. "
    "A string containing the word undefined is ordinary text.\n"
    "Use a separate call with local_entry=<entry block ref> and only supplied arguments in order. "
    "Build objects first. Split nested calls in evaluation order and connect results to their consumers. "
    "Keep defaults and destructuring in declaration order. Evaluate defaults only on their actual path. "
    "The program connects the body. Do not inline, repeat effects or add caller selectors. "
    "Keep return and throw exits separate. For propagation set metadata.completion=throw. "
    "When a handler reads the error, list the error name in the producer's outputs, bind it on the "
    "throw path and carry the actual exception value through each intervening exit.\n"
    "Use outcome_dispatch at a constructor, factory or external call when its failure can reach a "
    "handler or bypass a visible update. Put the update on success only. A later failed call retains "
    "earlier writes. Mark metadata.constructed_object=true for a factory known to return an object.\n"
    "At a join with multiple predecessors, merge alternative versions before a call or return. Use "
    "one value operation per merged result with metadata.transfer_predecessors listing the incoming "
    "block refs in input order. For a loop merge the seed and back-edge value at the header, test "
    "the iterable, select the member and update from the current version. Return that one version "
    "even on zero iterations. An update cannot read its own output.\n"
    "For an external method on a specific handle, include the handle in inputs and set metadata.receiver "
    "to its result name and metadata.argument_indices to the ordered argument input indexes. "
    "Keep object and array literal structure including element keys. Branch alternatives for one "
    "argument occupy one slot. Keep the raw response of a protected call on its normal port. "
    "Project a destructured member once in the normal successor. Leave dynamic targets to local processing."
)

PROJECTION = "call_result_projection"
RAW_RESPONSE = "raw_call_response"
ARGUMENTS = "inlined_call_arguments"

_TYPE_PARAM = rf"{_ID}(?:\s*=\s*{_ID})?"
_TS_FUNCTION = re.compile(
    rf"^[ \t]*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+{_ID}\s*"
    rf"(?P<types><\s*{_TYPE_PARAM}(?:\s*,\s*{_TYPE_PARAM})*\s*>)\s*(?=\()", re.MULTILINE,
)
_JS_ASSIGN = re.compile(
    rf"(?:const|let|var)\s+(?P<pattern>\[[\s\w$,]*\]|\{{\s*{_ID}(?:\s*:\s*{_ID})?\s*\}})"
    rf"\s*=\s*(?:await\s+)?(?:(?P<receiver>{_ID})\s*\.\s*)?(?P<callee>{_ID})\s*\((?P<args>[^()]*)\)\s*;?"
)
_JS_INVOKE = re.compile(
    rf"(?:(?:return\s+)|(?:(?:(?:const|let|var)\s+)?(?P<variable>{_ID}(?:\.{_ID})*)\s*=\s*))?"
    rf"(?:await\s+)?(?P<callee>{_ID})\s*\((?P<args>[^()]*)\)\s*;?"
)
_TS_TYPE_ARGS = re.compile(rf"(?<=[\w$])<\s*{_ID}(?:\s*,\s*{_ID})*\s*>(?=\s*\()")
_JS_RESULT = re.compile(rf"return\s+(?P<variable>{_ID})(?:\s+as\s+{_ID})?\s*;?")


@lru_cache(maxsize=64)
def _runtime_declarations(file, text):
    """Erase simple TS type parameters only for local binding, preserving source offsets."""
    if not file.endswith((".ts", ".tsx", ".mts", ".cts")) or "<" not in text:
        return text
    masked = _JS_NONCODE.sub(_masked_js, text)
    parts, start = [], 0
    for match in _TS_FUNCTION.finditer(masked):
        left, right = match.span("types")
        parts.extend((text[start:left], re.sub(r"[^\n]", " ", text[left:right])))
        start = right
    return "".join([*parts, text[start:]]) if parts else text


def _signatures(file, text, files=None):
    if files is not None and file.endswith(_TS_EXTENSIONS):
        from skillflow.common.source.typescript import signature, source_facts
        typed = source_facts(files)["functions"]
        if typed:
            return tuple(signature(f) for f in typed if f["source"]["file"] == file)
    # Archived CFG readers and hosts without Node retain the lexical fallback.
    return _entry_signatures(file, _runtime_declarations(file, text))


def _body_owner(span, files):
    if not _source_span(span, files):
        return None
    file = span["file"]
    return _entry_owner(span, {file: _runtime_declarations(file, files[file])})


@dataclass(frozen=True)
class Call:
    callee: str
    receiver: str | None
    args: tuple[str, ...]
    path: tuple = ()
    assigned: str | None = None
    tail: bool = False


def source_span(row):
    return row.get("source") or row.get("metadata", {}).get("source_span")


def undefined_constant(row):
    """An explicit undefined branch result has no operand or runtime computation."""
    return (row.get("opcode") == "value" and not row["inputs"] and len(row["outputs"]) == 1
            and row.get("metadata", {}).get("value_kind") == "undefined"
            and (source_span(row) or {}).get("file", "").endswith(_EXTENSIONS))


def _text(span, files):
    if not _source_span(span, files):
        return ""
    return "\n".join(files[span["file"]].splitlines()[span["start_line"] - 1 : span["end_line"]]).strip()


def _arguments(raw):
    level, begin, args = [], 0, []
    for i, c in enumerate(_JS_NONCODE.sub(_masked_js, raw)):
        if c in "[{":
            level.append("]" if c == "[" else "}")
        elif c in "]}":
            if not level or level.pop() != c:
                return None
        elif c == "," and not level:
            args.append(raw[begin:i].strip())
            begin = i + 1
    if level:
        return None
    return tuple(args + ([raw[begin:].strip()] if raw[begin:].strip() else []))


def source_call(span, files):
    """Recognize one complete statement; additional calls and computed callees need source review."""
    return _parse_call(span, _text(span, files))


def _parse_call(span, raw):
    if not raw:
        return None
    if span["file"].endswith(_EXTENSIONS):
        text = _JS_NONCODE.sub(_masked_js, raw).rstrip()
        if span["file"].endswith((".ts", ".tsx", ".mts", ".cts")):
            # A type argument belongs to the signature, never to the argument packet.
            text = _TS_TYPE_ARGS.sub(lambda m: " " * len(m[0]), text)
        m = _JS_ASSIGN.fullmatch(text)
        if m:
            target = m["pattern"]
            if target.startswith("["):
                names = [(i, val.strip()) for i, val in enumerate(target[1:-1].split(",")) if val.strip()]
                if len(names) != 1 or not re.fullmatch(_ID, names[0][1]):
                    return None
                member, name = names[0]
            else:
                parts = target[1:-1].split(":")
                member, name = parts[0].strip(), parts[-1].strip()
            args = _arguments(raw[slice(*m.span("args"))])
            return None if args is None else Call(m["callee"], m["receiver"], args, (member,), name)
        m = _JS_INVOKE.fullmatch(text)
        if m:
            args = _arguments(raw[slice(*m.span("args"))])
            if args is not None:
                return Call(m["callee"], None, args, assigned=m["variable"], tail=text.startswith("return"))
    elif span["file"].endswith(".py"):
        import textwrap

        try:
            tree = ast.parse(textwrap.dedent(raw))
        except SyntaxError:
            return None
        if len(tree.body) != 1:
            return None
        statement = tree.body[0]
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
        elif isinstance(statement, ast.Return):
            target = None
        else:
            return None
        call = statement.value
        if isinstance(call, ast.Await):
            call = call.value
        if (
            not isinstance(call, ast.Call)
            or call.keywords
            or any(isinstance(a, (ast.Call, ast.Starred)) for arg in call.args for a in ast.walk(arg))
        ):
            return None
        if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
            receiver, name = call.func.value.id, call.func.attr
        elif isinstance(call.func, ast.Name):
            receiver, name = None, call.func.id
        else:
            return None
        args = tuple(ast.unparse(a) for a in call.args)
        if (
            isinstance(target, (ast.Tuple, ast.List))
            and len(target.elts) == 1
            and isinstance(target.elts[0], ast.Name)
        ):
            return Call(name, receiver, args, (0,), target.elts[0].id)
        if target is None or isinstance(target, ast.Name):
            return Call(name, receiver, args, assigned=target.id if target else None, tail=target is None)
    return None


def _role(action):
    return action.get("role") or action["kind"]


def _set_role(action, kind, role="value"):
    action.update(kind=kind, role=role)


def _actions(op):
    return op.get("source_actions") or op.get("metadata", {}).get("source_actions") or []


def _edges(block):
    exit = block["exit"]
    if exit["kind"] == "outcome_dispatch":
        return [exit["on_return"], exit["on_throw"]]
    return [exit["target"]] if exit["kind"] == "jump" else [arm["target"] for arm in exit.get("arms", [])]


def _result(value):
    return value.get("result")


def _signature(span, files, name):
    if not _source_span(span, files):
        return None
    sites = [
        s
        for s in _signatures(span["file"], files[span["file"]])
        if s.name == name and span["start_line"] <= s.first <= span["end_line"]
    ]
    return sites[0] if len(sites) == 1 else None


def _entry(blocks, start, file, call, files):
    """Follow only unconditional bridges to a physically identified executable callee entry."""
    seen = set()
    while start in blocks and start not in seen:
        seen.add(start)
        b = blocks[start]
        if b["operations"]:
            op = b["operations"][0]
            span = source_span(op)
            if span and span["file"] == file and (site := _signature(span, files, call.callee)):
                return b, op, site, seen
            return None
        if b["exit"]["kind"] != "jump":
            return None
        start = b["exit"]["target"]


def _resolved_lexically(span, target, files, *, imported_as=None):
    """A matching declaration is not the target of a shadowed or reassigned callable."""
    file = span["file"]
    text = files[file]
    declarations = _signatures(file, text)
    binding = imported_as or target.name
    if sum(s.name == binding for s in declarations) != (0 if imported_as else 1):
        return False
    enclosing = [s for s in declarations if s.body_end and s.first <= span["start_line"] <= s.body_end]
    if any(p == binding for s in enclosing for p, _ in s.parameters):
        return False
    # A declaration nested in a sibling scope is not visible at this call.
    if not imported_as and any(
        s != target and s.body_end and s.first <= target.first <= s.body_end and s not in enclosing
        for s in declarations
    ):
        return False
    # Bindings inside unrelated functions cannot shadow this invocation.
    excluded = {
        line
        for s in declarations
        if s.body_end and s not in enclosing
        for line in range(s.first, s.body_end + 1)
    }
    if target.file.endswith(".py"):
        try:
            nodes = (n for n in ast.walk(ast.parse(text)) if getattr(n, "lineno", 0) not in excluded)
            return not any(
                (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id == target.name)
                or (isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) == target.name)
                or (isinstance(n, ast.ExceptHandler) and n.name == target.name)
                for n in nodes
            )
        except SyntaxError:
            return False
    masked = _JS_NONCODE.sub(_masked_js, text)
    visible = "\n".join(line for i, line in enumerate(masked.splitlines(), 1) if i not in excluded)
    name = re.escape(binding)
    assignment = rf"(?<![.$\w]){name}(?![\w$])\s*(?:[+*/%-]|\?\?|&&|\|\|)?=(?!=|>)"
    declarator = (
        rf"(?:\b(?:let|const|var|class)\s+(?:{name}\b|[{{\[][^;=]*\b{name}\b)|\bcatch\s*\(\s*{name}\b)"
    )
    arrow = rf"(?:\([^()]*\b{name}\b[^()]*\)|\b{name}\b)\s*=>"
    return not any(re.search(pattern, visible) for pattern in (assignment, declarator, arrow))


_NAMED_MODULE = re.compile(r"""(?m)^[ \t]*(import|export)\s*\{([^{}]*)\}\s*from\s*(['"])(\.[^'"]+)\3""")


def _named_binding(file, text, name, keyword, files):
    masked = _JS_NONCODE.sub(_masked_js, text)
    matches = []
    for match in _NAMED_MODULE.finditer(text):
        if match[1] != keyword or not masked[match.start():match.end()].lstrip().startswith(keyword):
            continue
        for item in match[2].split(","):
            parts = re.split(r"\s+as\s+", item.strip())
            if len(parts) in {1, 2} and parts[-1] == name:
                matches.append((parts[0], match[4]))
    if len(matches) != 1:
        return None
    symbol, relative = matches[0]
    target = _module_path(file, relative, files)
    return (symbol, target) if target else None


def _module_path(file, relative, files):
    """Resolve a package-relative import only when it names one supplied file."""
    path = posixpath.normpath(posixpath.join(posixpath.dirname(file), relative))
    stem, ext = posixpath.splitext(path)
    choices = [path] if path in files else (
        [stem + ".ts", stem + ".tsx"] if ext == ".js" else
        [base + suffix for base in (path, path + "/index") for suffix in _EXTENSIONS] if not ext else [])
    paths = [p for p in choices if p in files]
    return paths[0] if len(paths) == 1 else None


def summary_target(span, files):
    """A documented call can use only imports in that same executable example."""
    file = span["file"]
    if not file.endswith((".md", ".mdx")):
        return local_target(span, files)
    lines = files[file].splitlines()
    opening = None
    for number, line in enumerate(lines, 1):
        if not opening:
            opening = re.fullmatch(r" {0,3}(`{3,}|~{3,})\s*(\w*)\s*", line)
            if opening:
                start = number
        elif line.strip() == opening[1]:
            if start < span["start_line"] <= span["end_line"] < number:
                language = opening[2].lower()
                if language not in {"ts", "typescript", "js", "javascript"}:
                    return None
                script = file + (".ts" if language in {"ts", "typescript"} else ".js")
                body = "\n" * start + "\n".join(lines[start:number-1])
                return local_target({**span, "file": script}, {**files, script: body})
            opening = None
    return None


def local_target(span, files):
    """Resolve a simple call in an archived graph or non-TS source.

    Ordered TS instructions use the compiler's per-call references. A legacy
    line span cannot disambiguate nested calls and projections on its own.
    """
    call = source_call(span, files)
    if not call or call.receiver:
        return None
    file = span["file"]
    text = files[file]
    here = [s for s in _signatures(file, text) if s.name == call.callee]
    if here:
        return here[0] if len(here) == 1 and _resolved_lexically(span, here[0], files) else None
    if not file.endswith(_EXTENSIONS):
        return None
    binding = _named_binding(file, text, call.callee, "import", files)
    seen = set()
    while binding and binding not in seen:
        seen.add(binding)
        name, target = binding
        sites = [s for s in _signatures(target, files[target]) if s.name == name]
        if sites:
            break
        binding = _named_binding(target, files[target], name, "export", files)
    else:
        return None
    if len(sites) != 1:
        return None
    site = sites[0]
    line = files[target].splitlines()[site.first - 1]
    if (re.match(r"\s*export\s+(?:async\s+)?function\s+", line)
            and _resolved_lexically(site.source, site, files)
            and _resolved_lexically(span, site, files, imported_as=call.callee)):
        return site
    return None


def inline_calls(facts, files):
    blocks = {b["ref"]: b for b in facts["blocks"]}
    for b in blocks.values():
        if b["exit"]["kind"] != "jump" or not b["operations"]:
            continue
        op = b["operations"][-1]
        if op["opcode"] == "local_arguments":
            # The program already replaced the parameter receive with this
            # transfer. A following destructure is a use, not another formal.
            continue
        span = source_span(op)
        call = source_call(span, files)
        if not call or call.path or call.receiver or not (_role_for_op(op) in {"call", "value"}):
            continue
        target = local_target(span, files)
        if not target:
            continue
        matched = _entry(blocks, b["exit"]["target"], target.file, Call(target.name, None, ()), files)
        if matched:
            entry, formal, site, bridges = matched
            if site == target:
                yield b, op, call, entry, formal, site, bridges


def _role_for_op(op):
    return op.get("role") or op["opcode"]


def projection_inputs(inputs, path, *, extended=False):
    """A selector literal identifies a key. It is not a second response."""
    if not inputs:
        return False
    extra = inputs[1:]
    if not extra:
        return True
    if not all("literal" in p or p.get("type") == "literal" for p in extra):
        return False
    # A longer source expression can include literal defaults. Its actual
    # paths are checked on the field rule, never generated from the defaults.
    keys = [p.get("literal", p.get("literal_value")) for p in extra]
    return extended or (len(keys) == len(path) and all(
        type(a) is type(b) and a == b for a, b in zip(keys, path)))


def _projection_successor(block, index, blocks, uses, call, files):
    """A named raw response followed by a same-statement value read is already split."""
    invoke = block["operations"][index]
    end = block["exit"]
    protected = end["kind"] == "outcome_dispatch" and end.get("producer") == invoke["ref"]
    if not protected and len(invoke["outputs"]) != 1:
        return None
    rest = block["operations"][index + 1:]
    if not rest:
        target = end.get("target") or end.get("on_return")
        rest = blocks.get(target, {}).get("operations", [])
    if not rest:
        return None
    row = rest[0]
    # A protected call can have separate normal, exception and completion
    # ports. The actual normal consumer identifies which one carries data.
    span, child = source_span(invoke), source_span(row)
    extended = bool(child and child["end_line"] > span["end_line"])
    if not projection_inputs(row["inputs"], call.path, extended=extended):
        return None
    arg = _result(row["inputs"][0])
    if (_role_for_op(row) != "value" or len(_actions(row)) > 1 or len(row["outputs"]) != 1
            or arg not in invoke["outputs"] or arg == invoke.get("metadata", {}).get("throw_output")):
        return None
    if child == span:
        return row
    # The producer identifies the complete destructuring statement. A second
    # action may cite just its assignment head, or extend it into a computation
    # on that binding. Overlap alone does not establish a split invocation.
    if (not child or child["file"] != span["file"] or child["start_line"] != span["start_line"]
            or uses[arg] != 1
            or any(_role(a) != "value" or not (a["source"] == child or
                   a["kind"] == PROJECTION and a["source"] == span) for a in _actions(row))):
        return None
    if child["end_line"] > span["end_line"]:
        tail = _text({**child, "start_line": span["end_line"] + 1}, files)
        if (not call.assigned or not child["file"].endswith(_EXTENSIONS) or
                not re.search(rf"(?<![\w$.]){re.escape(call.assigned)}(?![\w$])",
                              _JS_NONCODE.sub(_masked_js, tail))):
            return None
    return row


def bind_source_calls(raw, files):
    blocks = {b["ref"]: b for b in raw["blocks"]}
    uses = Counter(v["result"] for b in raw["blocks"] for op in [*b["operations"], b["exit"]]
                   for key in ("inputs", "conditions", "values") for v in op.get(key, []) if "result" in v)
    for b in raw["blocks"]:
        for index, op in enumerate(b["operations"]):
            if not op.get("source") or op.get("local_entry"):
                continue  # Reconstruct an archived selected CFG byte-for-byte.
            span = op["source"]
            call = source_call(span, files)
            if not call or not call.path:
                continue
            actions = op.get("source_actions", [])
            roles = [_role(a) for a in actions]
            if not all(a["source"] == span for a in actions):
                continue
            if not actions and _role_for_op(op) in {"receive", "call"}:
                actions = [{"ref": op["ref"], "kind": "call", "source": deepcopy(span)}]
                op["source_actions"] = actions
                roles = ["call"]
            projection = _projection_successor(b, index, blocks, uses, call, files)
            if projection and roles in (["call"], ["receive"], ["call", "value"]):
                _set_role(actions[0], RAW_RESPONSE, "call")
                op["source_actions"] = actions[:1]
                projection["source_actions"] = [{"ref": projection["ref"], "kind": PROJECTION,
                                                 "role": "value", "source": deepcopy(span)}]
            elif len(actions) == 1 and roles[0] in {"call", "receive"}:
                _set_role(actions[0], "call", "call")
                actions.append(
                    {
                        "ref": actions[0]["ref"] + ".projection",
                        "kind": PROJECTION,
                        "role": "value",
                        "source": deepcopy(span),
                    }
                )
            elif roles and len(actions) == 2 and roles[0] == "call" and roles[1] in {"receive", "value"}:
                _set_role(actions[1], PROJECTION)
            else:
                continue
            if op["opcode"] == "receive" or op.get("role") == "receive":
                op.update(opcode="call", role="call")
    for _, op, _, _, _, _, _ in inline_calls(raw, files):
        if not op.get("source") or len(_actions(op)) > 1:
            continue
        actions = op.setdefault("source_actions", [])
        if not actions:
            actions.append({"ref": op["ref"], "kind": "call", "source": deepcopy(op["source"])})
        _set_role(actions[0], ARGUMENTS)
        op.update(opcode="value", role="value")

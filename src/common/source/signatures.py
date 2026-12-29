"""Source declarations and lexical spans shared by extraction and compilation."""
from __future__ import annotations

import ast, re
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class Signature:
    file: str
    first: int
    last: int
    name: str
    parameters: tuple[tuple[str, bool], ...]
    variadic: bool = False
    body_end: int | None = None
    parameter_types: tuple[str | None, ...] = ()

    @property
    def source(self):
        return {"file": self.file, "start_line": self.first, "end_line": self.last}

    @property
    def owner(self):
        return f"{self.file}:{self.first}:{self.name}"


_JS_DECLARATION = re.compile(
    r"^[ \t]*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+"
    r"(?P<name>[A-Za-z_$][\w$]*)\s*\((?P<params>(?:[^()]|\([^()]*\))*)\)", re.MULTILINE)
_JS_NONCODE = re.compile(r'''//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`''')
_JS_PARAMETER = re.compile(r"\s*([A-Za-z_$][\w$]*)\s*(\?)?\s*(?::([^=]+))?(?:=(.+))?\s*\Z", re.DOTALL)
_TS_EXTENSIONS = (".ts", ".tsx", ".mts", ".cts")
_EXTENSIONS = (".js", ".ts", ".jsx", ".tsx", ".mjs", ".mts", ".cjs", ".cts")


def _masked_js(match):
    blank = re.sub(r"[^\n]", " ", match.group())
    return blank if match.group().startswith("/") else "0" + blank[1:]


def _parameter_parts(raw):
    closes = {"{": "}", "[": "]", "<": ">", "(": ")"}
    pending, parts, start = [], [], 0
    for i, char in enumerate(raw):
        if char in closes:
            pending.append(closes[char])
        elif char in "}]>)":
            if not pending or pending.pop() != char:
                return None
        elif char == "," and not pending:
            parts.append(raw[start:i])
            start = i + 1
    return None if pending else [part for part in [*parts, raw[start:]] if part.strip()]


def _body_end(masked, offset):
    # Accept an ordinary body or a simple TS named/generic return type.
    # Ambiguous regex/division or inline return-type syntax needs source review.
    start = re.match(r"\s*(?::\s*[\w$., |&\[\]<>]+\s*)?\{", masked[offset:])
    if not start:
        return None
    depth = 1
    for token in re.finditer(r"[{}/]", masked[offset + start.end():]):
        if token[0] == "/":
            return None
        depth += 1 if token[0] == "{" else -1
        if depth == 0:
            end = offset + start.end() + token.start()
            return masked.count("\n", 0, end) + 1
    return None


@lru_cache(maxsize=64)
def _signatures(file, text):
    # Recognize only declarations with unambiguous parameter boundaries. The
    # general source-action and control checks below also work for prose inputs.
    if file.endswith(".py"):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return ()
        rows = []
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            params = [(arg.arg, i >= len(positional) - len(args.defaults)) for i, arg in enumerate(positional)]
            params += [(arg.arg, default is not None) for arg, default in zip(args.kwonlyargs, args.kw_defaults)]
            last = max([node.lineno, *(arg.end_lineno for arg in [*positional, *args.kwonlyargs])])
            rows.append(Signature(file, node.lineno, last, node.name, tuple(params),
                                  bool(args.vararg or args.kwarg), node.end_lineno))
        return tuple(rows)
    if not file.endswith(_EXTENSIONS):
        return ()
    # Preserve character offsets and newlines while ignoring declarations in
    # comments and literals. Nested/destructured parameters require review.
    masked = _JS_NONCODE.sub(_masked_js, text)
    rows = []
    for match in _JS_DECLARATION.finditer(masked):
        parts = _parameter_parts(match["params"])
        if parts is None:
            continue
        parsed = [_JS_PARAMETER.fullmatch(part) for part in parts]
        if any(part is None for part in parsed):
            continue
        params = tuple((part[1], bool(part[2] or part[4])) for part in parsed)
        types = []
        if file.endswith(_TS_EXTENSIONS):
            # Only a trailing suffix can be omitted. A default before another
            # required parameter still takes an argument (possibly undefined).
            last_required = max((i for i, (_, opt) in enumerate(params) if not opt), default=-1)
            params = tuple((name, i > last_required) for i, (name, _) in enumerate(params))
            # Use source offsets, so a quoted literal type keeps its actual spelling.
            start = match.start("params")
            for part in parsed:
                start = masked.index(part[0], start)
                types.append(text[start + part.start(3):start + part.end(3)].strip() if part[3] else None)
                start += len(part[0])
        rows.append(Signature(file, masked.count("\n", 0, match.start()) + 1,
                              masked.count("\n", 0, match.end()) + 1, match["name"], params,
                              body_end=_body_end(masked, match.end()), parameter_types=tuple(types)))
    return tuple(rows)


def _source_span(span, files):
    return (isinstance(span, dict) and isinstance(span.get("file"), str) and span["file"] in files
            and type(span.get("start_line")) == type(span.get("end_line")) == int
            and 0 < span["start_line"] <= span["end_line"])


def _sites(span, files):
    if not _source_span(span, files):
        return ()
    first, last = span["start_line"], span["end_line"]
    return tuple(s for s in _signatures(span["file"], files[span["file"]]) if first <= s.first <= last)

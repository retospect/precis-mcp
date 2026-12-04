"""The Python layer: old-form calls in string literals and f-strings.

Per string expression (a literal, or literals joined by implicit concatenation)
the pass builds one template of the decoded text, finds the calls in it with the
translator's own detector, and writes the new text back into the parts the calls
touched. A call that holds f-string fields becomes ``render_verb(...)`` code
(:mod:`.fstring`). Every rewritten expression is proved equivalent on the spot
(:func:`.verify.check_expression`); one that fails the proof stays as it was and
is reported. Nothing but string expressions changes, plus one import line.

With ``prose`` the pass also flattens the ``args={...}`` fragments that hints and
refusal messages hold outside any call (:mod:`.fragment`); they count as ``prose``.

Docstrings (any string statement) and comments are not scanned. Raw strings,
strings that are the subject of ``.format`` or ``%``, and regular expression
arguments are reported, never rewritten.
"""

from __future__ import annotations

import ast
import bisect
import io
import re
import tokenize
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from precis.mcpd.translate import (
    _PRECIS_WORD,
    DETECTOR,
    Untranslatable,
    _comments,
    find_old_calls,
    translate_detail,
    translate_prefix,
)

from .emit import (
    Code,
    Item,
    Lit,
    Part,
    Unit,
    decode,
    emit_part,
    split_start,
    split_token,
)
from .fragment import ARGS, find_fragments
from .fstring import SENT, UnitInfo, convert_call, make_unit_resolver, unit_info
from .scan import Issue, ScanResult
from .scopes import legacy_input
from .shipped import CORE_MODULE, render_module
from .verify import (
    RENDER_MODULES,
    binds_name,
    check_expression,
    parse_eval,
    parse_quiet,
    quiet,
)

_HINT = re.compile(r"\b(?:get|search|put|edit|delete|tag|link)\(")
_OPEN_METHODS = frozenset(
    {
        "startswith",
        "endswith",
        "count",
        "find",
        "rfind",
        "index",
        "rindex",
        "removeprefix",
        "removesuffix",
        "partition",
        "rpartition",
        "split",
        "rsplit",
        "replace",
    }
)
_REGEX_FUNCS = frozenset(
    {
        "compile",
        "search",
        "match",
        "fullmatch",
        "sub",
        "subn",
        "findall",
        "finditer",
        "split",
    }
)
_SHOWN = 400
#: text that a ``str.format`` or ``%`` consumer would fill in: the JSON the new form
#: writes (braces) would break such a template, so its calls are left to a person
_TEMPLATE = re.compile(
    r"\{[A-Za-z_]\w*(?:[.\[][^{}]*)?(?:![rsa])?(?::[^{}]*)?\}"
    r"|['\"]\{\d*\}['\"]"
    r"|%(?:\([^)]*\))?[sdrif]"
)


@dataclass
class PyResult(ScanResult):
    """A scan result with the Python layer's extra counts."""

    dynamic: int = 0
    fstrings: int = 0
    prefixes: int = 0


@dataclass
class _Tok:
    type: int
    string: str
    start: int
    end: int


@dataclass
class _Expr:
    node: ast.Constant | ast.JoinedStr
    start: int
    end: int
    outer: int | None = None


@dataclass
class _Model:
    expr: _Expr
    parts: list[Part]
    gaps: list[str]
    text: str
    origin: list[tuple[int, int]]
    units: dict[int, UnitInfo]


@dataclass
class _Edit:
    start: int
    end: int
    new: str | Code


class _Skip(Exception):
    """An expression the pass cannot model; the reason is reported if it holds calls."""


# --- reading the source -----------------------------------------------------------


class _Source:
    def __init__(self, text: str) -> None:
        self.text = text
        self.starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def offset(self, lineno: int, col: int) -> int:
        """Character offset of an ``ast`` position (the column counts UTF-8 bytes)."""
        start = self.starts[lineno - 1]
        end = self.text.find("\n", start)
        line = self.text[start : None if end == -1 else end]
        if line.isascii():
            return start + col
        return start + len(line.encode()[:col].decode())

    def token(self, pos: tuple[int, int]) -> int:
        return self.starts[pos[0] - 1] + pos[1]


def _tokens(src: _Source) -> list[_Tok]:
    keep = {
        tokenize.STRING,
        tokenize.FSTRING_START,
        tokenize.FSTRING_END,
    }
    out: list[_Tok] = []
    for t in tokenize.generate_tokens(io.StringIO(src.text).readline):
        if t.type in keep or (t.type == tokenize.OP and t.string in ("{", "}")):
            out.append(_Tok(t.type, t.string, src.token(t.start), src.token(t.end)))
    return out


def _is_str(node: ast.AST) -> bool:
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


def _field_exprs(node: ast.JoinedStr) -> list[ast.expr]:
    out: list[ast.expr] = []
    for v in node.values:
        if isinstance(v, ast.FormattedValue):
            out.append(v.value)
            if isinstance(v.format_spec, ast.JoinedStr):
                out.extend(_field_exprs(v.format_spec))
    return out


def _collect(
    tree: ast.Module, src: _Source
) -> tuple[list[_Expr], dict[int, ast.AST | None]]:
    """The string expressions of the tree (outermost first) and the parent map."""
    exprs: list[_Expr] = []
    parent_of: dict[int, ast.AST | None] = {}
    stack: list[tuple[ast.AST, ast.AST | None]] = [(tree, None)]
    while stack:
        node, parent = stack.pop()
        parent_of[id(node)] = parent
        if _is_str(node):
            if isinstance(parent, ast.Expr):
                continue  # a string statement: a docstring, never scanned
            assert isinstance(node, (ast.Constant, ast.JoinedStr))
            exprs.append(
                _Expr(
                    node,
                    src.offset(node.lineno, node.col_offset),
                    src.offset(
                        node.end_lineno or node.lineno, node.end_col_offset or 0
                    ),
                )
            )
            if isinstance(node, ast.JoinedStr):
                stack.extend((inner, node) for inner in _field_exprs(node))
            continue
        stack.extend((child, node) for child in ast.iter_child_nodes(node))
    exprs.sort(key=lambda e: (e.start, -e.end))
    return exprs, parent_of


def _link_outer(exprs: list[_Expr], parent_of: dict[int, ast.AST | None]) -> None:
    """Point each expression's ``outer`` at the expression whose field holds it."""
    by_node = {id(e.node): i for i, e in enumerate(exprs)}
    for e in exprs:
        p = parent_of.get(id(e.node))
        while p is not None:
            if id(p) in by_node:
                e.outer = by_node[id(p)]
                break
            p = parent_of.get(id(p))


# --- modelling one expression -------------------------------------------------------


def _fstring_end(toks: list[_Tok], first: int) -> int:
    depth = 0
    for j in range(first, len(toks)):
        if toks[j].type == tokenize.FSTRING_START:
            depth += 1
        elif toks[j].type == tokenize.FSTRING_END:
            depth -= 1
            if depth == 0:
                return j
    raise _Skip("unterminated-fstring")


def _plain_part(text: str, tok: _Tok) -> Part:
    source = text[tok.start : tok.end]
    prefix, quote, body = split_token(source)
    if "b" in prefix.lower():
        raise _Skip("bytes")
    raw = "r" in prefix.lower()
    items, continuation = decode(body, raw=raw, fstring=False)
    return Part(
        tok.start, tok.end, prefix, quote, list(items), False, raw, continuation, source
    )


def _f_part(text: str, toks: list[_Tok], first: int, last: int) -> Part:
    opening, closing = toks[first], toks[last]
    prefix, quote = split_start(opening.string)
    raw = "r" in prefix.lower()
    units: list[tuple[int, int]] = []
    depth = 0
    begin = 0
    for t in toks[first + 1 : last]:
        if t.type != tokenize.OP:
            continue
        if t.string == "{":
            if depth == 0:
                begin = t.start
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                units.append((begin, t.end))
    items: list[Item] = []
    continuation = False
    pos = opening.end
    for begin, end in units:
        lits, cont = decode(text[pos:begin], raw=raw, fstring=True)
        items.extend(lits)
        continuation |= cont
        items.append(Unit(text[begin:end]))
        pos = end
    lits, cont = decode(text[pos : closing.start], raw=raw, fstring=True)
    items.extend(lits)
    continuation |= cont
    source = text[opening.start : closing.end]
    part = Part(
        opening.start,
        closing.end,
        prefix,
        quote,
        items,
        True,
        raw,
        continuation,
        source,
    )
    part.units = units
    return part


def _build(src: _Source, toks: list[_Tok], starts: list[int], expr: _Expr) -> _Model:
    lo = bisect.bisect_left(starts, expr.start)
    hi = bisect.bisect_left(starts, expr.end)
    parts: list[Part] = []
    gaps: list[str] = []
    prev = expr.start
    i = lo
    while i < hi:
        tok = toks[i]
        if tok.type == tokenize.STRING:
            part = _plain_part(src.text, tok)
            i += 1
        elif tok.type == tokenize.FSTRING_START:
            last = _fstring_end(toks, i)
            part = _f_part(src.text, toks, i, last)
            i = last + 1
        else:
            i += 1
            continue
        gaps.append(src.text[prev : part.start])
        prev = part.end
        parts.append(part)
    if not parts or parts[0].start != expr.start or parts[-1].end != expr.end:
        raise _Skip("tokens-do-not-match-the-syntax-tree")
    if any(re.search(r"[^\s\\]", re.sub(r"#[^\n]*", "", g)) for g in gaps):
        raise _Skip("unexpected-text-between-parts")
    units: dict[int, UnitInfo] = {}
    chars: list[str] = []
    origin: list[tuple[int, int]] = []
    mine: list[str] = []
    count = 0
    for pi, part in enumerate(parts):
        infos: list[UnitInfo] = []
        if part.is_f:
            tree = parse_eval(part.text)
            fvs = (
                [v for v in tree.values if isinstance(v, ast.FormattedValue)]
                if isinstance(tree, ast.JoinedStr)
                else []
            )
            unit_texts = [it.text for it in part.items if isinstance(it, Unit)]
            if len(fvs) != len(unit_texts):
                raise _Skip("f-string-fields-do-not-match")
            for fv, unit_text in zip(fvs, unit_texts):
                infos.append(unit_info(fv, part.text, unit_text))
        next_info = iter(infos)
        for ii, item in enumerate(part.items):
            if isinstance(item, Lit):
                if item.ch:
                    chars.append(item.ch)
                    origin.append((pi, ii))
                    mine.append(item.ch)
            elif isinstance(item, Unit):
                units[count] = next(next_info)
                token = f"__FV{count}__"
                chars.append(token)
                origin.extend([(pi, ii)] * len(token))
                mine.append("\0")
                count += 1
    node = expr.node
    expected = (
        str(node.value)
        if isinstance(node, ast.Constant)
        else "".join(
            str(v.value) if isinstance(v, ast.Constant) else "\0" for v in node.values
        )
    )
    if "".join(mine) != expected:
        raise _Skip("template-does-not-match-the-value")
    return _Model(expr, parts, gaps, "".join(chars), origin, units)


# --- one expression: plan, apply, prove ---------------------------------------------


@dataclass
class _Context:
    prefix_ok: bool
    blocked: str | None
    render_blocked: str | None


@dataclass
class _Plan:
    edits: list[_Edit] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    static: int = 0
    dynamic: int = 0
    prefixes: int = 0
    prose: int = 0
    json: bool = False


def _context(
    expr: _Expr, parent_of: dict[int, ast.AST | None], render_blocked: str | None
) -> _Context:
    node: ast.AST = expr.node
    parent = parent_of.get(id(node))
    blocked: str | None = None
    if (
        isinstance(parent, ast.BinOp)
        and isinstance(parent.op, ast.Mod)
        and parent.left is node
    ):
        blocked = "percent-format"
    elif (
        isinstance(parent, ast.Attribute)
        and parent.attr == "format"
        and parent.value is node
    ):
        blocked = "format-string"
    elif isinstance(parent, ast.Call):
        func = parent.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in _REGEX_FUNCS
            and isinstance(func.value, ast.Name)
            and func.value.id in ("re", "regex")
            and node in parent.args
        ):
            blocked = "regex-argument"
    # a container of prefixes (``startswith((a, b))``) is unwrapped
    child: ast.AST = node
    holder = parent
    while isinstance(holder, (ast.Tuple, ast.List, ast.Set)):
        child, holder = holder, parent_of.get(id(holder))
    prefix_ok = isinstance(holder, ast.Compare) or (
        isinstance(holder, ast.Call)
        and isinstance(holder.func, ast.Attribute)
        and holder.func.attr in _OPEN_METHODS
        and child in holder.args
    )
    return _Context(prefix_ok, blocked, render_blocked)


def _offset(src: _Source, model: _Model, index: int) -> int:
    pi, ii = model.origin[min(index, len(model.origin) - 1)]
    part = model.parts[pi]
    lines = sum(
        isinstance(it, Lit) and it.raw in ("\n", "\r\n", "\r") for it in part.items[:ii]
    )
    offset = part.start
    for _ in range(lines):
        offset = src.text.find("\n", offset) + 1
    return offset


def _plan_expr(
    src: _Source,
    model: _Model,
    ctx: _Context,
    *,
    prose: Prose | None = None,
) -> _Plan:
    plan = _Plan()
    text = model.text
    show = make_unit_resolver(model.units)

    def issue(start: int, reason: str, shown: str) -> None:
        plan.issues.append(
            Issue(_offset(src, model, start), reason, SENT.sub(show, shown)[:_SHOWN])
        )

    # braces an f-string wrote with ``{{`` are meant; only plain parts hold templates
    plain = "".join(
        item.ch
        for part in model.parts
        if not part.is_f
        for item in part.items
        if isinstance(item, Lit)
    )
    template = _TEMPLATE.search(plain) is not None
    last = 0
    for span in find_old_calls(text):
        if span.start < last:
            continue
        end = span.end if span.balanced else len(text)
        shown = text[span.start : end]
        hit = {model.origin[k][0] for k in range(span.start, max(end, span.start + 1))}
        if any(model.parts[p].raw for p in hit):
            issue(span.start, "raw-string", shown)
            continue
        if ctx.blocked is not None:
            issue(span.start, ctx.blocked, shown)
            continue
        if template:
            issue(span.start, "format-template", shown)
            continue
        if not span.balanced:
            rest = text[span.start :]
            new = None
            if ctx.prefix_ok and not SENT.search(rest):
                new = translate_prefix(rest)
            if new is None:
                issue(span.start, "open-call", shown)
            else:
                plan.edits.append(_Edit(span.start, len(text), new))
                plan.prefixes += 1
            break  # whatever follows an open call may belong to it
        call = text[span.start : span.end]
        start = span.start
        if start - 7 >= last and _PRECIS_WORD.search(text[max(0, start - 8) : start]):
            start -= len("precis ")
        if SENT.search(call):
            if ctx.render_blocked is not None:
                issue(span.start, ctx.render_blocked, shown)
                continue
            try:
                code = convert_call(span.verb, call, model.units, repair_flags=[])
            except Untranslatable as exc:
                issue(span.start, exc.reason, shown)
                continue
            plan.edits.append(_Edit(start, span.end, code))
            plan.dynamic += 1
            last = span.end
            continue
        try:
            done = translate_detail(call)
            if "\n" in call and _comments(call):
                raise Untranslatable("comment-in-call")
        except Untranslatable as exc:
            issue(span.start, exc.reason, shown)
            continue
        plan.edits.append(_Edit(start, span.end, done.text))
        plan.static += 1
        last = span.end
    if prose is not None:
        _plan_fragments(model, ctx, prose, plan, issue)
    return plan


@dataclass(frozen=True)
class Prose:
    """How the fragment pass treats the file: ``partial`` flattens the start of
    a fragment that never closes (a test asserting a message's beginning);
    ``json_ok`` says the module can take a ``json.dumps`` call."""

    partial: bool
    json_ok: bool


_JSON = re.compile(r"__FJ(\d+)__")
_FIELD = re.compile(r"__FV(\d+)__|__FJ(\d+)__")


def _plan_fragments(
    model: _Model,
    ctx: _Context,
    prose: Prose,
    plan: _Plan,
    issue: Callable[[int, str, str], None],
) -> None:
    """Flatten the ``args={...}`` fragments outside the calls (:mod:`.fragment`).

    A template that ``.format`` fills in needs ``{{`` for a literal brace, and such a
    fragment does not parse as a dict, so the template heuristic of the call pass
    (it guards the braces the new JSON adds) has no work here.
    """
    text = model.text

    def wrap(name: str) -> str:
        """A field written ``{x!r}`` holds a Python repr; the flat pairs are JSON."""
        info = model.units.get(int(name[4:-2]))
        if info is None or info.spec or info.complex or info.conversion != "r":
            return name
        return f"__FJ{name[4:-2]}__"

    for frag in find_fragments(text, wrap=wrap, partial=prose.partial):
        shown = frag.shown(text)
        hit = {
            model.origin[k][0] for k in range(frag.start, max(frag.end, frag.start + 1))
        }
        if any(model.parts[p].raw for p in hit):
            issue(frag.start, "prose-args:raw-string", shown)
        elif ctx.blocked is not None:
            issue(frag.start, f"prose-args:{ctx.blocked}", shown)
        elif frag.new is None:
            issue(frag.start, frag.reason, shown)
        elif _JSON.search(frag.new) and not prose.json_ok:
            issue(frag.start, "prose-args:json-name-clash", shown)
        else:
            plan.edits.append(_Edit(frag.start, frag.end, frag.new))
            plan.prose += 1
            plan.json |= _JSON.search(frag.new) is not None


def _text_items(new: str, model: _Model) -> list[Item]:
    """The items of replacement text; a field sentinel is the field it stood for."""
    items: list[Item] = []
    pos = 0
    for m in _FIELD.finditer(new):
        items.extend(Lit(c) for c in new[pos : m.start()])
        if m[1] is not None:
            items.append(Unit(model.units[int(m[1])].text))
        else:
            code = f"json.dumps({model.units[int(m[2])].code}, ensure_ascii=False, default=str)"
            items.append(Code({"'": code, '"': code}))
        pos = m.end()
    items.extend(Lit(c) for c in new[pos:])
    return items


def _rewrite(model: _Model, edits: list[_Edit]) -> tuple[str, bool]:
    """The expression's new source and whether a part became (or is) an f-string."""
    removed: set[tuple[int, int]] = set()
    inserts: dict[tuple[int, int], list[Item]] = {}
    for edit in edits:
        origins: list[tuple[int, int]] = []
        for k in range(edit.start, edit.end):
            if not origins or origins[-1] != model.origin[k]:
                origins.append(model.origin[k])
        removed.update(origins)
        new: list[Item] = (
            _text_items(edit.new, model) if isinstance(edit.new, str) else [edit.new]
        )
        inserts.setdefault(origins[0], []).extend(new)
    touched = sorted({p for p, _ in removed})
    rebuilt: dict[int, list[Item]] = {}
    for pi in touched:
        first = min(ii for p, ii in removed if p == pi)
        last = max(ii for p, ii in removed if p == pi)
        items: list[Item] = []
        for ii, item in enumerate(model.parts[pi].items):
            if (pi, ii) in inserts:
                items.extend(inserts[(pi, ii)])
            if (pi, ii) in removed:
                continue
            if first < ii < last and isinstance(item, Lit) and not item.ch:
                continue  # a line continuation inside the replaced call
            items.append(item)
        rebuilt[pi] = items
    out: list[str] = []
    for pi, part in enumerate(model.parts):
        gap = model.gaps[pi]
        if pi not in rebuilt:
            out.append(gap + part.text)
            continue
        if all(isinstance(i, Lit) and not i.ch for i in rebuilt[pi]):
            if pi == 0 or "#" in gap:
                raise _Skip("comment-between-concatenated-parts")
            continue
        part.items = rebuilt[pi]
        out.append(gap + emit_part(part))
    is_f = any(model.parts[p].is_f for p in touched) or any(
        isinstance(i, Code) for items in rebuilt.values() for i in items
    )
    return "".join(out), is_f


# --- the file ---------------------------------------------------------------------


def _import_site(tree: ast.Module, src: _Source, lines: list[str]) -> tuple[int, str]:
    """Where and what to insert: after the leading import block, else the docstring.

    ``lines`` are the import statements to add (``render_verb`` comes from the
    module :func:`shipped.render_module` names; ``json`` for flat pairs).
    """
    nl = "\r\n" if "\r\n" in src.text else "\n"
    import_line = nl.join(lines)
    body = tree.body
    first = 0
    doc = None
    if body and isinstance(body[0], ast.Expr) and _is_str(body[0].value):
        doc = body[0]
        first = 1
    last: ast.stmt | None = None
    for stmt in body[first:]:
        if not isinstance(stmt, (ast.Import, ast.ImportFrom)):
            break
        last = stmt
    anchor = last or doc
    if anchor is None:
        return 0, import_line + nl + nl
    lineno = anchor.end_lineno or anchor.lineno
    offset = src.starts[lineno] if lineno < len(src.starts) else len(src.text)
    prefix = "" if offset == 0 or src.text[offset - 1 : offset] == "\n" else nl
    blank = nl if last is None else ""
    return offset, f"{prefix}{blank}{import_line}{nl}"


def _imports_json(tree: ast.Module) -> bool:
    """Whether the module has a top-level ``import json`` (not aliased)."""
    return any(
        isinstance(s, ast.Import)
        and any(a.name == "json" and a.asname is None for a in s.names)
        for s in tree.body
    )


def _has_import(tree: ast.Module) -> bool:
    return any(
        isinstance(s, ast.ImportFrom)
        and s.module in RENDER_MODULES
        and any(a.name == "render_verb" and a.asname is None for a in s.names)
        for s in tree.body
    )


def _imports_precis(tree: ast.Module) -> bool:
    """Whether the module itself imports ``precis`` (not under a guard or a function)."""
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.level == 0:
            if (stmt.module or "").split(".")[0] == "precis":
                return True
        elif isinstance(stmt, ast.Import):
            if any(a.name.split(".")[0] == "precis" for a in stmt.names):
                return True
    return False


def _render_blocked(path: Path, tree: ast.Module, imported: bool) -> str | None:
    """Why this file cannot take ``render_verb`` code, or None.

    Only code that already depends on ``precis`` may import it: ``src/precis``,
    the tests, and any other file whose top level already imports ``precis`` (a
    hook or a plugin that runs without it must not gain the dependency).
    """
    if imported:
        return None
    if binds_name(tree, "render_verb"):
        return "render_verb-name-clash"
    own = path.parts[0] == "tests" or path.parts[:2] == ("src", "precis")
    if own or _imports_precis(tree):
        return None
    return "render_verb-unavailable"


def apply_py(path: Path, source: str, *, prose: bool = False) -> PyResult:
    """The proposed contents of one Python file, with the sites it cannot convert."""
    with quiet():
        return _apply_py(path, source, prose)


def _apply_py(path: Path, source: str, prose: bool) -> PyResult:
    if legacy_input(path) or not (
        _HINT.search(source) or (prose and ARGS.search(source))
    ):
        return PyResult(source, 0, 0, [])
    try:
        tree = parse_quiet(source)
    except SyntaxError as exc:
        raise ValueError(f"line {exc.lineno}: {exc.msg}") from exc
    src = _Source(source)
    try:
        toks = _tokens(src)
    except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
        raise ValueError(f"cannot tokenize: {exc}") from exc
    starts = [t.start for t in toks]
    exprs, parent_of = _collect(tree, src)
    _link_outer(exprs, parent_of)
    imported = _has_import(tree)
    render_blocked = _render_blocked(path, tree, imported)
    json_imported = _imports_json(tree)
    fragments = (
        Prose(
            partial=path.parts[0] == "tests",
            json_ok=not binds_name(tree, "json", module=True),
        )
        if prose
        else None
    )
    render_from = render_module(path)
    plain = render_from == CORE_MODULE

    models: dict[int, _Model] = {}
    issues: list[Issue] = []
    for index, expr in enumerate(exprs):
        piece = source[expr.start : expr.end]
        if not (_HINT.search(piece) or (prose and "args=" in piece)):
            continue
        try:
            models[index] = _build(src, toks, starts, expr)
        except (_Skip, SyntaxError, ValueError) as exc:
            if DETECTOR.search(source[expr.start : expr.end]):
                reason = exc.args[0] if isinstance(exc, _Skip) else "unmodelled"
                issues.append(
                    Issue(
                        expr.start, str(reason), source[expr.start : expr.end][:_SHOWN]
                    )
                )
    own = {
        i
        for i, m in models.items()
        if DETECTOR.search(m.text) or (prose and ARGS.search(m.text))
    }
    clash: set[int] = set()
    for i in own:
        up = exprs[i].outer
        while up is not None:
            if up in own:
                clash.update((i, up))
            up = exprs[up].outer

    splices: list[tuple[int, int, str]] = []
    totals: Counter[str] = Counter()
    used_code = False
    used_json = False
    for index in sorted(own):
        model = models[index]
        if index in clash:
            for span in find_old_calls(model.text):
                shown = SENT.sub(
                    make_unit_resolver(model.units), model.text[span.start : span.end]
                )
                issues.append(
                    Issue(
                        _offset(src, model, span.start),
                        "nested-call-strings",
                        shown[:_SHOWN],
                    )
                )
            if prose:
                for frag in find_fragments(model.text):
                    issues.append(
                        Issue(
                            _offset(src, model, frag.start),
                            "prose-args:nested-strings",
                            SENT.sub(
                                make_unit_resolver(model.units),
                                frag.shown(model.text),
                            ),
                        )
                    )
            continue
        plan = _plan_expr(
            src,
            model,
            _context(model.expr, parent_of, render_blocked),
            prose=fragments,
        )
        issues.extend(plan.issues)
        if not plan.edits:
            continue
        try:
            new_text, is_f = _rewrite(model, plan.edits)
        except _Skip as exc:
            issues.append(
                Issue(
                    model.expr.start,
                    str(exc.args[0]),
                    source[model.expr.start : model.expr.end][:_SHOWN],
                )
            )
            continue
        old_text = source[model.expr.start : model.expr.end]
        why = check_expression(old_text, new_text, plain=plain)
        if why is not None:
            issues.append(
                Issue(
                    model.expr.start,
                    f"verify-failed: {why}"[:_SHOWN],
                    old_text[:_SHOWN],
                )
            )
            continue
        splices.append((model.expr.start, model.expr.end, new_text))
        totals["static"] += plan.static
        totals["dynamic"] += plan.dynamic
        totals["prefixes"] += plan.prefixes
        totals["prose"] += plan.prose
        totals["fstrings"] += int(is_f)
        used_code |= plan.dynamic > 0
        used_json |= plan.json
    lines = [
        *(["import json"] if used_json and not json_imported else []),
        *(
            [f"from {render_from} import render_verb"]
            if used_code and not imported
            else []
        ),
    ]
    if lines:
        offset, line = _import_site(tree, src, lines)
        splices.append((offset, offset, line))
    text = source
    for start, end, new in sorted(splices, key=lambda s: (s[0], s[1]), reverse=True):
        text = text[:start] + new + text[end:]
    if text != source:
        try:
            parse_quiet(text)
        except SyntaxError as exc:
            raise ValueError(
                f"the rewrite does not parse (line {exc.lineno}): {exc.msg}"
            ) from exc
    issues.sort(key=lambda i: i.offset)
    calls = totals["static"] + totals["dynamic"] + totals["prefixes"]
    return PyResult(
        text,
        calls,
        totals["prose"],
        issues,
        dynamic=totals["dynamic"],
        fstrings=totals["fstrings"],
        prefixes=totals["prefixes"],
    )

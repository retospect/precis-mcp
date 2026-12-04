"""Old call text to new call text (the translator, C5).

``get(kind='memory', id='me1')`` becomes ``get {"path": "memory/get", "id":
"me1"}``. Text to text, no store, no handlers: the rules are the module
docstring of :mod:`precis.mcpd.verbcall` (path, renames, static rows, eye
alias, search aliases) plus the parsing rules here (rules R1-R14 of
plans/T3-translator.md).

Public interface::

    translate(old_call) -> str                   # one complete call; raises Untranslatable
    translate_detail(old_call) -> Translation    # the same, with the notes
    translate_text(text, *, ctx) -> TextResult   # every call in a text
    translate_prefix(fragment) -> str | None     # an open call, as an open JSON tail
    find_old_calls(text) -> list[Span]           # the detector the ratchet shares

Reason codes of a refused call (``Untranslatable.reason``, ``Site.reason``):
``unbalanced``, ``unparseable:<msg>``, ``empty-call``, ``positional``,
``star-args``, ``nonjson:<type>``, ``args-not-dict``, ``args-nonjson:<type>``,
``collision:<key>``, ``reserved-key:<key>``, ``no-kind``, ``id-not-handle``,
``id-mixed-kinds``, ``kind-placeholder``, ``kind-not-str``, ``kind-invalid:<k>``,
``multi-kind-nonsearch:<k>``, ``fstring-expr``, ``backtick-in-inline``,
``comment-in-call``, ``not-a-call``.

This file legitimately holds the legacy call shape (it is on the codemod's
exclusion list).
"""

from __future__ import annotations

import ast
import contextvars
import io
import json
import re
import tokenize
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from precis.mcpd.renames import to_wrapper
from precis.mcpd.verbcall import Untranslatable, plan_call

__all__ = [
    "Site",
    "Span",
    "TextResult",
    "Translation",
    "Untranslatable",
    "find_old_calls",
    "translate",
    "translate_detail",
    "translate_prefix",
    "translate_text",
]

VERBS = ("get", "search", "put", "edit", "delete", "tag", "link")

#: What an old-form call looks like at its start: ``verb(`` followed by ``)``,
#: an ellipsis or ``name=``. Prose such as ``link(s)``, ``get(self, ...)`` and
#: method calls ``x.get(`` do not match. The ratchet shares this regex.
DETECTOR = re.compile(
    r"(?<![\w.\-])("
    + "|".join(VERBS)
    + r")\((?=\s*(?:\)|\.\.\.|…|[A-Za-z_]\w*\s*=(?!=)))"
)
_PRECIS_WORD = re.compile(r"(?<![\w-])precis $")
_PH_RE = re.compile(r"<[^<>\n]*>|…|\.\.\.")
_NEW_CALL = re.compile(r"\b(?:get|create|destroy|search) (?=\{)")
_FV_RE = re.compile(r"^__FV\d+__$")
_MAX_CALL = 6000
#: set while a markdown call is translated: a nested call is then refused (R9)
_MD_MODE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "precis_translate_md", default=False
)


@dataclass(frozen=True)
class Span:
    """A detected old-form call: ``text[start:end]``; ``balanced`` False when
    no closing parenthesis was found (``end`` is then the end of the match)."""

    start: int
    end: int
    verb: str
    balanced: bool = True


@dataclass(frozen=True)
class Site:
    """A call the pass left alone, with the reason code."""

    reason: str
    start: int
    end: int
    src: str


@dataclass
class Translation:
    text: str
    flags: list[str] = field(default_factory=list)


@dataclass
class TextResult:
    text: str
    n_replaced: int
    sites: list[Site] = field(default_factory=list)
    flags: Counter[str] = field(default_factory=Counter)


# --- finding calls ------------------------------------------------------------


def find_end(text: str, start: int, limit: int = _MAX_CALL) -> int | None:
    """Offset just past the ``)`` matching the ``(`` at ``start`` (string and
    comment aware), or None."""
    depth = 0
    i = start
    quote: str | None = None
    n = min(len(text), start + limit)
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if text.startswith(quote, i):
                i += len(quote)
                quote = None
            else:
                i += 1
            continue
        if text.startswith(("'''", '"""'), i):
            quote = text[i : i + 3]
            i += 3
            continue
        if c in "'\"":
            quote = c
            i += 1
            continue
        if c == "#":
            nl = text.find("\n", i)
            i = n if nl == -1 else nl
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return i + 1 if c == ")" else None
        i += 1
    return None


def find_old_calls(text: str) -> list[Span]:
    """Every old-form call in ``text``, in order, outer calls first.

    A call nested inside a string argument of another call is part of the
    outer call's span and is not reported separately.
    """
    spans: list[Span] = []
    last = -1
    for m in DETECTOR.finditer(text):
        if m.start() < last:
            continue
        end = find_end(text, m.end() - 1)
        if end is None:
            spans.append(Span(m.start(), m.end(), m.group(1), False))
        else:
            spans.append(Span(m.start(), end, m.group(1)))
            last = end
    return spans


# --- parsing one call ----------------------------------------------------------


def _skip_ws(src: str, i: int) -> int:
    while i < len(src) and src[i] in " \t\r\n":
        i += 1
    return i


def _repair(src: str, flags: list[str]) -> str:
    """Make a call parseable by ``ast``: quote a bare ``<placeholder>`` outside
    strings, spell ``…`` as ``...``, and drop an ellipsis that is a whole
    trailing argument (R7)."""
    out: list[str] = []
    i = 0
    quote: str | None = None
    n = len(src)
    while i < n:
        c = src[i]
        if quote:
            out.append(c)
            if c == "\\":
                out.append(src[i + 1 : i + 2])
                i += 2
                continue
            if src.startswith(quote, i):
                out.append(quote[1:])
                i += len(quote)
                quote = None
                continue
            i += 1
            continue
        if src.startswith(("'''", '"""'), i):
            quote = src[i : i + 3]
            out.append(quote)
            i += 3
            continue
        if c in "'\"":
            quote = c
            out.append(c)
            i += 1
            continue
        if c == "#":
            nl = src.find("\n", i)
            nl = n if nl == -1 else nl
            out.append(src[i:nl])
            i = nl
            continue
        prev = "".join(out).rstrip()[-1:]
        if c == "<" and prev in tuple("=,([{:|"):
            m = re.match(r"<[^<>\n]*>", src[i:])
            if m:
                out.append(json.dumps(m.group(0), ensure_ascii=False))
                i += m.end()
                continue
        if c == "…" or src.startswith("...", i):
            width = 1 if c == "…" else 3
            nxt = _skip_ws(src, i + width)
            after = src[nxt : nxt + 1]
            if prev in tuple("(,[{") and after in tuple(")]}"):
                # a whole trailing argument: drop it and the comma before it
                joined = "".join(out).rstrip()
                if joined.endswith(","):
                    joined = joined[:-1]
                out = [joined]
                flags.append("elided")
                i += width
                continue
            out.append("...")
            i += width
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _alt_text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        v = node.value
        return v[1:-1] if v.startswith("<") and v.endswith(">") else v
    if isinstance(node, ast.Name):
        return node.id
    raise Untranslatable("nonjson", type(node).__name__)


def _alternatives(node: ast.AST) -> list[str] | None:
    """``'a' | 'b'`` or ``a or b`` as the list of its alternatives."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left = _alternatives(node.left) or [_alt_text(node.left)]
        return left + [_alt_text(node.right)]
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return [_alt_text(v) for v in node.values]
    return None


def _to_json(node: ast.AST, flags: list[str], key: str) -> Any:
    """The JSON value of an ``ast`` value node (R1, R7, R9)."""
    if isinstance(node, ast.Constant):
        v = node.value
        if v is Ellipsis:
            flags.append("ellipsis")
            return f"<{key}>"
        if isinstance(v, str):
            if _PH_RE.search(v):
                flags.append("placeholder")
            if _MD_MODE.get() and (DETECTOR.search(v) or _NEW_CALL.search(v)):
                # the library reads examples from the raw text and would find
                # the (escaped) inner call inside the JSON string
                raise Untranslatable("nested-call")
            if DETECTOR.search(v):
                inner = translate_text(v, ctx="pystr")
                if inner.n_replaced:
                    flags.append("nested")
                    return inner.text
            return v
        if isinstance(v, (bytes, complex)):
            raise Untranslatable("nonjson", type(v).__name__)
        return v
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [_to_json(e, flags, key) for e in node.elts]
    if isinstance(node, ast.Dict):
        d: dict[str, Any] = {}
        for knode, vnode in zip(node.keys, node.values):
            if knode is None:
                raise Untranslatable("nonjson", "dict-splat")
            kk = _to_json(knode, flags, key)
            if not isinstance(kk, str):
                raise Untranslatable("nonjson", "dict-nonstr-key")
            d[kk] = _to_json(vnode, flags, kk)
        return d
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.USub, ast.UAdd))
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
    ):
        v = node.operand.value
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.Name):
        if _FV_RE.match(node.id):
            raise Untranslatable("fstring-expr")
        flags.append("bare-name")
        return f"<{node.id}>"
    alts = _alternatives(node)
    if alts is not None:
        flags.append("alternatives")
        return "<" + "|".join(alts) + ">"
    if isinstance(node, ast.JoinedStr):
        raise Untranslatable("nonjson", "fstring")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _to_json(node.left, flags, key)
        right = _to_json(node.right, flags, key)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
    raise Untranslatable("nonjson", type(node).__name__)


def _parse_call(verb: str, src: str, flags: list[str]) -> ast.Call:
    body = _repair(src, flags)
    try:
        node = ast.parse(f"_v{body[len(verb) :]}", mode="eval").body
    except SyntaxError as exc:
        raise Untranslatable("unparseable", exc.msg) from exc
    if not isinstance(node, ast.Call):
        raise Untranslatable("unparseable", "not a call")
    return node


def _items(call: ast.Call, flags: list[str]) -> tuple[Any, list[tuple[str, Any, bool]]]:
    """``(kind, [(key, value, nested)])`` of a parsed call (R1, R2, R8, R14)."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(
        k.arg is None for k in call.keywords
    ):
        raise Untranslatable("star-args")
    if call.args:
        raise Untranslatable("positional")
    kind: Any = None
    items: list[tuple[str, Any, bool]] = []
    for kw in call.keywords:
        name = kw.arg or ""
        if name == "kind":
            if isinstance(kw.value, ast.Constant) and kw.value.value is Ellipsis:
                raise Untranslatable("kind-placeholder")
            kind = _to_json(kw.value, flags, name)
            if kind is not None and not isinstance(kind, str):
                raise Untranslatable("kind-not-str")
            continue
        if name == "args":
            try:
                value = _to_json(kw.value, flags, name)
            except Untranslatable as exc:
                raise Untranslatable("args-nonjson", exc.detail or exc.code) from exc
            if value is not None and not isinstance(value, dict):
                raise Untranslatable("args-not-dict")
            items.append(("args", value, False))
            continue
        items.append((name, _to_json(kw.value, flags, name), False))
    return kind, items


def translate_detail(
    old_call: str, *, table: bool = False, md: bool = False
) -> Translation:
    """Translate one complete old-form call; raises :class:`Untranslatable`.

    ``md`` marks a call in markdown, where the output must be an example the
    library can read from the raw text: a call nested in a string argument is
    refused (``nested-call``). ``table`` marks a markdown table cell: ``\\|`` is
    read as ``|`` (R10), and an output that holds a ``|`` is refused
    (``pipe-in-table``) because ``\\|`` is not valid JSON.
    """
    token = _MD_MODE.set(md)
    try:
        return _translate_detail(old_call, table)
    finally:
        _MD_MODE.reset(token)


def _translate_detail(old_call: str, table: bool) -> Translation:
    src = old_call.strip()
    m = DETECTOR.match(src)
    if m is None:
        raise Untranslatable("not-a-call")
    end = find_end(src, m.end() - 1)
    if end is None:
        raise Untranslatable("unbalanced")
    if end != len(src):
        raise Untranslatable("not-a-call", "text after the call")
    if table:
        src = src.replace("\\|", "|")
    flags: list[str] = []
    call = _parse_call(m.group(1), src, flags)
    kind, items = _items(call, flags)
    if not call.keywords:
        raise Untranslatable("empty-call")
    plan = plan_call(m.group(1), kind, items, strict=True)
    flags.extend(plan.flags)
    text = plan.text()
    if table and "|" in text:
        raise Untranslatable("pipe-in-table")
    return Translation(text, flags)


def translate(old_call: str) -> str:
    """The new form of one complete old-form call; raises Untranslatable."""
    return translate_detail(old_call).text


# --- a text -----------------------------------------------------------------------

_FENCE = re.compile(r"^(```|~~~)[^\n]*\n.*?^\1[ \t]*$", re.DOTALL | re.MULTILINE)
_INLINE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)


def _md_spans(text: str) -> list[tuple[int, int, str]]:
    spans = [(m.start(), m.end(), "fence") for m in _FENCE.finditer(text)]
    masked = list(text)
    for s, e, _ in spans:
        for i in range(s, e):
            if masked[i] != "\n":
                masked[i] = " "
    spans += [(m.start(), m.end(), "inline") for m in _INLINE.finditer("".join(masked))]
    return sorted(spans)


def _md_context(spans: Sequence[tuple[int, int, str]], pos: int, text: str) -> str:
    """``fence``, ``inline``, ``inline-in-table``, ``prose-in-table`` or ``prose``."""
    ls = text.rfind("\n", 0, pos) + 1
    table = text[ls:].lstrip().startswith("|")
    for s, e, kind in spans:
        if s <= pos < e:
            if kind == "fence":
                return "fence"
            return "inline-in-table" if table else "inline"
    return "prose-in-table" if table else "prose"


def _comments(src: str) -> list[str]:
    out: list[str] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                out.append(tok.string.lstrip("#").strip())
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return out
    return out


def translate_text(text: str, *, ctx: str = "md") -> TextResult:
    """Translate every old-form call in ``text``.

    ``ctx`` is ``"md"`` (markdown: fences, inline code and table cells are
    recognised, R10 and R11 apply), ``"pystr"`` (the value of a Python string)
    or ``"pyfconst"`` (the constant parts of an f-string; a call holding an
    f-string expression sentinel ``__FV<n>__`` is refused). Calls it cannot
    translate stay byte-identical and are listed as sites; a call nested in the
    string argument of another is translated inside the outer one (R9).
    """
    if ctx not in ("md", "pystr", "pyfconst"):
        raise ValueError(f"unknown ctx {ctx!r}")
    spans = _md_spans(text) if ctx == "md" else []
    edits: list[tuple[int, int, str]] = []
    sites: list[Site] = []
    flags: Counter[str] = Counter()
    last = -1
    for m in DETECTOR.finditer(text):
        s = m.start()
        if s < last:
            continue
        end = find_end(text, m.end() - 1)
        if end is None:
            sites.append(Site("unbalanced", s, m.end(), text[s : m.end()]))
            continue
        src = text[s:end]
        where = _md_context(spans, s, text) if ctx == "md" else "plain"
        try:
            done = translate_detail(src, table=where.endswith("table"), md=ctx == "md")
            new = done.text
            if "\n" in src:
                notes = _comments(src)
                if notes and where == "fence":
                    new += "  # " + "; ".join(notes)
                elif notes:
                    raise Untranslatable("comment-in-call")
            if where.startswith("inline") and "`" in new:
                raise Untranslatable("backtick-in-inline")
        except Untranslatable as exc:
            sites.append(Site(exc.reason, s, end, src))
            continue
        start = s
        if _PRECIS_WORD.search(text[max(0, s - 8) : s]):
            start = s - len("precis ")
            flags["precis-word"] += 1
        edits.append((start, end, new))
        flags.update(done.flags)
        last = end
    out = text
    for start, end, new in reversed(edits):
        out = out[:start] + new + out[end:]
    return TextResult(out, len(edits), sites, flags)


# --- an open call (assertions on a prefix) ------------------------------------------

_PAIR_RE = re.compile(r"^\s*([A-Za-z_]\w*)\s*=\s*(.*)$", re.DOTALL)
_DICT_PAIR_RE = re.compile(
    r"""^\s*(?P<q>['"])(?P<k>[^'"]*)(?P=q)\s*:\s*(?P<v>.*)$""", re.DOTALL
)


def _split_top(body: str) -> tuple[list[str], str | None, list[str]]:
    """Split ``body`` at top-level commas: (segments, open quote, open brackets)."""
    segs: list[str] = []
    cur: list[str] = []
    stack: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(body):
        c = body[i]
        if quote:
            cur.append(c)
            if c == "\\":
                cur.append(body[i + 1 : i + 2])
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "'\"":
            quote = c
        elif c in "([{":
            stack.append(c)
        elif c in ")]}":
            if stack:
                stack.pop()
        elif c == "," and not stack:
            segs.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    segs.append("".join(cur))
    return segs, quote, stack


def _value_json(src: str, key: str) -> Any:
    flags: list[str] = []
    try:
        node = ast.parse(_repair(src.strip(), flags), mode="eval").body
    except SyntaxError as exc:
        raise Untranslatable("unparseable", exc.msg) from exc
    return _to_json(node, flags, key)


def _open_value_json(rest: str, quote: str | None, stack: list[str]) -> str | None:
    """JSON text of a value that is not finished, without its closers."""
    body = rest.strip()
    trailing = ""
    m = re.search(r",\s*$", body)
    if m and not quote:
        trailing = body[m.start() :]
        body = body[: m.start()]
    closers = "".join({"(": ")", "[": "]", "{": "}"}[b] for b in reversed(stack))
    probe = body + (quote or "") + closers
    try:
        value = ast.literal_eval(probe)
    except (ValueError, SyntaxError):
        return None
    if isinstance(value, (set, tuple)):
        value = list(value)
    try:
        shown = json.dumps(value, ensure_ascii=False)
    except TypeError:
        return None
    cut = len(closers) + (1 if quote else 0)
    if cut:
        if not shown.endswith(("]", "}", '"')):
            return None
        shown = shown[:-cut]
    return shown + trailing


def _open_items(
    body: str, *, dict_syntax: bool
) -> tuple[list[tuple[str, Any, bool]], str, str, bool] | None:
    """Complete pairs of an unfinished argument list: (items, separator, tail JSON,
    tail key is nested in ``args``).

    ``separator`` is the comma and blanks the old text had after the last
    complete pair (``''`` when it had none); ``tail JSON`` the open rest.
    """
    pair_re = _DICT_PAIR_RE if dict_syntax else _PAIR_RE
    segs, quote, stack = _split_top(body)
    items: list[tuple[str, Any, bool]] = []
    for seg in segs[:-1]:
        m = pair_re.match(seg)
        if m is None:
            return None
        key = m.group("k") if dict_syntax else m.group(1)
        value = m.group("v") if dict_syntax else m.group(2)
        try:
            items.append((key, _value_json(value, key), dict_syntax))
        except Untranslatable:
            return None
    last = segs[-1]
    blanks = last[: len(last) - len(last.lstrip())]
    sep = ("," + blanks) if len(segs) > 1 else ""
    if not last.strip():
        return items, sep, "", dict_syntax
    m = pair_re.match(last)
    if m is not None:
        key = m.group("k") if dict_syntax else m.group(1)
        value = m.group("v") if dict_syntax else m.group(2)
        if not value.strip():
            return items, sep, json.dumps(key) + ": ", dict_syntax
        if not quote and not stack:
            try:
                items.append((key, _value_json(value, key), dict_syntax))
            except Untranslatable:
                return None
            return items, "", "", dict_syntax
        if key == "args" and not dict_syntax and stack == ["{"]:
            inner = value.strip()[1:]
            sub = _open_items(inner, dict_syntax=True)
            if sub is None:
                return None
            sub_items, sub_sep, sub_tail, _ = sub
            items.extend(sub_items)
            # the args dict is flattened: its separator is the new separator
            return items, (sub_sep or sep), sub_tail, True
        shown = _open_value_json(value, quote, stack)
        if shown is None:
            return None
        return items, sep, json.dumps(key) + ": " + shown, dict_syntax
    word = last.strip().strip("'\"")
    if re.fullmatch(r"\w+", word) and not stack:
        return items, sep, '"' + word, dict_syntax
    return None


def translate_prefix(fragment: str) -> str | None:
    """An unfinished call such as ``"get(kind='x', id='"`` as an open JSON tail.

    The leading complete ``key=value`` pairs are translated; the open rest is
    carried over: ``put(kind='alias'`` gives ``create {"path": "alias/put"``,
    ``tag(kind='alert', id=`` gives ``create {"path": "alert/tag", "id": ``,
    ``edit(kind='paper', id='pa`` gives ``create {"path": "paper/edit", "id":
    "pa``, a trailing ``, `` stays. Text before the call is kept. None when the
    fragment is a complete call (use :func:`translate_text`), has no kind (a
    bare ``put(``), or is otherwise not a recognised prefix.

    Only right when the producer emits its params in the old call's order,
    which ``render_verb`` guarantees.
    """
    m = DETECTOR.search(fragment)
    if m is None or find_end(fragment, m.end() - 1) is not None:
        return None
    verb = m.group(1)
    opened = _open_items(fragment[m.end() :], dict_syntax=False)
    if opened is None:
        return None
    items, sep, tail, tail_nested = opened
    kind: Any = None
    rest: list[tuple[str, Any, bool]] = []
    for key, value, nested in items:
        if key == "kind" and not nested and kind is None:
            if not isinstance(value, str):
                return None
            kind = value
        else:
            rest.append((key, value, nested))
    if kind in ("calc", "time", "random") and (tail or rest):
        return None
    try:
        plan = plan_call(verb, kind, rest, strict=True)
    except Untranslatable:
        return None
    text = plan.text()
    if not text.endswith("}"):
        return None
    head = text[:-1]
    if tail:
        key_part = re.match(r'"(\w+)"(: .*)$', tail, re.DOTALL)
        if key_part and plan.path is not None:
            wrapped = to_wrapper(kind, verb, key_part.group(1), nested=tail_nested)
            tail = f'"{wrapped}"{key_part.group(2)}'
    if head.endswith("{"):
        sep = ""
    elif tail and not sep:
        sep = ", "
    return fragment[: m.start()] + head + sep + tail

"""Translate examples in their original text spans, including YAML scalar values."""

from __future__ import annotations

import ast
import html
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

import yaml
from yaml.tokens import ScalarToken, ValueToken

from precis.mcpd.calls import TOOLS
from precis.mcpd.renames import RENAMES, RESERVED_KEYS
from precis.mcpd.translate import (
    DETECTOR,
    Untranslatable,
    _comments,
    _repair,
    _to_json,
    find_old_calls,
    translate_detail,
)

from .scan import Issue, ScanResult
from .scopes import is_skill

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)", re.MULTILINE)
_INLINE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
_OLD_LINE = re.compile(r"^[^\n]*# old-form[ \t\r]*$", re.MULTILINE)
_ARGS = re.compile(r"\s*args\s*=\s*(\{.*)\s*\Z", re.DOTALL)
_PREFIX = re.compile(r"(?<![\w-])precis $")
_NEW = re.compile(r"\b(" + "|".join(TOOLS) + r") (?=\{)")
_TEMPLATE = re.compile(
    r"""\{\#.*?(?:\#\}|\Z)|\{(?:\{|%)(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|(?!(?:\}\}|%\}|['"])).)*(?:\}\}|%\}|\Z)""",
    re.DOTALL,
)
_TAG_TAIL = r"""(?:[^>"']|"[^"]*"|'[^']*')*>"""
_HTML_MARKUP = re.compile(
    rf"<!--.*?(?:-->|\Z)|<(script|style)\b{_TAG_TAIL}.*?(?:</\1\s*>|\Z)|<[a-z/!]{_TAG_TAIL}",
    re.IGNORECASE | re.DOTALL,
)
_AMBIGUOUS_KEYS = RESERVED_KEYS | {
    name.removeprefix("args.")
    for verbs in RENAMES.values()
    for pairs in verbs.values()
    for name in pairs.values()
}

type Range = tuple[int, int]


@dataclass(frozen=True)
class _Edit:
    start: int
    end: int
    value: str
    prose: bool = False


def _apply(text: str, edits: list[_Edit]) -> str:
    for edit in sorted(edits, key=lambda e: e.start, reverse=True):
        text = text[: edit.start] + edit.value + text[edit.end :]
    return text


def _overlaps(start: int, end: int, ranges: list[Range]) -> bool:
    return any(s < end and start < e for s, e in ranges)


def _contexts(text: str) -> tuple[list[Range], list[Range], list[Range]]:
    """Return fence bodies, inline bodies, and exempt text in source coordinates."""
    fences: list[Range] = []
    inline: list[Range] = []
    exempt = [m.span() for m in _OLD_LINE.finditer(text)]
    pos = 0
    while opening := _FENCE.search(text, pos):
        inline.extend(m.span(2) for m in _INLINE.finditer(text, pos, opening.start()))
        marker = opening[1]
        closing = re.compile(rf"^ {{0,3}}{marker[0]}{{{len(marker)},}}[ \t\r]*$", re.M)
        end = closing.search(text, opening.end())
        pos = end.end() if end else len(text)
        fences.append((opening.start(), pos))
        if "old-form" in opening[2]:
            exempt.append((opening.start(), pos))
    inline.extend(m.span(2) for m in _INLINE.finditer(text, pos))
    return fences, inline, exempt


def _not_json(number: str) -> None:
    raise ValueError(f"{number} is not JSON")


_DECODER = json.JSONDecoder(parse_constant=_not_json)


def _example(text: str, match: re.Match[str]) -> int:
    """The dispatch library's example_calls rule, including calls-only batches."""
    obj, end = _DECODER.raw_decode(text, match.end())
    calls = obj.get("calls", [obj])
    if "calls" in obj and len(obj) != 1:
        raise ValueError("calls must stand alone")
    if (
        not isinstance(calls, list)
        or not calls
        or not all(isinstance(c, dict) for c in calls)
    ):
        raise ValueError("calls must be a nonempty array of objects")
    if match[1] != "search" and any("path" not in call for call in calls):
        raise ValueError("missing path")
    return end


class _JsonNames(ast.NodeTransformer):
    """Literal names in the mixed JSON/Python spelling of skill examples.

    A name that matches ``passthrough`` (an f-string field, a stand-in value) is
    marked so that :func:`_prose_dict` writes it back bare.
    """

    def __init__(self, passthrough: re.Pattern[str] | None = None) -> None:
        self.passthrough = passthrough

    def visit_Name(self, node: ast.Name) -> ast.expr:
        constants = {"true": True, "false": False, "null": None}
        if node.id in constants:
            return ast.Constant(constants[node.id])
        if self.passthrough is not None and self.passthrough.fullmatch(node.id):
            return ast.Constant(_BARE + node.id + _BARE)
        return node


_BARE = "\0"
_BARE_JSON = re.compile(r'"\\u0000(.*?)\\u0000"')


def _prose_dict(
    source: str,
    passthrough: re.Pattern[str] | None = None,
    wrap: Callable[[str], str] | None = None,
) -> str:
    """The flat ``"key": value`` pairs of the dict literal ``source``.

    Names that match ``passthrough`` are kept bare in the value position, as
    ``wrap(name)`` (the name itself by default).
    """
    flags: list[str] = []
    node = ast.parse(_repair(source.strip(), flags), mode="eval").body
    if (
        not isinstance(node, ast.Dict)
        or not node.keys
        or "elided" in flags
        or _comments(source)
    ):
        raise ValueError
    for item in ast.walk(node):
        if isinstance(item, ast.Dict):
            if passthrough is not None and any(
                isinstance(key, ast.Name) and passthrough.fullmatch(key.id)
                for key in item.keys
            ):
                raise ValueError
            keys = [
                key.value
                for key in item.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            ]
            if len(set(keys)) != len(item.keys):
                raise ValueError
        if isinstance(item, (ast.Tuple, ast.Set)):
            raise ValueError
        if (
            isinstance(item, ast.Constant)
            and isinstance(item.value, str)
            and (DETECTOR.search(item.value) or _NEW.search(item.value))
        ):
            raise ValueError
    try:
        value = _to_json(_JsonNames(passthrough).visit(node), flags, "")
    except Untranslatable as exc:
        raise ValueError from exc
    if _AMBIGUOUS_KEYS.intersection(value):
        raise Untranslatable("prose-rename")
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)[1:-1]
    if passthrough is None:
        return text
    return _BARE_JSON.sub(lambda m: wrap(m[1]) if wrap else m[1], text)


def _edits(
    text: str,
    *,
    prose: bool,
    skill: bool = False,
    template: bool = False,
    html_body: bool = False,
) -> tuple[list[_Edit], list[Issue]]:
    fences, inline, exempt = _contexts(text)
    templates = [m.span() for m in _TEMPLATE.finditer(text)] if template else []
    markup = [m.span() for m in _HTML_MARKUP.finditer(text)] if html_body else []
    spans = find_old_calls(text)
    occupied = [(s.start, s.end) for s in spans]
    new_examples: list[Range] = []
    issues: list[Issue] = []
    edits: list[_Edit] = []
    for match in _NEW.finditer(text):
        if _overlaps(match.start(), match.end(), exempt + occupied + templates):
            continue
        try:
            end = _example(text, match)
        except ValueError:
            end = text.find("\n", match.end())
            end = len(text) if end < 0 else end
            if skill:
                issues.append(
                    Issue(match.start(), "invalid-example", text[match.start() : end])
                )
        new_examples.append((match.start(), end))
    for span in spans:
        s, e = span.start, span.end
        src = text[s:e]
        if _overlaps(s, e, exempt):
            continue
        in_fence = _overlaps(s, s + 1, fences)
        in_inline = _overlaps(s, s + 1, inline)
        line = text[text.rfind("\n", 0, s) + 1 : s]
        try:
            if _overlaps(s, e, templates):
                raise Untranslatable("template-syntax")
            if _overlaps(s, e, markup):
                raise Untranslatable("html-markup")
            if _overlaps(s, e, new_examples):
                raise Untranslatable("nested-call")
            if not span.balanced:
                # The shared detector only owns the opener. Give the worker
                # the actual fragment while leaving subsequent edits independent.
                src = text[s:].split("\n", 1)[0].rstrip("\r")
                raise Untranslatable("unbalanced")
            table = not in_fence and line.lstrip().startswith("|")
            value = translate_detail(src, table=table, md=True).text
            if template and re.search(r"\{[\{%#]", value):
                raise Untranslatable("template-syntax")
            if "\n" in src and (notes := _comments(src)):
                if not in_fence:
                    raise Untranslatable("comment-in-call")
                if any(DETECTOR.search(note) or _NEW.search(note) for note in notes):
                    raise Untranslatable("nested-call")
                value += "  # " + "; ".join(notes)
            if in_inline and "`" in value:
                raise Untranslatable("backtick-in-inline")
        except Untranslatable as exc:
            issues.append(Issue(s, exc.reason, src))
            continue
        # A translator regression is a failed run, never an omitted hand site.
        if not _NEW.match(value):
            raise ValueError(f"translator emitted no example for {src!r}")
        for match in _NEW.finditer(value):
            _example(value, match)
        if _PREFIX.search(text[max(0, s - 8) : s]):
            s -= len("precis ")
        if html_body:
            value = html.escape(value, quote=False)
        edits.append(_Edit(s, e, value))
    if prose:
        for s, e in inline:
            if _overlaps(s, e, exempt + templates + new_examples + markup):
                continue
            args = _ARGS.fullmatch(text[s:e])
            if args is None:
                continue
            # The entire args span is atomic, even if a string contains a call.
            if any(start <= s < end for start, end in occupied):
                continue
            edits = [edit for edit in edits if edit.end <= s or edit.start >= e]
            try:
                value = _prose_dict(args[1])
                table = text[text.rfind("\n", 0, s) + 1 : s].lstrip().startswith("|")
                if (
                    _overlaps(s, e, occupied)
                    or "`" in value
                    or (table and "|" in value)
                ):
                    raise ValueError
            except (SyntaxError, ValueError, TypeError):
                issues.append(Issue(s, "prose-args", text[s:e]))
                continue
            except Untranslatable as exc:
                issues.append(Issue(s, exc.reason, text[s:e]))
                continue
            edits.append(
                _Edit(
                    s,
                    e,
                    html.escape(value, quote=False) if html_body else value,
                    prose=True,
                )
            )
    return edits, issues


def _escape_yaml(text: str, style: str | None) -> str:
    if style == '"':
        return json.dumps(text, ensure_ascii=False)[1:-1]
    return text.replace("'", "''") if style == "'" else text


def _quote_folded(text: str, style: str) -> str:
    return "".join(
        part if part.startswith(("\r", "\n")) else _escape_yaml(part, style)
        for part in re.split(r"(\r\n|\n|\r)", text)
    )


def _yaml_scalar(
    source: str, token: ScalarToken, prose: bool, old_lines: list[Range]
) -> tuple[list[_Edit], list[Issue], str]:
    """Map edits on YAML's decoded value back to the original scalar spelling.

    The detector's verb and closing parenthesis are literal anchors even across
    YAML quote escapes and folded newlines. Refuse a site lacking either anchor.
    """
    edits, issues = _edits(token.value, prose=prose)
    if not edits and not issues:
        return [], [], token.value
    base = token.start_mark.index
    end = token.end_mark.index
    raw = source[base:end]
    body = 1 if token.style in ("'", '"') else 0
    if token.style in ("|", ">"):
        body = raw.find("\n") + 1
    blocks = SequenceMatcher(
        None, token.value, raw[body:], autojunk=False
    ).get_matching_blocks()

    def offset(pos: int) -> int | None:
        for val, orig, length in blocks:
            if val <= pos < val + length:
                return base + body + orig + pos - val
        return None

    reported: list[Issue] = []
    for issue in issues:
        start = offset(issue.offset)
        stop = offset(issue.offset + len(issue.source) - 1)
        if start is None or stop is None:
            start, stop = base, end - 1
        if not _overlaps(start, stop + 1, old_lines):
            reported.append(Issue(start, issue.reason, source[start : stop + 1]))
    mapped: list[_Edit] = []
    accepted: list[_Edit] = []
    for edit in edits:
        s = offset(edit.start)
        e = offset(edit.end - 1)
        if s is None or e is None:
            reported.append(Issue(base, "yaml-escape", raw))
            continue
        if not _overlaps(s, e + 1, old_lines):
            mapped.append(_Edit(s, e + 1, edit.value, edit.prose))
            accepted.append(edit)
    if not mapped:
        return [], reported, token.value
    expected = _apply(token.value, accepted)
    style = token.style
    if style is None:
        # A plain value may now contain ': ' or a flow delimiter. Wrap the
        # scalar while retaining its line folds and all refusal bytes.
        retained = _apply(
            raw, [_Edit(x.start - base, x.end - base, "") for x in mapped]
        )
        options = sorted(("'", '"'), key=lambda q: len(_escape_yaml(retained, q)))
        for style in options:
            if all(_escape_yaml(i.source, style) == i.source for i in reported):
                break
        else:
            reported.extend(
                Issue(x.start, "yaml-quote", source[x.start : x.end]) for x in mapped
            )
            return [], reported, token.value
        pos = base
        quoted: list[_Edit] = []
        for n, edit in enumerate(sorted(mapped, key=lambda x: x.start)):
            before = _quote_folded(source[pos : edit.start], style)
            value = ("" if n else style) + before + _escape_yaml(edit.value, style)
            stop = edit.end
            if n == len(mapped) - 1:
                value += _quote_folded(source[stop:end], style) + style
                stop = end
            quoted.append(_Edit(pos, stop, value, edit.prose))
            pos = edit.end
        mapped = quoted
    else:
        mapped = [
            _Edit(x.start, x.end, _escape_yaml(x.value, style), x.prose) for x in mapped
        ]
    return mapped, reported, expected


def _yaml_edits(source: str, prose: bool) -> tuple[list[_Edit], list[Issue]]:
    try:
        tokens = list(yaml.scan(source))
    except yaml.MarkedYAMLError as exc:
        if not DETECTOR.search(source) and not (
            prose and re.search(r"`+\s*args\s*=", source)
        ):
            return [], []
        return [], [
            Issue(
                exc.problem_mark.index if exc.problem_mark else 0,
                "yaml-syntax",
                str(exc),
            )
        ]
    patches: list[_Edit] = []
    issues: list[Issue] = []
    values: list[str] = []
    old_lines = [m.span() for m in _OLD_LINE.finditer(source)]
    previous = 0

    def comments(start: int, end: int) -> None:
        for match in re.finditer(r"#[^\r\n]*", source[start:end]):
            offset = start + match.start()
            edits, missed = _edits(match[0], prose=prose)
            patches.extend(
                _Edit(e.start + offset, e.end + offset, e.value, e.prose) for e in edits
            )
            issues.extend(Issue(i.offset + offset, i.reason, i.source) for i in missed)

    for index, token in enumerate(tokens):
        start, end = token.start_mark.index, token.end_mark.index
        comments(previous, start)
        previous = end
        if isinstance(token, ScalarToken):
            if token.style in ("|", ">"):
                comments(start, source.find("\n", start, end))
            if isinstance(tokens[index + 1], ValueToken):
                values.append(token.value)  # mapping key
                continue
            edits, missed, value = _yaml_scalar(source, token, prose, old_lines)
            patches.extend(edits)
            issues.extend(missed)
            values.append(value)
    if patches:
        # Compare actual YAML data cells, including their boundaries, before any write.
        changed = _apply(source, patches)
        reparsed = list(yaml.scan(changed))
        if [type(t) for t in reparsed] != [type(t) for t in tokens] or [
            t.value for t in reparsed if isinstance(t, ScalarToken)
        ] != values:
            raise ValueError("codemod changed the YAML structure or scalar contents")
    return patches, issues


def apply_text(path: Path, source: str, *, prose: bool = False) -> ScanResult:
    """Plan a text-layer edit. Every reported offset refers to the input."""
    if path.suffix in {".yaml", ".yml"}:
        edits, issues = _yaml_edits(source, prose)
    else:
        edits, issues = _edits(
            source,
            prose=prose,
            skill=is_skill(path),
            template=path.suffix == ".j2",
            html_body=path.name.endswith((".html.j2", ".htm.j2")),
        )
    n_prose = sum(e.prose for e in edits)
    return ScanResult(
        _apply(source, edits),
        len(edits) - n_prose,
        n_prose,
        sorted(issues, key=lambda i: i.offset),
    )

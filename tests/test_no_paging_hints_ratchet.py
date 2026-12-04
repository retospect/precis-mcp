"""Search no longer paginates: no emitted hint or skill may advertise it.

Pins (a) no ``page=N`` / ``more(cursor`` string constant in ``src/precis``
(docstrings and comments are documentation, not emitted text) or in the
skills, and (b) the paging refusals' ``next=`` names the caller's kind
rather than a hardcoded ``paper``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import precis.tools.core as tools_core
from tests.test_mcp_slim_schema import _call

_SRC = Path(__file__).resolve().parent.parent / "src" / "precis"
_BANNED = ("page=N", "more(cursor")
_MARKER_PREFIXES = "|".join(
    re.escape(marker[:end]) for marker in _BANNED for end in range(1, len(marker))
)
# A marker absent from the source can come from an escape or span adjacent
# literals. The latter leaves a marker prefix immediately before a closing
# quote, followed by another literal (possibly across a comment).
_INDIRECT_MARKER = re.compile(
    r"\\[0-7NuUx\r\n]"
    rf"|(?:{_MARKER_PREFIXES})"
    r"""(?:'{1,3}|"{1,3})(?:\s|#[^\r\n]*[\r\n])*(?i:[rubft]{0,2})['"]""",
)


def _paging_hint_lines(source: str) -> list[int]:
    if not any(marker in source for marker in _BANNED) and not _INDIRECT_MARKER.search(
        source
    ):
        return []
    docstrings: set[ast.Constant] = set()
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                docstrings.add(body[0].value)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node not in docstrings
            and any(marker in node.value for marker in _BANNED)
        ):
            lines.append(node.lineno)
    return lines


def test_paging_hint_lines_skips_only_docstrings() -> None:
    source = '''\
"""Use page=N."""
class Example:
    """Use more(cursor)."""
    def sync(self):
        """Use page=N."""
        return "Use page=N."

    async def async_method(self):
        """Use more(cursor)."""
        return "Use more(cursor)."
'''
    assert sorted(_paging_hint_lines(source)) == [6, 10]


@pytest.mark.parametrize(
    "expression",
    [
        r'"page\x3dN"',
        r'"\160age=N"',
        r'"page\N{EQUALS SIGN}N"',
        '"page=\\\nN"',
        '"page=" "N"',
        '"""more("""  # continued below\nR"cursor"',
        'f"page=" f"N{value}"',
    ],
)
def test_paging_hint_lines_checks_decoded_literals(expression: str) -> None:
    source = f"hint = ({expression})"
    assert not any(marker in source for marker in _BANNED)
    assert _paging_hint_lines(source) == [1]


def test_no_paging_strings_in_emitted_python() -> None:
    offenders = [
        f"{path.relative_to(_SRC)}:{line}"
        for path in sorted(_SRC.rglob("*.py"))
        for line in _paging_hint_lines(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, offenders


def test_no_paging_strings_in_skills() -> None:
    offenders = [
        p.name
        for p in sorted((_SRC / "data" / "skills").glob("*.md"))
        if any(b in p.read_text(encoding="utf-8") for b in _BANNED)
    ]
    assert not offenders, offenders


@pytest.mark.parametrize("kind", ["memory", "gripe", "finding"])
def test_paging_refusal_next_names_callers_kind(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    def unexpected(*_a: object, **_k: object) -> str:
        raise AssertionError("refusal reached dispatch")

    monkeypatch.setattr(tools_core, "_dispatch", unexpected)
    page = _call("search", {"kind": kind, "q": "x", "page": 2})
    nested = _call("search", {"kind": kind, "q": "x", "args": {"offset": 3}})
    top = tools_core.search(kind=kind, q="x", offset=5)
    for raw in (page, nested, top):
        out = raw if isinstance(raw, str) else raw.content[0].text
        assert "[error:BadInput]" in out, out
        assert f'search {{"t": "{kind}", ' in out, out
        assert '"t": "paper"' not in out, out

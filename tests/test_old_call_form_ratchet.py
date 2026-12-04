"""Pin remaining legacy MCP examples per file during the call-form cutover.

After converting examples, run
``uv run python -m tests.test_old_call_form_ratchet --write`` to lower the
counts. Once the baseline is removed, every file has a budget of zero.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from collections.abc import Iterator
from difflib import SequenceMatcher
from pathlib import Path
from typing import NamedTuple

import pytest

from precis.mcpd.translate import (
    Untranslatable,
    find_old_calls,
    translate,
    translate_text,
)

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests/data/old_call_form_baseline.json"
# Both skill roots and the skill-eval YAML are included by the src data sweep.
DATA_SUFFIXES = {".md", ".j2", ".txt", ".yaml"}
DOCSTRING_SCANNED = {
    "src/precis/tools/core.py",
    "src/precis/tools/mcp_slim.py",
    "src/precis/mcp_modalities.py",
    "src/precis/server.py",
}
# None exempts the file. Otherwise only the named definitions/bindings are
# exempt. An empty set means that only ordinary docstrings are exempt.
# Legacy-profile/translator tests, scripts and frozen docs live outside src.
LEGACY_INPUT_FILES: dict[str, set[str] | None] = {
    "src/precis/tools/command_parser.py": None,  # Parses the CLI input grammar.
    "src/precis/cli/eval_cmd.py": None,  # precis eval accepts legacy input.
    "src/precis/cli/repl.py": None,  # The interactive CLI retains that grammar.
    "src/precis/cli/tools.py": {"add_parser"},  # CLI help examples.
    "src/asa_bot/precis_client.py": set(),  # Legacy client API docstring.
    "src/precis/workers/executors/_sandbox_read_mcp.py": {"CLIENT_SOURCE"},
    "src/precis/skill_audit.py": set(),  # Docstrings name the old form.
    "src/precis/corrected_call.py": set(),  # Documents the captured input.
    "src/precis/errors.py": set(),  # Documents the legacy correction input.
    "src/precis/mcpd/legacy.py": None,  # Legacy input adapter.
    "src/precis/mcpd/wire.py": None,  # Legacy/wire conversion.
    "src/precis/mcpd/translate.py": None,  # Parses legacy text.
    "src/precis/mcpd/verbcall.py": None,  # Renders from legacy arguments.
    "src/precis/mcpd/renames.py": None,  # Translator's legacy key table.
    # The banner calls served only while the typed or command profile is
    # active (``server._file_kinds_call`` returns them only when
    # ``_dispatch_profile()`` is false; dispatch renders ``render_verb``
    # calls). They stay old-form while those profiles exist and go with them.
    "src/precis/server.py": {
        "_TYPED_FILE_CREATE_CALL",
        "_TYPED_FILE_LIST_CALL",
        "_typed_file_listing_call",
    },
}


class Hit(NamedTuple):
    line: int
    call: str


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _mask_legacy_fences(text: str) -> str:
    """Keep line numbers and respect the opener's delimiter and length."""
    lines = text.split("\n")
    delimiter = ""
    exempt = False
    for i, line in enumerate(lines):
        match = _FENCE.match(line)
        if match and not delimiter:
            delimiter, info = match.groups()
            exempt = "old-form" in info
        elif match and match[1].startswith(delimiter) and not match[2].strip():
            delimiter = ""
            exempt = False
        if exempt:
            lines[i] = ""
    return "\n".join(lines)


def _marked(text: str, pos: int) -> bool:
    return text[pos:].partition("\n")[0].rstrip().endswith("# old-form")


def _text_hits(text: str) -> Iterator[Hit]:
    for span in find_old_calls(text):
        if not (_marked(text, span.start) or _marked(text, span.end)):
            yield Hit(text.count("\n", 0, span.start) + 1, text[span.start : span.end])


def _constants(
    node: ast.AST, docstrings: bool, exempt: set[str]
) -> Iterator[ast.Constant]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in exempt:
        return
    if isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id in exempt for target in node.targets
    ):
        return
    doc = None
    if not docstrings and isinstance(
        node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ):
        if ast.get_docstring(node, clean=False) is not None:
            doc = node.body[0]
    if isinstance(node, ast.Constant):
        yield node
    else:
        # JoinedStr children include its constant parts and literals inside
        # interpolations. The AST has already joined adjacent literal tokens.
        for child in ast.iter_child_nodes(node):
            if child is not doc:
                yield from _constants(child, docstrings, exempt)


def _source_lines(
    node: ast.Constant, value: str, lines: list[str], offsets: set[int]
) -> dict[int, int]:
    """Map decoded call boundaries back across escapes and literal concatenation."""
    if node.lineno == node.end_lineno:
        return dict.fromkeys(offsets, node.lineno)
    raw = lines[node.lineno - 1 : node.end_lineno]
    if node.end_col_offset is not None:
        raw[-1] = raw[-1].encode()[: node.end_col_offset].decode()
    raw[0] = raw[0].encode()[node.col_offset :].decode()
    segment = "\n".join(raw)
    literal = segment.find(value)
    if literal >= 0:
        return {i: node.lineno + segment.count("\n", 0, literal + i) for i in offsets}
    # With adjacent literals, the AST discards their token boundaries. Match
    # their shared text in order. Only mapped characters can exempt a line.
    blocks = SequenceMatcher(None, value, segment).get_matching_blocks()
    return {
        i: node.lineno + segment.count("\n", 0, block.b + i - block.a)
        for i in offsets
        for block in blocks
        if block.a <= i < block.a + block.size
    }


def _python_hits(source: str, path: str, exempt: set[str]) -> Iterator[Hit]:
    lines = source.split("\n")
    for node in _constants(
        ast.parse(source, filename=path), path in DOCSTRING_SCANNED, exempt
    ):
        value = node.value
        if not isinstance(value, str):
            continue
        spans = find_old_calls(value)
        if not spans:
            continue
        physical = _source_lines(
            node, value, lines, {i for s in spans for i in (s.start, s.end - 1)}
        )
        for span in spans:
            if _marked(value, span.start) or _marked(value, span.end):
                continue
            if not any(
                lines[physical[i] - 1].rstrip().endswith("# old-form")
                for i in (span.start, span.end - 1)
                if i in physical
            ):
                yield Hit(
                    physical.get(span.start, node.lineno),
                    value[span.start : span.end]
                    if span.balanced
                    else value[span.start :].partition("\n")[0],
                )


def scan(root: Path) -> dict[str, list[Hit]]:
    found = {}
    for path in (root / "src").rglob("*"):
        if path.suffix not in DATA_SUFFIXES and path.suffix != ".py":
            continue
        name = path.relative_to(root).as_posix()
        exempt = LEGACY_INPUT_FILES.get(name, set())
        if exempt is None or not path.is_file():
            continue
        source = path.read_text(encoding="utf-8")
        if path.suffix == ".py":
            hits = list(_python_hits(source, name, exempt))
        else:
            hits = list(
                _text_hits(
                    _mask_legacy_fences(source) if path.suffix == ".md" else source
                )
            )
        if hits:
            found[name] = hits
    return found


def _diagnostic(hit: Hit) -> str:
    try:
        suggestion = translate(hit.call)
    except Untranslatable as exc:
        suggestion = f"manual conversion ({exc.reason})"
    return f"{hit.line}: {hit.call!r} -> {suggestion}"


def check(found: dict[str, list[Hit]], baseline: Path, *, write: bool = False) -> None:
    previous = (
        json.loads(baseline.read_text(encoding="utf-8")) if baseline.exists() else {}
    )
    counts = {name: len(hits) for name, hits in found.items()}
    errors = []
    for name in sorted(previous.keys() | counts.keys()):
        before, after = previous.get(name, 0), counts.get(name, 0)
        if after > before:
            errors.append(
                f"{name}: {before} -> {after}. scripts/codemod-calls run --write {name}"
            )
            errors.extend(f"  {name}:{_diagnostic(hit)}" for hit in found[name])
        elif after < before and not write:
            errors.append(
                f"{name}: {before} -> {after}. Lower the baseline with "
                "uv run python -m tests.test_old_call_form_ratchet --write"
            )
    if errors:
        raise ValueError("\n".join(errors))
    if write and counts != previous:
        baseline.write_text(
            json.dumps(counts, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


def test_old_call_form_counts_only_shrink() -> None:
    check(scan(ROOT), BASELINE)


def test_scan_and_translation(tmp_path: Path) -> None:
    old = "get(kind='paper', id='pa1')"
    new = translate(old)
    prose = f"{old}  # rejected\n{new}\n{old}  # old-form\n"
    fixtures = {
        "src/precis/data/skills/example.md": f"{prose}~~~~ old-form\n{old}\n~~~\n{old}\n~~~~\n{old}",
        "src/precis_pathway/skills/example.md": prose,
        "src/precis/data/skill-evals/example.yaml": f"answer: |\n  {old}\n  {new}",
        "src/template.j2": prose,
        "src/prompt.txt": prose,
        "src/example.py": (
            f'"""{old}"""\n'
            f'plain = "{old}"\nwire = {new!r}\n'
            'hint = f"get(kind=\'{kind}\')"\nwire_hint = f\'get {{"path": "{kind}/get"}}\'\n'
            f'pair = ("leading text "\n        "{old}")  # old-form\n'
            f'if True:\n    "{old}"\n'
            f'triple = """{old}  # old-form\n{old}"""\n'
            'multi = """get(kind="paper",\n id="pa1")"""  # old-form\n'
            f'pair = ("table.get() "  # old-form\n        "{old}")\n'
        ),
        "src/precis/tools/core.py": f'def tool():\n    """{old}"""\n',
        "src/precis/workers/executors/_sandbox_read_mcp.py": f"CLIENT_SOURCE = {old!r}\nx = {old!r}",
        "src/precis/tools/command_parser.py": f"x = {old!r}",
        "docs/history.md": old,
        "tests/example.py": f"x = {old!r}",
    }
    for name, content in fixtures.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    assert {name: [h.line for h in hits] for name, hits in scan(tmp_path).items()} == {
        "src/precis/data/skills/example.md": [1, 9],
        "src/precis_pathway/skills/example.md": [1],
        "src/precis/data/skill-evals/example.yaml": [2],
        "src/template.j2": [1],
        "src/prompt.txt": [1],
        "src/example.py": [2, 4, 9, 11, 15],
        "src/precis/tools/core.py": [2],
        "src/precis/workers/executors/_sandbox_read_mcp.py": [2],
    }
    converted = translate_text(f"{old}\n{new}")
    assert converted.text == f"{new}\n{new}"
    assert translate_text(converted.text).n_replaced == 0


def test_baseline_write_only_lowers(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.json"
    original = '{"a": 2, "gone": 1}\n'
    baseline.write_text(original, encoding="utf-8")
    hit = Hit(3, "get(kind='paper')")
    for counts in ({"a": [hit] * 3}, {"a": [hit], "new": [hit]}):
        with pytest.raises(ValueError, match="paper/get"):
            check(counts, baseline, write=True)
        assert baseline.read_text(encoding="utf-8") == original
    with pytest.raises(ValueError, match="Lower the baseline"):
        check({"a": [hit]}, baseline)
    check({"a": [hit]}, baseline, write=True)
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"a": 1}
    check({}, baseline, write=True)
    assert json.loads(baseline.read_text(encoding="utf-8")) == {}
    with pytest.raises(ValueError, match="paper/get"):
        check({"new": [hit]}, tmp_path / "missing.json", write=True)


if __name__ == "__main__":
    current = scan(ROOT)
    if sys.argv[1:] == ["--write"]:
        try:
            check(current, BASELINE, write=True)
        except ValueError as exc:
            sys.exit(str(exc))
    elif not sys.argv[1:]:
        print(
            json.dumps(
                {name: len(hits) for name, hits in current.items()},
                indent=2,
                sort_keys=True,
            )
        )
    else:
        sys.exit(f"usage: {__file__} [--write]")

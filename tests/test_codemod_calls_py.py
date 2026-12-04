"""Exercise the Python layer of the call codemod against fixtures and a miniature tree."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from codemod_calls.cli import main
from codemod_calls.emit import decode, seal_triple
from codemod_calls.pypass import PyResult, apply_py
from codemod_calls.shipped import CORE_MODULE, FULL_MODULE, in_wheel, render_module
from codemod_calls.verify import check_expression, verify_texts

CORPUS = Path(__file__).parent / "data" / "codemod_py_corpus"
CASES = sorted(p.stem for p in CORPUS.glob("*.in"))
SAMPLE = Path("src/precis/sample.py")


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


# --- the fixture corpus ---------------------------------------------------------


def test_corpus_is_complete() -> None:
    assert len(CASES) >= 20
    for name in CASES:
        assert (CORPUS / f"{name}.out").is_file(), name
        assert (CORPUS / f"{name}.issues").is_file(), name
    stems = {p.stem for p in CORPUS.iterdir()}
    assert stems == set(CASES)


@pytest.mark.parametrize("name", CASES)
def test_corpus_case(name: str) -> None:
    source = (CORPUS / f"{name}.in").read_text(encoding="utf-8")
    expected = (CORPUS / f"{name}.out").read_text(encoding="utf-8")
    reasons = (CORPUS / f"{name}.issues").read_text(encoding="utf-8").splitlines()

    result = apply_py(SAMPLE, source)
    assert result.text == expected
    assert [i.reason for i in result.issues] == reasons
    ast.parse(result.text)
    # the rewrite differs from the original only in call text
    assert verify_texts(source, result.text).problems == []
    # a second pass finds nothing more to do
    again = apply_py(SAMPLE, result.text)
    assert again.text == result.text
    assert [i.reason for i in again.issues] == reasons


def test_counts_distinguish_text_code_and_prefixes() -> None:
    source = (CORPUS / "fstring_simple.in").read_text(encoding="utf-8")
    result = apply_py(SAMPLE, source)
    assert isinstance(result, PyResult)
    assert (result.calls, result.dynamic, result.fstrings, result.prefixes) == (
        7,
        6,
        7,
        0,
    )
    prefixed = apply_py(SAMPLE, (CORPUS / "prefix.in").read_text(encoding="utf-8"))
    assert (prefixed.calls, prefixed.dynamic, prefixed.prefixes) == (5, 0, 5)


def test_legacy_input_files_are_never_rewritten() -> None:
    source = "HINT = \"get(kind='paper')\"\n"
    for name in ("src/precis/errors.py", "src/precis/mcpd/translate.py"):
        result = apply_py(Path(name), source)
        assert result.text == source
        assert result.issues == []


def test_render_verb_code_needs_a_file_that_already_depends_on_precis() -> None:
    source = (
        "def f(x):\n"
        "    a = f\"get(kind='paper', id={x!r})\"\n"
        "    return a, \"get(kind='paper', id='pa1')\"\n"
    )
    for name in ("scripts/hooks/nudge.py", "src/precis_geom/hint.py"):
        result = apply_py(Path(name), source)
        assert [i.reason for i in result.issues] == ["render_verb-unavailable"], name
        assert "render_verb" not in result.text
        assert 'get {"path": "paper/get", "id": "pa1"}' in result.text
    for name in ("src/precis/hint.py", "tests/test_hint.py"):
        assert apply_py(Path(name), source).issues == [], name
    already = "from precis.utils import x\n\n" + source
    result = apply_py(Path("scripts/hooks/nudge.py"), already)
    assert result.issues == []
    assert "from precis.mcpd.verbcall import render_verb" in result.text
    # an import under a guard or in a function does not count
    guarded = "if TYPE_CHECKING:\n    from precis.utils import x\n\n" + source
    assert [
        i.reason for i in apply_py(Path("scripts/hooks/nudge.py"), guarded).issues
    ] == ["render_verb-unavailable"]


def test_issue_offsets_are_original_lines() -> None:
    source = (
        'A = 1\nB = (\n    "x "\n    "get(view=\'toc\')"\n)\nC = "get(id=\'/x\')"\n'
    )
    result = apply_py(SAMPLE, source)
    lines = [source.count("\n", 0, issue.offset) + 1 for issue in result.issues]
    assert [i.reason for i in result.issues] == ["no-kind", "id-not-handle"]
    assert lines == [4, 6]


# --- reading and writing literals ----------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "plain",
        r"a\nb\tc\\d\'e\"f",
        r"\x41é\U0001F600\N{EM DASH}\101\7\0",
        "line\r\nbreak",
        r"trailing backslash \\",
    ],
)
def test_decode_matches_python(body: str) -> None:
    items, continuation = decode(body, raw=False, fstring=False)
    assert not continuation
    assert "".join(i.ch for i in items) == ast.literal_eval(f'"""{body}"""')


def test_decode_keeps_the_backslash_of_an_unknown_escape() -> None:
    items, _ = decode(r"unknown \d and \q", raw=False, fstring=False)
    assert "".join(i.ch for i in items) == "unknown \\d and \\q"


def test_decode_keeps_continuations_and_braces() -> None:
    items, continuation = decode("a\\\nb", raw=False, fstring=False)
    assert continuation
    assert "".join(i.ch for i in items) == "ab"
    braces, _ = decode("a{{b}}c", raw=False, fstring=True)
    assert "".join(i.ch for i in braces) == "a{b}c"
    raw, _ = decode(r"\n{x}", raw=True, fstring=False)
    assert "".join(i.ch for i in raw) == r"\n{x}"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('say "hi"', 'say "hi\\"'),
        ('a """ b', 'a ""\\" b'),
        ('"', '\\"'),
    ],
)
def test_triple_quote_sealing(body: str, expected: str) -> None:
    sealed = seal_triple(body, '"')
    assert sealed == expected
    assert ast.literal_eval(f'"""{sealed}"""') == body


def test_triple_quote_sealing_leaves_escaped_quotes() -> None:
    assert seal_triple('x\\"', '"') == 'x\\"'


# --- the equivalence check -------------------------------------------------------------


def test_check_expression_accepts_equal_and_refuses_different() -> None:
    old = "f\"get(kind='paper', id={x!r})\""
    assert check_expression(old, "f\"{render_verb('get', 'paper', id=x)}\"") is None
    # a number the old text wrote bare must stay a number, not become a string
    assert check_expression(old, "f\"{render_verb('get', 'paper', id=str(x))}\"")
    assert check_expression(old, "f\"{render_verb('get', 'draft', id=x)}\"")
    assert check_expression(old, "f\"{render_verb('get', 'paper', id=x, view='x')}\"")
    assert check_expression("\"get(kind='a')\"", '\'get {"path": "a/get"}\'') is None
    assert check_expression("\"get(kind='a')\"", '\'get {"path": "b/get"}\'')
    assert check_expression("\"get(kind='a')\"", "'get {\"path\": '")


def test_check_expression_stands_in_handles_for_ids() -> None:
    # no kind: the path comes from the handle at run time
    old = 'f"get(id={h!r})"'
    assert check_expression(old, "f\"{render_verb('get', None, id=h)}\"") is None
    prefixed = "f\"get(id='pa{n}', view='toc')\""
    new = "f\"{render_verb('get', None, id=f'pa{n}', view='toc')}\""
    assert check_expression(prefixed, new) is None


def test_check_expression_ignores_kind_in_prose() -> None:
    # "no kind=" outside the call must not make the id a number to try
    old = 'f"get(id={h!r}) resolves it (no kind=)"'
    new = "f\"{render_verb('get', None, id=h)} resolves it (no kind=)\""
    assert check_expression(old, new) is None


def test_verify_texts_flags_changes_outside_call_text() -> None:
    old = "X = 1\nHINT = \"get(kind='paper')\"\n"
    good = 'X = 1\nHINT = \'get {"path": "paper/get"}\'\n'
    assert verify_texts(old, good).problems == []
    assert verify_texts(old, good.replace("X = 1", "X = 2")).problems
    assert verify_texts(old, good + "Y = 1\n").problems
    docs = '"""get(kind=\'paper\')"""\n'
    assert verify_texts(docs, docs.replace("paper", "todo")).problems
    assert verify_texts(old, "X = 1\nHINT = 'oops'\n").problems
    code = "def f(x):\n    return f\"{render_verb('get', 'paper', id=x)}\"\n"
    original = "def f(x):\n    return f\"get(kind='paper', id={x!r})\"\n"
    assert verify_texts(original, code).problems  # render_verb is not imported
    imported = "from precis.mcpd.verbcall import render_verb\n" + code
    assert verify_texts(original, imported).problems == []


def test_verify_accepts_a_changed_string_inside_an_unchanged_fstring() -> None:
    old = "def f(ks):\n    return f\"x {', '.join(f'get(kind={k!r})' for k in ks)}\"\n"
    new = (
        "from precis.mcpd.verbcall import render_verb\n"
        "def f(ks):\n"
        "    return f\"x {', '.join(f'{render_verb(\"get\", k)}' for k in ks)}\"\n"
    )
    assert verify_texts(old, new).problems == []


# --- the commands --------------------------------------------------------------------------

HINTS = (
    "def f(pid, kind):\n"
    "    a = \"get(kind='paper', id='pa1')\"\n"
    '    b = f"get(kind={kind!r}, id={pid!r})"\n'
    "    return a, b\n"
)


def test_run_previews_writes_and_is_idempotent(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = _write(tree, "src/precis/mod.py", HINTS)
    spec = _write(tree, "tests/test_mod.py", "assert \"get(kind='paper'\" in out\n")
    legacy = _write(tree, "src/precis/errors.py", HINTS)

    assert main(["run", "--layers", "py,tests"]) == 0
    assert src.read_text(encoding="utf-8") == HINTS
    out = capsys.readouterr().out
    assert "py: files: 1, changed: 1, calls: 2, dynamic: 1, fstrings: 1" in out
    assert "tests: files: 1, changed: 1, calls: 1, dynamic: 0, fstrings: 0" in out

    assert main(["run", "--layers", "py,tests", "--write", "--no-format"]) == 0
    written = src.read_text(encoding="utf-8")
    assert "from precis.mcpd.verbcall import render_verb" in written
    assert 'get {"path": "paper/get", "id": "pa1"}' in written
    assert "render_verb('get', kind, id=pid)" in written
    assert 'get {"path": "paper/get"' in spec.read_text(encoding="utf-8")
    assert legacy.read_text(encoding="utf-8") == HINTS

    capsys.readouterr()
    before = (src.read_bytes(), spec.read_bytes())
    assert main(["run", "--layers", "py,tests", "--write", "--no-format"]) == 0
    assert "changed: 0" in capsys.readouterr().out
    assert (src.read_bytes(), spec.read_bytes()) == before


def test_layers_choose_their_directories(tree: Path) -> None:
    src = _write(tree, "src/precis/mod.py", HINTS)
    spec = _write(tree, "tests/test_mod.py", HINTS)
    # scripts take render_verb code only when they already import precis
    script = _write(tree, "scripts/tool.py", "import precis\n" + HINTS)
    shebang = _write(
        tree, "scripts/tool", "#!/usr/bin/env python3\nimport precis\n" + HINTS
    )
    shell = _write(tree, "scripts/other", "#!/bin/sh\necho \"get(kind='x')\"\n")

    assert main(["run", "--layers", "tests", "--write", "--no-format"]) == 0
    assert src.read_text(encoding="utf-8") == HINTS
    assert script.read_text(encoding="utf-8") == "import precis\n" + HINTS
    assert spec.read_text(encoding="utf-8") != HINTS

    assert main(["run", "--layers", "py", "--write", "--no-format"]) == 0
    assert src.read_text(encoding="utf-8") != HINTS
    assert script.read_text(encoding="utf-8") != "import precis\n" + HINTS
    assert "render_verb" in shebang.read_text(encoding="utf-8")
    assert shell.read_text(encoding="utf-8").endswith("get(kind='x')\"\n")


def test_check_lists_sites_it_cannot_convert(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tree,
        "src/precis/mod.py",
        "A = 1\nB = \"get(id='/x')\"\nC = f\"get(kind='paper', view={a}{b})\"\n",
    )
    assert main(["check", "--layers", "py"]) == 1
    out = capsys.readouterr().out
    assert "src/precis/mod.py:2: id-not-handle:" in out
    assert "src/precis/mod.py:3: fstring-expr:adjacent fields:" in out
    assert "unknown: 2" in out
    # a known list silences the sites (matched by path, reason and source)
    lines = [line for line in out.splitlines() if line.startswith("src/")]
    known = tree / "known.txt"
    known.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert main(["check", "--layers", "py", "--known", str(known)]) == 0


def test_python_files_need_a_python_layer(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tree, "src/precis/mod.py", HINTS)
    assert main(["run", "src/precis/mod.py"]) == 2
    assert "--layers py or tests" in capsys.readouterr().err
    assert main(["run", "--layers", "nope"]) == 2
    assert main(["run", "--layers", "tests", "src/precis/mod.py"]) == 2
    assert "not a Python file" in capsys.readouterr().err
    assert main(["run", "--layers", "py", "src/precis/mod.py"]) == 0


def test_write_sorts_the_import_and_formats(tree: Path) -> None:
    path = _write(
        tree,
        "src/precis/mod.py",
        "import os\nfrom precis.errors import PrecisError\n\n"
        "def f(x):\n    return f\"get(kind='paper', id={x!r})\", os, PrecisError\n",
    )
    assert main(["run", "--layers", "py", "--write"]) == 0
    assert (
        subprocess.run(
            [sys.executable, "-m", "ruff", "format", "--check", str(path)],
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )
    text = path.read_text(encoding="utf-8")
    assert text.index("precis.errors") < text.index("precis.mcpd.verbcall")


def test_write_drops_the_emitters_extra_parentheses(tree: Path) -> None:
    path = _write(
        tree,
        "src/precis/mod.py",
        # a quoted placeholder becomes str((a or b)) before formatting
        "def f(a, b):\n    return f\"get(kind='paper', id='{a or b}')\"\n",
    )
    assert main(["run", "--layers", "py", "--write"]) == 0
    lint = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--select", "UP034", str(path)],
        check=False,
        capture_output=True,
    )
    assert lint.returncode == 0, lint.stdout
    assert "render_verb" in path.read_text(encoding="utf-8")


def test_verify_compares_with_a_base_tree(
    tree: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tree / "work", "src/precis/mod.py", HINTS)
    _write(tree / "work", "src/precis/docs.py", '"""get(kind=\'paper\')"""\n')
    shutil.copytree(tree / "work", tree / "base")
    monkeypatch.chdir(tree / "work")

    assert main(["run", "--layers", "py", "--write", "--no-format"]) == 0
    capsys.readouterr()
    assert main(["verify", "--base", str(tree / "base")]) == 0
    assert "mismatches: 0" in capsys.readouterr().out

    mod = tree / "work/src/precis/mod.py"
    wrong = mod.read_text(encoding="utf-8").replace("paper/get", "draft/get")
    mod.write_text(wrong, encoding="utf-8")
    assert main(["verify", "--base", str(tree / "base")]) == 1
    assert "src/precis/mod.py:2: mismatch:" in capsys.readouterr().out

    mod.write_text(
        wrong.replace("draft/get", "paper/get") + "X = 1\n", encoding="utf-8"
    )
    assert main(["verify", "--base", str(tree / "base")]) == 1
    mod.write_text(wrong.replace("draft/get", "paper/get"), encoding="utf-8")
    docs = tree / "work/src/precis/docs.py"
    docs.write_text('"""changed"""\n', encoding="utf-8")
    capsys.readouterr()
    assert main(["verify", "--base", str(tree / "base")]) == 1
    assert "mismatch: a docstring changed" in capsys.readouterr().out


def test_verify_defaults_to_git_head(tree: Path) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=tree, env=env, check=True, capture_output=True
        )

    _write(tree, "src/precis/mod.py", HINTS)
    git("init", "-q")
    git("add", "-A")
    git("-c", "commit.gpgsign=false", "commit", "-q", "-m", "base")
    assert main(["run", "--layers", "py", "--write", "--no-format"]) == 0
    assert main(["verify"]) == 0
    mod = tree / "src/precis/mod.py"
    mod.write_text(
        mod.read_text(encoding="utf-8").replace("return a, b", "return b, a"),
        encoding="utf-8",
    )
    assert main(["verify"]) == 1


# --- which module a file imports render_verb from -----------------------------------------

_CORE_IMPORT = "from precis.utils.callform import render_verb"
_FULL_IMPORT = "from precis.mcpd.verbcall import render_verb"
_DYNAMIC = 'def f(pid, kind):\n    return f"get(kind={kind!r}, id={pid!r})"\n'


@pytest.mark.parametrize(
    "name",
    [
        "src/precis/store/_refs_ops.py",  # the store ratchet forbids precis.mcpd
        "src/precis/store/types.py",
        "src/precis/finding_id.py",  # a shipped single file
        "src/precis/pcb/inspection.py",  # shipped directories
        "src/precis/pcb/currents.py",
        "src/precis/structure/pair_check.py",
        "src/precis/utils/callform.py",  # the core itself ships
    ],
)
def test_store_and_wheel_files_import_the_core(name: str, tree: Path) -> None:
    assert render_module(Path(name)) == CORE_MODULE
    result = apply_py(Path(name), _DYNAMIC)
    assert result.issues == []
    assert _CORE_IMPORT in result.text
    assert FULL_MODULE not in result.text
    assert verify_texts(_DYNAMIC, result.text, Path(name)).problems == []
    # the import stays idempotent, from either module
    assert apply_py(Path(name), result.text).text == result.text


@pytest.mark.parametrize(
    "name",
    [
        "src/precis/server.py",
        "src/precis/utils/http.py",  # precis.utils is not the wheel's utils
        "src/precis/pcb/review.py",  # excluded from the wheel
        "src/precis/pcb/catalog.py",
        "src/precis/structure/importers/fetch.py",
        "src/precis/runtime/dispatch.py",
        "src/precis/storefront.py",  # a prefix of the name is not the store
        "tests/test_hint.py",
    ],
)
def test_other_files_import_the_full_renderer(name: str, tree: Path) -> None:
    assert render_module(Path(name)) == FULL_MODULE
    result = apply_py(Path(name), _DYNAMIC)
    assert result.issues == []
    assert _FULL_IMPORT in result.text
    assert CORE_MODULE not in result.text
    assert verify_texts(_DYNAMIC, result.text, Path(name)).problems == []


def test_errors_py_is_shipped_and_takes_the_core() -> None:
    # hand layer: the codemod skips the file (a legacy-input file), the rule holds
    assert render_module(Path("src/precis/errors.py")) == CORE_MODULE


def test_the_wheel_set_is_the_one_the_wheel_test_scans() -> None:
    from tests.workspaces import test_geom_wheel_imports as wheel

    for path in wheel._iter_files():
        relative = path.relative_to(wheel._ROOT)
        if relative.suffix == ".py" and relative.parts[0] == "src":
            assert in_wheel(relative), relative


def test_a_store_file_cannot_keep_the_full_import(tree: Path) -> None:
    store = Path("src/precis/store/_x_ops.py")
    old = "def f(pid):\n    return f\"get(kind='paper', id={pid!r})\"\n"
    code = "def f(pid):\n    return f\"{render_verb('get', 'paper', id=pid)}\"\n"
    assert verify_texts(old, _CORE_IMPORT + "\n" + code, store).problems == []
    problems = verify_texts(old, _FULL_IMPORT + "\n" + code, store).problems
    assert [p.message for p in problems] == [
        f"{FULL_MODULE} is not importable here; use {CORE_MODULE}"
    ]
    # the same text is fine where precis.mcpd is importable
    other = Path("src/precis/server.py")
    assert verify_texts(old, _FULL_IMPORT + "\n" + code, other).problems == []


def test_a_store_call_that_needs_the_handle_table_stays_as_written(tree: Path) -> None:
    """``get(id=<handle>)`` names no kind: only the full renderer can find it."""
    source = 'def f(pid):\n    return f"get(id={pid!r})"\n'
    store = apply_py(Path("src/precis/store/_x_ops.py"), source)
    assert store.text == source
    assert [i.reason.split(":")[0] for i in store.issues] == ["verify-failed"]
    full = apply_py(Path("src/precis/server.py"), source)
    assert _FULL_IMPORT in full.text and full.issues == []


# --- args={...} fragments in the text of a string --------------------------------------------


def _frag(source: str, path: str = "src/precis/sample.py") -> PyResult:
    """The prose pass over ``source``; every rewrite is proved and idempotent."""
    result = apply_py(Path(path), source, prose=True)
    ast.parse(result.text)
    assert verify_texts(source, result.text).problems == []
    again = apply_py(Path(path), result.text, prose=True)
    assert again.text == result.text
    assert again.prose == 0
    return result


def _value(text: str) -> str:
    """The string a module's one assignment ``X = <string>`` holds."""
    node = ast.parse(text).body[-1]
    assert isinstance(node, ast.Assign)
    return (
        ast.literal_eval(node.value)
        if not isinstance(node.value, ast.JoinedStr)
        else ""
    )


def test_fragments_are_flattened_only_with_prose() -> None:
    source = "X = \"increase args={'budget': N}\"\n"
    assert apply_py(SAMPLE, source).text == source
    result = _frag(source)
    assert _value(result.text) == 'increase "budget": "<N>"'
    assert (result.calls, result.prose, result.issues) == (0, 1, [])


@pytest.mark.parametrize(
    ("source", "flat"),
    [
        # the enclosing quote: single, double, triple, and one that holds both
        ("X = \"pass args={'doi': …}\"", 'pass "doi": "<doi>"'),
        ("X = 'pass args={\"doi\": 1}'", 'pass "doi": 1'),
        ("X = '''pass args={'page': 1}\nnext'''", 'pass "page": 1\nnext'),
        ("X = 'it\\'s args={\"a\": 1}'", 'it\'s "a": 1'),
        ('X = "say \\"hi\\" args={\'a\': true}"', 'say "hi" "a": true'),
        # several fragments, nested values, a bare identifier, an ellipsis
        ("X = \"args={'a': 1, 'b': ...}\"", '"a": 1, "b": "<b>"'),
        ("X = \"args={'a': 1} or args={'b': [1, 2]}\"", '"a": 1 or "b": [1, 2]'),
        (
            "X = \"args={'where': {'k': 'v'}, 'limit': N}\"",
            '"where": {"k": "v"}, "limit": "<N>"',
        ),
        ("X = \"args={'a': 1,}\"", '"a": 1'),
        # no space and a space before the brace are both prose
        ("X = \"(args={'a': 1})\"", '("a": 1)'),
        # a comma in the text around it, adjacent literals joined
        (
            "X = (\"pass args={'doi': …}, \" \"args={'arxiv': …}\")",
            'pass "doi": "<doi>", "arxiv": "<arxiv>"',
        ),
        # the fragment spans two literals
        ('X = ("widen args={\'budget\': " "N} now")', 'widen "budget": "<N>" now'),
    ],
)
def test_fragment_flattening(source: str, flat: str) -> None:
    result = _frag(source + "\n")
    assert result.issues == []
    assert result.prose >= 1
    assert _value(result.text) == flat


def test_fragment_keeps_braces_and_fields_of_an_fstring() -> None:
    source = (
        "def f(raw, n, cur):\n"
        "    a = f\"args={{'budget': {raw!r}}}: must be {n} (tokens)\"\n"
        "    b = f\"args={{'limit': {n:>3}}} and {{x}}\"\n"
        "    c = f\"args={{'page': 1, 'where': {{'k': {n}}}}}\"\n"
        "    return a, b, c\n"
    )
    result = _frag(source)
    assert result.issues == []
    assert result.prose == 3
    tree = ast.parse(result.text)
    texts = [ast.unparse(n.value) for n in ast.walk(tree) if isinstance(n, ast.Assign)]
    # a repr field becomes JSON, so the text reads as the flat pairs it describes
    assert "{json.dumps(raw, ensure_ascii=False, default=str)}" in texts[0]
    assert "{n}" in texts[0] and "args=" not in texts[0]
    assert "{n:>3}" in texts[1] and "{{x}}" in texts[1]
    assert '"where": {{"k": {n}}}' in texts[2]
    assert "{cur" not in result.text


def test_fragment_across_an_fstring_part_boundary() -> None:
    source = (
        "def f(n):\n"
        "    return (\"increase args={'budget': \"\n"
        '            f"{n}"\n'
        '            "} to widen")\n'
    )
    result = _frag(source)
    assert result.issues == []
    assert "args=" not in result.text
    assert '"budget": {n}' in result.text
    assert "to widen" in result.text


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        # a top-level key the call form renames or reserves
        ("X = \"args={'title': 'x'}\"", "prose-rename"),
        ("X = \"args={'q': …}\"", "prose-rename"),
        # not a dict literal
        ("X = \"args={'a'|'b'}\"", "prose-args"),
        ("X = \"args={'a'/'b'}\"", "prose-args"),
        ('X = "args={...}"', "prose-args"),
        ("X = \"args={'a', 'b'}\"", "prose-args"),
        ("X = \"args={'a': 1, 'a': 2}\"", "prose-args"),
        ("X = \"args={'a': (1, 2)}\"", "prose-args"),
        # a key that is an f-string field
        ('X = f"args={{{k!r}: 1}}"', "prose-args"),
        # a comment, an unclosed or split dict
        ("X = \"args={'a': 1  # why\\n}\"", "prose-args"),
        ("X = \"args={'a': \"", "prose-args"),
        ('X = "args={\'a\': " + str(n) + "}"', "prose-args"),
    ],
)
def test_fragments_it_cannot_flatten_are_reported(source: str, reason: str) -> None:
    source += "\n"
    result = apply_py(SAMPLE, source, prose=True)
    assert result.text == source
    assert [i.reason for i in result.issues] == [reason]
    assert result.issues[0].source.startswith("args={")
    assert result.prose == 0


def test_a_call_inside_a_fragment_value_keeps_the_fragment() -> None:
    source = "X = \"args={'next': \\\"get(kind='paper')\\\"}\"\n"
    result = apply_py(SAMPLE, source, prose=True)
    assert [i.reason for i in result.issues] == ["prose-args"]
    assert "args={" in result.text
    assert 'get {"path": "paper/get"}' in result.text


def test_fragments_in_blocked_contexts_are_reported() -> None:
    source = (
        "A = r\"raw args={'a': 1}\"\n"
        "B = \"fmt args={'a': 1}\" % ()\n"
        "C = \"fmt args={{'a': 1}}\".format()\n"
        "D = re.compile(\"args={'a': 1}\")\n"
    )
    result = apply_py(SAMPLE, source, prose=True)
    assert result.text == source
    assert [i.reason for i in result.issues] == [
        "prose-args:raw-string",
        "prose-args:percent-format",
        "prose-args:format-string",
        "prose-args:regex-argument",
    ]


def test_fragments_beside_a_call_and_inside_one() -> None:
    source = (
        "A = \"get(kind='paper', id='pa1'); or args={'page': 2}\"\n"
        "B = \"put(kind='todo', args={'page': 2}, text='x')\"\n"
        "C = \"get(kind='paper', args={\"\n"
    )
    result = apply_py(SAMPLE, source, prose=True)
    ast.parse(result.text)
    lines = result.text.splitlines()
    assert lines[0] == 'A = \'get {"path": "paper/get", "id": "pa1"}; or "page": 2\''
    # the call owns its own args dict; the open call is reported, not flattened
    assert "args=" not in lines[1]
    assert lines[2] == source.splitlines()[2]
    assert [i.reason for i in result.issues] == ["open-call"]
    assert (result.calls, result.prose) == (2, 1)
    assert verify_texts(source, result.text).problems == []


def test_docstrings_and_comments_hold_fragments_untouched() -> None:
    source = (
        '"""Pass args={\'budget\': N}."""\n\n\n'
        "def f():\n"
        '    """Or args={\'limit\': 5}."""\n'
        "    # args={'x': 1}\n"
        "    return 1\n"
    )
    result = apply_py(SAMPLE, source, prose=True)
    assert result.text == source
    assert result.issues == []


def test_fragments_keep_legacy_input_files() -> None:
    source = "HINT = \"pass args={'budget': N}\"\n"
    for name in ("src/precis/errors.py", "tests/test_command_parser.py"):
        result = apply_py(Path(name), source, prose=True)
        assert (result.text, result.prose, result.issues) == (source, 0, [])
    assert apply_py(Path("tests/test_hint.py"), source, prose=True).prose == 1


def test_fragments_need_no_render_verb() -> None:
    source = "HINT = \"pass args={'budget': N}\"\n"
    result = apply_py(Path("scripts/hooks/nudge.py"), source, prose=True)
    assert result.prose == 1 and result.issues == []
    assert "render_verb" not in result.text


def test_check_expression_reads_fragments_as_flat_pairs() -> None:
    old = "f\"pass args={{'cursor': {c!r}, 'n': {n}}}\""
    flat = (
        'f\'pass "cursor": {json.dumps(c, ensure_ascii=False, default=str)}, "n": {n}\''
    )
    assert check_expression(old, flat) is None
    # a repr is not JSON: single quotes where the pairs have double quotes
    assert check_expression(old, 'f\'pass "cursor": {c!r}, "n": {n}\'')
    assert check_expression(old, flat.replace(', "n": {n}', ""))
    assert check_expression(old, flat.replace("{n}", '"x"'))


def test_run_prose_flattens_fragments_and_counts_them(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "A = \"pass args={'budget': N}\"\nB = \"args={'a'|'b'}\"\n"
    src = _write(tree, "src/precis/mod.py", text)
    spec = _write(tree, "tests/test_mod.py", "assert \"args={'budget': 5}\" in out\n")
    legacy = _write(tree, "src/precis/errors.py", text)

    assert main(["run", "--layers", "py,tests"]) == 0
    assert "prose: 0" in capsys.readouterr().out

    assert main(["run", "--layers", "py,tests", "--prose"]) == 1
    out = capsys.readouterr().out
    assert (
        "py: files: 1, changed: 1, calls: 0, dynamic: 0, fstrings: 0, prefixes: 0, prose: 1, judgment: 1"
        in out
    )
    assert (
        "tests: files: 1, changed: 1, calls: 0, dynamic: 0, fstrings: 0, prefixes: 0, prose: 1"
        in out
    )
    assert "src/precis/mod.py:2: prose-args:" in out

    assert (
        main(["run", "--layers", "py,tests", "--prose", "--write", "--no-format"]) == 1
    )
    capsys.readouterr()
    assert (
        _value(src.read_text(encoding="utf-8").split("\n", 1)[0])
        == 'pass "budget": "<N>"'
    )
    assert spec.read_text(encoding="utf-8") == "assert '\"budget\": 5' in out\n"
    assert legacy.read_text(encoding="utf-8") == text

    before = (src.read_bytes(), spec.read_bytes())
    assert (
        main(["run", "--layers", "py,tests", "--prose", "--write", "--no-format"]) == 1
    )
    assert "changed: 0" in capsys.readouterr().out
    assert (src.read_bytes(), spec.read_bytes()) == before


def test_repr_fields_become_json_and_the_module_imports_json() -> None:
    source = "def f(raw):\n    return f\"args={{'budget': {raw!r}}}: bad\"\n"
    result = _frag(source)
    assert result.issues == []
    assert result.text.startswith("import json\n")
    assert "json.dumps(raw, ensure_ascii=False, default=str)" in result.text
    have = "import os\nimport json\n\n" + source
    assert _frag(have).text.count("import json") == 1
    # the rendered text is the flat pair JSON writes, whatever the value
    namespace: dict[str, object] = {}
    exec(compile(result.text, "<flat>", "exec"), namespace)
    render = namespace["f"]
    assert callable(render)
    assert render("it's") == '"budget": "it\'s": bad'
    assert render(5) == '"budget": 5: bad'
    assert render(["a"]) == '"budget": ["a"]: bad'
    # a value JSON cannot encode still renders: an error message never raises
    assert render(Path("/tmp/x")) == '"budget": "/tmp/x": bad'


def test_repr_fields_refuse_where_json_is_not_the_stdlib_module() -> None:
    source = (
        "json = object()\n\n\n"
        "def f(raw):\n"
        "    return f\"args={{'budget': {raw!r}}}: bad\"\n"
    )
    result = apply_py(SAMPLE, source, prose=True)
    assert result.text == source
    assert [i.reason for i in result.issues] == ["prose-args:json-name-clash"]
    # a field without a repr needs no json
    plain = source.replace("{raw!r}", "{raw}")
    assert apply_py(SAMPLE, plain, prose=True).prose == 1


def test_a_function_local_import_of_json_does_not_block_the_flat_pairs() -> None:
    source = (
        "def g():\n    import json\n\n    return json.dumps(1)\n\n\n"
        "def f(raw):\n    return f\"args={{'budget': {raw!r}}}: bad\"\n"
    )
    result = _frag(source)
    assert result.issues == []
    assert result.text.startswith("import json\n")


def test_other_conversions_keep_their_field() -> None:
    source = "def f(raw, n):\n    return f\"args={{'a': {raw!s}, 'b': {n:>4}}}\"\n"
    result = apply_py(SAMPLE, source, prose=True)
    assert result.prose == 1
    assert "{raw!s}" in result.text and "{n:>4}" in result.text
    assert "json" not in result.text
    # a repr with a format spec cannot become JSON: the proof refuses the rewrite
    spec = "def f(n):\n    return f\"args={{'b': {n!r:>4}}}\"\n"
    refused = apply_py(SAMPLE, spec, prose=True)
    assert refused.text == spec
    assert [i.reason.split(":")[0] for i in refused.issues] == ["verify-failed"]


@pytest.mark.parametrize(
    ("assertion", "flat"),
    [
        ("args={'block'", '"block"'),
        ('args={"quest"', '"quest"'),
        ("args={'trace':", '"trace":'),
        ("args={'trace': ", '"trace": '),
        ("args={'a': 1, 'b'", '"a": 1, "b"'),
        ("args={'under': 'me1'", '"under": "me1"'),
        ("args={'a': 1,", '"a": 1,'),
    ],
)
def test_a_test_asserting_the_start_of_a_fragment_is_flattened(
    assertion: str, flat: str
) -> None:
    source = f"def test_x(out):\n    assert {assertion!r} in out\n"
    result = _frag(source, "tests/test_hint.py")
    assert result.issues == []
    assert ast.literal_eval(result.text.split("assert ")[1].split(" in out")[0]) == flat
    # a source file's unclosed fragment may be split across expressions: reported
    kept = apply_py(SAMPLE, source, prose=True)
    assert kept.text == source
    assert [i.reason for i in kept.issues] == ["prose-args"]


def test_an_unclosed_fragment_that_cannot_be_flattened_is_reported_in_tests() -> None:
    source = "A = \"args={'a': {'b'\"\nB = \"args={'q'\"\nC = \"args={\"\n"
    result = apply_py(Path("tests/test_hint.py"), source, prose=True)
    assert result.text == source
    assert [i.reason for i in result.issues] == [
        "prose-args",
        "prose-rename",
        "prose-args",
    ]


def test_the_web_console_tests_feed_old_form_text_and_keep_it() -> None:
    source = "ARGS = \"args={'under': 'me1'}\"\n"
    result = apply_py(Path("tests/precis_web/test_routes.py"), source, prose=True)
    assert (result.text, result.prose, result.issues) == (source, 0, [])

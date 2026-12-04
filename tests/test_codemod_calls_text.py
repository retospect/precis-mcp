"""Exercise the text cutover commands against a miniature working tree."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from codemod_calls.cli import main


@pytest.fixture(autouse=True)
def _working_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _write(name: str, text: str) -> Path:
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_mixed_markdown_is_idempotent(capsys: pytest.CaptureFixture[str]) -> None:
    original = (
        "Read `get(kind='memory', id='me1')` or search {\"t\": \"paper\"}.\n"
        "~~~python\nput(kind='memory',  # why\n    text='résumé')  # rejected\n~~~\n"
        "| action | `get(kind='paper')` |\n"
        "get(kind='todo')  # old-form\n"
        "```python old-form\nget(kind='gripe')\nget()\n```\n"
    )
    path = _write("src/precis/data/skills/example.md", original)
    expected = (
        'Read `get {"path": "memory/get", "id": "me1"}` or search {"t": "paper"}.\n'
        '~~~python\ncreate {"path": "memory/put", "text": "résumé"}  # why  # rejected\n~~~\n'
        '| action | `get {"path": "paper/get"}` |\n'
        "get(kind='todo')  # old-form\n"
        "```python old-form\nget(kind='gripe')\nget()\n```\n"
    )

    assert main(["run", "--layers", "text"]) == 0
    assert path.read_text(encoding="utf-8") == original
    assert main(["run", "--write"]) == 0
    assert path.read_text(encoding="utf-8") == expected

    capsys.readouterr()
    assert main(["plan", str(path)]) == 0
    assert "mechanical: 0" in capsys.readouterr().out
    assert main(["run", "--write"]) == 0
    assert path.read_bytes() == expected.encode()


def test_judgment_sites_are_atomic(capsys: pytest.CaptureFixture[str]) -> None:
    nested = """put(kind='memory', text='try get(kind="paper")')"""
    table = r"| query | `search(kind='paper', q='a\|b')` |"
    original = f"{nested} and get(kind='todo')\n{table}\n"
    path = _write("docs/usage.md", original)

    assert main(["plan", str(path)]) == 0
    plan = capsys.readouterr().out
    assert "mechanical: 1" in plan
    assert "judgment: 2" in plan
    assert "docs/usage.md:1: nested-call:" in plan
    assert "docs/usage.md:2: pipe-in-table:" in plan
    assert main(["run", "--write"]) == 1
    assert (
        path.read_text(encoding="utf-8")
        == f'{nested} and get {{"path": "todo/get"}}\n{table}\n'
    )


def test_skill_checks_each_new_example_and_batch(
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = (
        'get {"calls": [{"path": "paper/get"}, {"path": "todo/get"}]} and search {"q": "x"}\n'
        'get {"path": "paper/get"} and create {"id": "me1"}\n'
        'search {"q": }\n'
        'get {"calls": [{"path": "paper/get"}, {"id": "pa1"}]}\n'
        'get {"calls": [], "path": "paper/get"}\n'
        "create {broken}  # old-form\n"
        "```old-form\nget {}\n```\n"
    )
    path = _write("src/precis/data/skills/example.md", original)
    assert main(["check", str(path)]) == 1
    diagnostics = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith(f"{path}:")
    ]
    assert len(diagnostics) == 4
    for line, number in zip(diagnostics, (2, 3, 4, 5), strict=True):
        assert line.startswith(f"{path}:{number}: invalid-example:")
    assert path.read_text(encoding="utf-8") == original


def test_prose_only_flattens_complete_literal_inline_args() -> None:
    literal = """`args={'under': 'tn1', 'values': [1, True]}`"""
    flattened = """`"under": "tn1", "values": [1, true]`"""
    original = (
        f"Pass {literal} here.\n"
        "Raw args={'under': 'tn1'} and `kind='paper'` stay.\n"
        "```text\n"
        f"{literal}\n"
        "```\n"
        f"{literal} # old-form\n"
    )
    path = _write("src/precis_pathway/skills/example.md", original)
    assert main(["run", "--write"]) == 0
    assert path.read_text(encoding="utf-8") == original
    assert main(["run", "--write", "--prose"]) == 0
    assert path.read_text(encoding="utf-8") == original.replace(literal, flattened, 1)


def test_prose_lowers_placeholders_and_json_booleans() -> None:
    path = _write(
        "src/precis/data/skills/example.md",
        "Use `args={'limit_hint': <count>, 'target': item_id, 'note': ..., 'enabled': true}`.\n",
    )
    assert main(["run", "--write", "--prose"]) == 0
    assert path.read_text(encoding="utf-8") == (
        'Use `"limit_hint": "<count>", "target": "<item_id>", "note": "<note>", "enabled": true`.\n'
    )


@pytest.mark.parametrize(
    "span",
    [
        "args={'x': fn()}",
        "args={'x': 1, 'x': 2}",
        "args={1: 'x'}",
        "args={'x': }",
        "args={'path': '/tmp/out'}",
    ],
)
def test_ambiguous_prose_never_loses_information(span: str) -> None:
    original = f"Pass `{span}` here.\n"
    path = _write("README.md", original)
    assert main(["run", "--write", "--prose"]) == 1
    assert path.read_text(encoding="utf-8") == original


def test_prose_skips_args_spans_inside_refused_calls() -> None:
    outer = """put(text="pass `args={'under': 'tn1'}`")"""
    path = _write("src/precis/data/skills/example.md", outer + "\n")
    assert main(["run", "--write", "--prose"]) == 1
    assert path.read_text(encoding="utf-8") == outer + "\n"


def test_yaml_examples_preserve_structure_and_decoded_values() -> None:
    original = (
        "steps:\n"
        "  - verb: get\n"
        "    kind: paper\n"
        "    args: {id: pa1}\n"
        "fake:\n"
        "  answer: Use get(kind='paper', id='pa1') here.\n"
        "  quoted: \"Try get(kind='memory') now.\"\n"
        "  block: |-\n"
        "    First get(kind='todo')\n"
        "    then finish.\n"
    )
    path = _write("src/precis/data/skill-evals/example.yaml", original)
    assert main(["run", "--write"]) == 0
    converted = path.read_bytes()
    assert yaml.safe_load(converted) == {
        "steps": [{"verb": "get", "kind": "paper", "args": {"id": "pa1"}}],
        "fake": {
            "answer": 'Use get {"path": "paper/get", "id": "pa1"} here.',
            "quoted": 'Try get {"path": "memory/get"} now.',
            "block": 'First get {"path": "todo/get"}\nthen finish.',
        },
    }
    assert main(["run", "--write"]) == 0
    assert path.read_bytes() == converted


def test_scope_limits_default_discovery() -> None:
    in_scope = [
        ".claude/agents/assistant.md",
        ".claude/fleet/prompt",
        ".devin/workflows/example.md",
        ".kimi-code/AGENTS.md",
        "docs/runbooks/example.md",
        "deploy/roles/example/templates/prompt.j2",
        "examples/hexfold/README.md",
        "src/precis/data/prompts/example.txt",
    ]
    excluded = [
        "docs/backlog/example.md",
        "docs/papers/example.md",
        "docs/roadmap.md",
        "docs/runbooks/INDEX.md",
        "docs/codebase-map.md",
        "docs/repo-dev-start-page.md",
        "pres/example.md",
        "bench/observational/example.md",
        "bench/results/example.md",
        "src/precis/example.py",
        "src/precis/example.sql",
        "scripts/codemod_calls/example.md",
    ]
    old = "get(kind='paper')\n"
    for path in in_scope + excluded:
        _write(path, old)
    assert main(["run", "--layers", "text", "--write"]) == 0
    for path in in_scope:
        assert (
            Path(path).read_text(encoding="utf-8") == 'get {"path": "paper/get"}\n'
        ), path
    for path in excluded:
        assert Path(path).read_text(encoding="utf-8") == old, path


def test_known_sites_are_counted_and_scoped(capsys: pytest.CaptureFixture[str]) -> None:
    path = _write("docs/usage.md", "get() and get()\n")
    assert main(["check", "--layers", "text"]) == 1
    sites = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith(f"{path}:1:")
    ]
    assert len(sites) == 2
    assert sites[0] == sites[1]
    known = _write("known.txt", sites[0] + "\n")
    assert main(["check", "--known", str(known)]) == 1
    known.write_text("\n".join(sites) + "\n", encoding="utf-8")
    assert main(["check", "--known", str(known)]) == 0
    _write("docs/elsewhere.md", "get()\n")
    assert main(["check", "--known", str(known)]) == 1


def test_known_report_survives_collapsed_multiline_calls(
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _write("docs/usage.md", "get(\n  kind='todo'\n)\n\nget()\n")
    assert main(["check", "--layers", "text"]) == 1
    before = capsys.readouterr().out
    assert f"{path}:5: empty-call:" in before
    known = _write("mcpd-coord/reports/untranslatable.txt", before)

    assert main(["run", "--layers", "text", "--write", "--known", str(known)]) == 0
    assert path.read_text(encoding="utf-8") == 'get {"path": "todo/get"}\n\nget()\n'
    capsys.readouterr()
    assert main(["check", "--layers", "text", "--known", str(known)]) == 0
    after = capsys.readouterr().out
    assert f"{path}:3: empty-call:" in after
    assert "unknown: 0" in after


def test_batches_excludes_owned_files(capsys: pytest.CaptureFixture[str]) -> None:
    owned = _write("src/precis/data/skills/owned.md", "get()\n")
    available = _write("src/precis/data/skills/available.md", "get()\n")
    mechanical = _write(
        "src/precis/data/skills/mechanical.md",
        "put(kind='gripe', text='args= in the example')\n"
        "```old-form\nuse args= with `put`\n```\n",
    )
    exclusions = _write("owned.txt", f"{owned}\n")
    assert main(["batches", "--exclude", str(exclusions)]) == 0
    report = capsys.readouterr().out
    assert str(available) in report
    assert str(owned) not in report
    assert str(mechanical) not in report


def test_subdirectory_cannot_make_exempt_readme_a_root_doc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Path(".git").mkdir()
    old = "get(kind='memory')\n"
    path = _write("docs/backlog/README.md", old).absolute()
    monkeypatch.chdir(path.parent)
    assert main(["run", "--write"]) == 2
    assert path.read_text(encoding="utf-8") == old


def test_known_unbalanced_site_includes_the_fragment(
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _write("CLAUDE.md", "get(kind='paper'\n")
    assert main(["check"]) == 1
    before = capsys.readouterr().out
    assert "get(kind='paper'" in before
    known = _write("known.txt", before)
    path.write_text("get(kind='memory'\n", encoding="utf-8")
    assert main(["check", "--known", str(known)]) == 1


def test_html_jinja_keeps_dynamic_calls_and_attributes_intact() -> None:
    dynamic = "get(kind='paper', id='{{ handle }}')"
    attribute = "title=\"get(kind='memory')\""
    original = (
        f"<span {attribute}>{dynamic}</span>\r\n<code>get(kind='todo')</code>\r\n"
    )
    path = _write("src/precis_web/templates/example.html.j2", original)
    assert main(["run", "--write"]) == 1
    assert (
        path.read_bytes()
        == original.replace("get(kind='todo')", 'get {"path": "todo/get"}').encode()
    )


def test_py_layer_leaves_text_files_alone() -> None:
    path = _write("README.md", "get(kind='paper')\n")
    assert main(["run", "--layers", "py", "--write"]) == 0
    assert path.read_text(encoding="utf-8") == "get(kind='paper')\n"


def test_unknown_layer_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    path = _write("README.md", "get(kind='paper')\n")
    assert main(["run", "--layers", "sql", "--write"]) == 2
    assert "sql" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == "get(kind='paper')\n"

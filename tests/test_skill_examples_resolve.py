"""Resolve the examples an assistant reads, without invoking a live handler."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from mcp_dispatch import check
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from precis.mcpd.host import get_host
from tests._mcpd import calls_in, run_example
from tests._mcpd_drycall import DryCall
from tests._skill_roots import ROOT, skill_files

EVALS = ROOT / "src/precis/data/skill-evals"


def _file_id(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


class _ResolutionOnly(DryCall):
    """Stop once the bound wrapper forwards. Handler routing has its own tests."""

    supplied: frozenset[str] | None = None

    def verb(self, verb: str, kind: str, /, **flat: Any) -> str:
        return "ok"


def _problems(
    text: str, where: str, *, scalar_source: str = "", first_line: int = 1
) -> Iterator[str]:
    examples = calls_in(text)
    dry = _ResolutionOnly()
    cursor = 0
    while True:
        try:
            example = next(examples, None)
        except ValueError as exc:
            yield f"{where}:{first_line}: {exc}"
            return
        if example is None:
            return
        start, end = example.span
        shown = text[start:end]
        # A YAML scalar may fold several physical lines or unescape quotes.
        # Locate the call in its source spelling, falling back to the scalar.
        line = example.line
        if scalar_source:
            pos = scalar_source.find(shown, cursor)
            line = first_line
            if pos >= 0:
                cursor = pos + len(shown)
                line += scalar_source.count("\n", 0, pos)
        outcome = run_example(example, dry=dry)
        if outcome.is_error != example.rejected:
            reason = (
                outcome.text.splitlines()[0]
                if outcome.is_error
                else "marked # rejected but resolves"
            )
            yield f"{where}:{line}: {shown} — {reason}"


@pytest.fixture
def _core_memory_surface(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    get_host.cache_clear()
    yield
    get_host.cache_clear()


@pytest.mark.parametrize("path", skill_files(), ids=_file_id)
def test_skill_examples_resolve(path: Path, _core_memory_surface: None) -> None:
    problems = list(_problems(path.read_text(encoding="utf-8"), _file_id(path)))
    assert not problems, "\n" + "\n".join(problems)


def _fields(node: Node) -> dict[str, Node]:
    assert isinstance(node, MappingNode)
    return {
        key.value: value for key, value in node.value if isinstance(key, ScalarNode)
    }


def _fake_texts(document: Node) -> Iterator[ScalarNode]:
    fields = _fields(document)
    # Discovery files call their cases "tasks". Both carry the same fake transcript.
    cases = fields["cases"] if "cases" in fields else fields["tasks"]
    assert isinstance(cases, SequenceNode)
    for case in cases.value:
        fake = _fields(_fields(case)["fake"])
        answer = fake.get("answer")
        if isinstance(answer, ScalarNode):
            yield answer
        calls = fake.get("calls")
        if isinstance(calls, SequenceNode):
            # Structured verb/kind/args entries are the eval judge's vocabulary.
            yield from (call for call in calls.value if isinstance(call, ScalarNode))


@pytest.mark.parametrize("path", sorted(EVALS.rglob("*.yaml")), ids=_file_id)
def test_skill_eval_fake_examples_resolve(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    document = yaml.compose(source, Loader=yaml.SafeLoader)
    assert document is not None
    problems: list[str] = []
    for scalar in _fake_texts(document):
        problems.extend(
            _problems(
                scalar.value,
                _file_id(path),
                scalar_source=source[scalar.start_mark.index : scalar.end_mark.index],
                first_line=scalar.start_mark.line + 1,
            )
        )
    assert not problems, "\n" + "\n".join(problems)


@pytest.mark.parametrize("name", get_host().registry.names())
def test_action_examples_resolve(name: str) -> None:
    registry = get_host().registry
    package = registry.package(name)
    actions = list(package.actions.values())
    if package.search is not None:
        actions.append(package.search)
    problems = []
    for action in actions:
        for problem in check.action_problems(registry, action):
            code = action.fn.__code__
            problems.append(f"{code.co_filename}:{code.co_firstlineno}: {problem}")
    assert not problems, "\n" + "\n".join(problems)


def test_every_help_page_answers() -> None:
    problems = check.walk(get_host().registry)
    assert not problems, "\n" + "\n".join(problems)

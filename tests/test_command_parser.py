"""Tests for :mod:`precis.tools.command_parser`.

Covers:

- Acceptance of one representative call per registered verb.
- Rejection of every non-literal / non-single-call shape the frontier
  MCP profile must reject (expressions, attribute access, nested
  calls, positional args, ``**kwargs``, unregistered verbs, ``text=``
  named in both channels).
- A corpus sweep over ``src/precis/data/skills/*.md``'s call-shaped
  examples, in either call form — the docs teach the dispatch form
  (``get {"path": "skill/get", ...}``; ``precis eval`` takes it) and
  this parser takes ``verb(kw=literal)``, so real examples should parse
  or route.
- A round-trip through :mod:`precis.utils.next_block`'s renderer:
  every ``Next:`` hint call must come back out parseable, since the
  whole point of the round trip is a copy-pasteable, guaranteed-
  executable hint.

See the :mod:`precis.tools.command_parser` docstring.
"""

from __future__ import annotations

import re

import pytest
from mcp_dispatch import DispatchError
from mcp_dispatch.registry import Registry

from precis.mcpd import calls as dispatch_calls
from precis.mcpd.wire import Refusal, route_call
from precis.tools import TOOL_REGISTRY
from precis.tools.command_parser import CommandParseError, parse_command
from precis.utils.next_block import render_next_section
from tests._skill_roots import skill_files

# ---------------------------------------------------------------------------
# Acceptance — one representative call per verb
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command, expected_verb, expected_kwargs",
    [
        ("get(kind='skill', id='toc')", "get", {"kind": "skill", "id": "toc"}),
        (
            "search(kind='paper', q='two-photon absorption')",
            "search",
            {"kind": "paper", "q": "two-photon absorption"},
        ),
        (
            "put(kind='memory', text='note', tags=['workspace'])",
            "put",
            {"kind": "memory", "text": "note", "tags": ["workspace"]},
        ),
        (
            "edit(kind='draft', id='dc42', mode='append', text='more')",
            "edit",
            {"kind": "draft", "id": "dc42", "mode": "append", "text": "more"},
        ),
        ("delete(kind='todo', id=42)", "delete", {"kind": "todo", "id": 42}),
        (
            "tag(kind='todo', id=42, add=['STATUS:done'])",
            "tag",
            {"kind": "todo", "id": 42, "add": ["STATUS:done"]},
        ),
        (
            "link(kind='paper', id='x', link='memory:1', rel='cites')",
            "link",
            {"kind": "paper", "id": "x", "link": "memory:1", "rel": "cites"},
        ),
    ],
)
def test_parse_command_accepts_every_verb(
    command: str, expected_verb: str, expected_kwargs: dict
) -> None:
    verb, kwargs = parse_command(command)
    assert verb == expected_verb
    assert kwargs == expected_kwargs


def test_parse_command_accepts_nested_literals() -> None:
    verb, kwargs = parse_command(
        "edit(kind='draft', id=42, table={'header': ['a', 'b'], 'rows': [[1, 2]]})"
    )
    assert verb == "edit"
    assert kwargs["table"] == {"header": ["a", "b"], "rows": [[1, 2]]}


def test_parse_command_verb_set_matches_tool_registry() -> None:
    """The parser's verb set is sourced from ``TOOL_REGISTRY``."""
    for verb in TOOL_REGISTRY:
        parse_command(f"{verb}()")


# ---------------------------------------------------------------------------
# text= merging
# ---------------------------------------------------------------------------


def test_text_param_merges_into_kwargs() -> None:
    verb, kwargs = parse_command("put(kind='memory', mode='create')", text="body")
    assert verb == "put"
    assert kwargs["text"] == "body"


def test_text_param_merges_a_coerced_dict_into_kwargs_unchanged() -> None:
    """gr330034/gr261385: some MCP client bridges auto-parse a JSON-shaped
    ``text=`` string into a dict before it reaches ``precis(command,
    text=)`` at all. ``parse_command`` doesn't need to normalize it —
    ``kwargs['text']`` rides through unchanged into
    ``TOOL_REGISTRY[verb]['func'](**kwargs)``, and ``put``/``edit``
    themselves re-serialize it (``tools.core._coerce_text_body``). This
    pins the pass-through half of that chain: the dict must survive
    ``parse_command`` bit-for-bit, not get stringified or rejected here."""
    verb, kwargs = parse_command(
        "put(kind='structure', id='x')", text={"cell": {"a": 1}}
    )
    assert verb == "put"
    assert kwargs["text"] == {"cell": {"a": 1}}


def test_text_param_and_inline_text_is_ambiguous() -> None:
    with pytest.raises(CommandParseError, match="text="):
        parse_command("put(kind='memory', text='inline')", text="separate")


def test_text_param_and_inline_text_message_says_use_only_the_separate_param() -> None:
    """gr338670 item 2b: the duplicate-text= error used to say "pass it
    once" — actionable but ambiguous about *which* channel to keep. Name
    the separate text= parameter as the one to use."""
    with pytest.raises(CommandParseError, match="use only the separate text="):
        parse_command("put(kind='memory', text='inline')", text="separate")


# ---------------------------------------------------------------------------
# Rejections
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "1 + 1",
        "os.system('x')",
        "get(kind='skill').something()",
        "get('skill', id='toc')",
        "get(**{'kind': 'skill'})",
        "nope(kind='skill')",
        "get(kind=foo())",
        "get(kind=some_var)",
        "get(kind=1+1)",
        "",
        "get(kind='skill'",
    ],
)
def test_parse_command_rejects(command: str) -> None:
    with pytest.raises(CommandParseError):
        parse_command(command)


def test_parse_command_rejects_positional_args() -> None:
    with pytest.raises(CommandParseError, match="keyword arguments only"):
        parse_command("get('skill', id='toc')")


def test_parse_command_rejects_kwargs_splat() -> None:
    with pytest.raises(CommandParseError, match=r"\*\*kwargs"):
        parse_command("get(**{'kind': 'skill'})")


def test_parse_command_rejects_attribute_access() -> None:
    with pytest.raises(CommandParseError):
        parse_command("os.system(kind='skill')")


def test_parse_command_rejects_nested_call() -> None:
    with pytest.raises(CommandParseError):
        parse_command("get(kind=search(q='x'))")


def test_parse_command_rejects_unregistered_verb() -> None:
    with pytest.raises(CommandParseError, match="not a registered verb"):
        parse_command("frobnicate(kind='skill')")


def test_parse_command_rejects_duplicate_keyword() -> None:
    # ast.parse (unlike compile) tolerates repeated keywords; silent
    # last-wins would drop a value the caller meant.
    with pytest.raises(CommandParseError, match="more than once"):
        parse_command("get(kind='skill', kind='todo')")


# ---------------------------------------------------------------------------
# Corpus sweep — src/precis/data/skills/*.md
# ---------------------------------------------------------------------------

_VERB_START = re.compile(r"\b(" + "|".join(sorted(TOOL_REGISTRY)) + r")\(")
_PLACEHOLDER_MARKERS = ("…", "<", "...")
# The corpus's second (unmarked) placeholder convention: a bare
# identifier / attribute-access / f-string / pipe-union value
# standing in for "put a real literal here" (e.g. ``id=N``,
# ``id=todo.id``, ``target=f"todo:{x}"``, ``view='a'|'b'``) — same
# intent as the ``<placeholder>`` bracket convention, just unmarked.
_BAREWORD_VALUE = re.compile(r"""=\s*(?:f['"]|[A-Za-z_][\w.]*\s*[,)]|\s*[,)])""")
_KEYWORD_LITERALS = ("True", "False", "None")


def _extract_calls(text: str) -> list[str]:
    """Balanced-paren extraction of every ``verb(...)`` span in *text*."""
    calls = []
    for m in _VERB_START.finditer(text):
        start = m.start()
        depth = 0
        in_str: str | None = None
        j = m.end() - 1
        n = len(text)
        while j < n:
            ch = text[j]
            if in_str:
                if ch == "\\":
                    j += 2
                    continue
                if ch == in_str:
                    in_str = None
            else:
                if ch in ("'", '"'):
                    in_str = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        calls.append(text[start : j + 1])
                        break
                elif ch == "\n" and depth == 0:
                    break
            j += 1
    return calls


def _has_bareword_placeholder(call: str) -> bool:
    for m in _BAREWORD_VALUE.finditer(call):
        tok = call[m.start() + 1 : m.end()].strip().rstrip(",)")
        if tok in _KEYWORD_LITERALS:
            continue
        return True
    return "|" in call


def _skill_corpus_calls() -> list[str]:
    calls: list[str] = []
    for path in skill_files(recursive=False):
        text = path.read_text(encoding="utf-8")
        for call in _extract_calls(text):
            if any(marker in call for marker in _PLACEHOLDER_MARKERS):
                continue
            if _has_bareword_placeholder(call):
                continue
            calls.append(call)
        for (start, end), *_ in dispatch_calls.extract(text):
            call = text[start:end]
            if any(marker in call for marker in _PLACEHOLDER_MARKERS):
                continue
            calls.append(call)
    return calls


def _corpus_call_parses(call: str) -> None:
    """Parse an old-form call; route a dispatch-form one. Raise on refusal."""
    if call.endswith(")"):
        parse_command(call)
        return
    tool, path, params = dispatch_calls.parse(call)
    arguments = params if path is None else {"path": path, **params}
    from precis.mcpd.routes import owner

    registry = Registry()
    registry.resolve_alias = owner
    batch = registry.batch(arguments, tool)
    for item in (arguments,) if batch is None else batch.calls:
        routed = route_call(tool, item)
        if isinstance(routed, Refusal):
            raise CommandParseError(routed.reason)


def test_skill_corpus_call_examples_parse() -> None:
    """Parse every concrete example, including each member of a batch.

    The retained guides had 134 non-placeholder calls before adding
    the live status link. Keep examples of all four tool families.
    """
    calls = _skill_corpus_calls()
    assert len(calls) >= 134, (
        f"only {len(calls)} call examples found in the skill corpus — "
        "sweep may have gone vacuous (path or extraction regression)"
    )
    assert {call.split(" ", 1)[0] for call in calls} >= {
        "get",
        "search",
        "create",
        "destroy",
    }
    failures = []
    for call in calls:
        try:
            _corpus_call_parses(call)
        except (CommandParseError, ValueError, DispatchError) as e:
            failures.append((call, str(e)))
    assert not failures, (
        f"{len(failures)}/{len(calls)} skill-corpus call examples failed to "
        f"parse: {failures[:10]}"
    )


# ---------------------------------------------------------------------------
# next_block round trip
# ---------------------------------------------------------------------------

_REPRESENTATIVE_NEXT_HINTS: list[tuple[str, str]] = [
    ("get(kind='skill', id='toc')", "browse the skill index"),
    ("get(kind='paper', id='gerfen2011', view='toc')", "see the paper's chunk map"),
    ("get(kind='paper', id='gerfen2011~0..5')", "read the first five chunks"),
    ("search(kind='skill', q='discovery layer')", "search skills"),
    ("search(kind='paper', tags=['DREAM:acquire'], page_size=10)", "filter by tag"),
    ("put(kind='memory', text='note', tags=['workspace'])", "save a memory"),
    ("put(kind='todo', text='buy milk', mode='create')", "create a todo"),
    (
        "edit(kind='paper', id='gerfen2011~0', mode='append', text='more')",
        "append a chunk",
    ),
    (
        "edit(kind='draft', id=42, table={'header': ['a', 'b'], 'rows': [[1, 2]]})",
        "edit a table",
    ),
    ("delete(kind='todo', id=42)", "delete a todo"),
    ("tag(kind='todo', id=42, add=['STATUS:done'])", "resolve the ask"),
    (
        "link(kind='paper', id='gerfen2011', link='memory:123', rel='cites')",
        "link a memory",
    ),
]


def test_next_block_hints_round_trip() -> None:
    """Every ``Next:`` hint rendered by ``next_block`` must re-parse.

    Hints become guaranteed-executable: an agent can copy the
    ``execute this call`` column verbatim into ``precis(command=...)``.
    """
    rendered = render_next_section(_REPRESENTATIVE_NEXT_HINTS)
    lines = rendered.strip("\n").split("\n")
    assert lines[0] == "Next:"
    data_lines = lines[2:]
    assert len(data_lines) == len(_REPRESENTATIVE_NEXT_HINTS)
    for line, (expected_call, _desc) in zip(data_lines, _REPRESENTATIVE_NEXT_HINTS):
        _desc_out, sep, call_out = line.partition("\t")
        assert sep == "\t", f"row did not tab-split as expected: {line!r}"
        assert call_out == expected_call
        verb, _kwargs = parse_command(call_out)
        assert verb in TOOL_REGISTRY

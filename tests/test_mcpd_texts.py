"""The mcpd instruction texts stay honest (gr8887924, gr8887939).

An assistant reads :mod:`precis.mcpd.texts` before its first call, so a
drifted example costs a refused round trip in every session — the
``page_size`` example the core search rejected, or a ``mode`` spelling that
one kind takes and another refuses. Every JSON call example in the module,
and every member of a ``calls`` batch among them, is run through the host's
own resolution (:func:`precis.skill_audit.dry_run`: the tool owns the verb,
argument names, types and Literal values, the resume envelope) with no store.

``mode`` is the kind's own: the ``search?`` page names, per kind, the values
that kind's served search declares (its Literal for a legacy wrapper, the
handler's ``door_choices`` for a core kind), and no text names one global
list. Each check runs with the legacy wrappers and with every core kind
selected: an example must hold on either.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent

from precis.content import registry
from precis.content.handler import ContentHandler
from precis.mcpd import texts
from precis.mcpd.calls import extract
from precis.mcpd.host import Host, build_dispatch
from precis.skill_audit import dry_run, judgeable

#: ``PRECIS_CORE_KINDS`` values the examples must hold under: the legacy
#: wrappers (unset) and every core kind the registry declares
CORE_KINDS = ("", ",".join(sorted(registry.entries())))

#: the tool whose description a text is: its bare JSON examples go to it
OWNER = {texts.GET: "get", texts.SEARCH: "search", texts.CREATE: "create"}
OWNER[texts.DESTROY] = "destroy"


def _texts() -> dict[str, str]:
    """Every text the module serves: its string constants and each
    instructions variant (with and without the skill kind)."""
    found = {
        name: value
        for name, value in vars(texts).items()
        if name.isupper() and isinstance(value, str)
    }
    off = {"skill": "off"}
    found["instructions(skill off)"] = texts.instructions(off)
    found["restricted_instructions(skill off)"] = texts.restricted_instructions(off)
    return found


@pytest.fixture(params=CORE_KINDS, ids=["legacy", "core"])
def host(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Host:
    if request.param:
        monkeypatch.setenv("PRECIS_CORE_KINDS", request.param)
    else:
        monkeypatch.delenv("PRECIS_CORE_KINDS", raising=False)
    return Host(build_dispatch())


def _bare_objects(text: str, skip: list[tuple[int, int]]) -> Iterator[dict[str, Any]]:
    """Every JSON object literal in ``text`` outside the ``skip`` spans,
    outermost first; a ``calls`` batch is one object (its members are judged
    through it)."""
    decoder = json.JSONDecoder()
    at = text.find("{")
    while at != -1:
        inside = next((end for start, end in skip if start <= at < end), None)
        if inside is not None:
            at = text.find("{", inside)
            continue
        try:
            value, end = decoder.raw_decode(text, at)
        except json.JSONDecodeError:
            at = text.find("{", at + 1)
            continue
        if isinstance(value, dict):
            yield value
        at = text.find("{", end)


def _tool_of(arguments: Mapping[str, Any]) -> str:
    """The tool a bare example in a text that is no tool's description goes to."""
    first = arguments
    calls = arguments.get("calls")
    if isinstance(calls, list) and calls and isinstance(calls[0], dict):
        first = calls[0]
    path = first.get("path")
    if not isinstance(path, str) or "q" in first or "t" in first:
        return "search"
    verb = path.rstrip("?").rpartition("/")[2]
    return {"put": "create", "edit": "create", "tag": "create", "link": "create"}.get(
        verb, {"delete": "destroy", "search": "search"}.get(verb, "get")
    )


def _examples(text: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """``(tool, arguments)`` of every call example in ``text``: rendered
    calls (``search {...}``) and the bare JSON objects tool descriptions show."""
    found = extract(text)
    for _, tool, path, params in found:
        yield tool, ({"path": path, **params} if path is not None else params)
    for obj in _bare_objects(text, [span for span, *_ in found]):
        if not ({"path", "q", "t", "args", "calls"} & obj.keys()):
            continue  # a value shown inside prose ({"type": ...}), not a call
        yield OWNER.get(text) or _tool_of(obj), obj


def _refusal(host: Host, tool: str, arguments: Mapping[str, Any]) -> str | None:
    """Why the host refuses this example, or None; shape-teaching members
    (``<kind>/...``) are dropped first, the rest of a batch is still judged."""
    real = judgeable(arguments)
    if real is None:
        return None
    text, is_error = dry_run(tool, real, host=host)
    return text if is_error else None


def _all_examples() -> Iterator[tuple[str, str, dict[str, Any]]]:
    for name, text in _texts().items():
        for tool, arguments in _examples(text):
            yield name, tool, arguments


def test_every_call_example_is_one_the_host_accepts(host: Host) -> None:
    refused = []
    checked = 0
    for name, tool, arguments in _all_examples():
        checked += 1
        why = _refusal(host, tool, arguments)
        if why is not None:
            refused.append(f"{name}: {tool} {json.dumps(arguments)} -> {why}")
    assert not refused, "\n".join(refused)
    assert checked >= 30, "the texts lost their call examples"


# ------------------------------------------------- the checker catches drift


@pytest.mark.parametrize(
    "text",
    [
        '{"calls": [{"q": "x", "t": "memory", "bogus": 1}]}',
        'search {"calls": [{"q": "x", "t": "memory", "bogus": 1}]}',
        'search {"calls": [{"q": "x", "t": "paper"}, {"q": "x", "t": "skill",'
        ' "mode": "nonsense"}]}',
        'get {"path": "gripe/put", "text": "x"}',
        'search {"q": "x", "t": "skill", "mode": "nonsense"}',
        '{"args": {"offset": "20"}}',
        '{"args": {}}',
    ],
    ids=[
        "bare-batch-member",
        "rendered-batch-member",
        "second-batch-member-literal",
        "wrong-tool-for-verb",
        "literal-value",
        "resume-offset-type",
        "empty-resume",
    ],
)
def test_the_example_check_catches(host: Host, text: str) -> None:
    examples = list(_examples(text))
    assert examples, f"no example read from {text!r}"
    assert any(_refusal(host, tool, args) for tool, args in examples), examples


@pytest.mark.parametrize(
    "text",
    [
        '{"calls": [{"q": "x", "t": "paper"}, {"q": "y", "t": "patent"}]}',
        'search {"calls": [{"q": "x", "t": "paper"}, {"q": "y", "t": "patent"}]}',
        '{"args": {"offset": 20}}',
    ],
    ids=["bare-batch", "rendered-batch", "resume"],
)
def test_the_example_check_passes_a_valid_call(host: Host, text: str) -> None:
    examples = list(_examples(text))
    assert examples
    assert not [
        _refusal(host, tool, args)
        for tool, args in examples
        if _refusal(host, tool, args)
    ]


# ------------------------------------------------ page_size (gr8887924) pin


def test_no_example_carries_page_size() -> None:
    """The core search takes ``limit``; an example with ``page_size`` is
    refused there even where a legacy wrapper still accepts it, so no text
    may show one again (gr8887924)."""
    shown = [
        (name, arguments)
        for name, tool, arguments in _all_examples()
        if tool == "search"
        and any("page_size" in member for member in _members(arguments))
    ]
    assert not shown, shown
    assert "`limit`" in texts.SEARCH


def test_page_size_is_refused_by_a_core_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    host = Host(build_dispatch())
    why = _refusal(host, "search", {"q": "x", "t": "memory", "page_size": 5})
    assert why is not None and "page_size" in why


def _members(arguments: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    calls = arguments.get("calls")
    return (
        [m for m in calls if isinstance(m, dict)]
        if isinstance(calls, list)
        else [arguments]
    )


# ---------------------------------------------- search modes (gr8887939)


def _page(host: Host, path: str) -> str:
    result = host.execute("search", {"path": path})
    if isinstance(result, CallToolResult):
        return "".join(b.text for b in result.content if isinstance(b, TextContent))
    return result


def _modes_by_kind(page: str) -> dict[str, tuple[str, ...]]:
    """The ``mode`` lines of the ``search?`` page: ``- <values>: <kinds>``
    under the line that starts with ``mode``."""
    lines = page.splitlines()
    starts = [n for n, line in enumerate(lines) if line.startswith("`mode`")]
    assert starts, f"search? names no mode per kind:\n{page}"
    found: dict[str, tuple[str, ...]] = {}
    for line in lines[starts[0] + 1 :]:
        if not line.startswith("- "):
            break
        values, _, kinds = line[2:].partition(": ")
        for kind in kinds.split(", "):
            found[kind] = tuple(values.split(", "))
    return found


def _declared_modes(host: Host, kind: str) -> tuple[str, ...]:
    """What the served search of ``kind`` takes, from its declaration."""
    action = host.registry.package(kind).search
    assert action is not None
    param = next((p for p in action.params if p.name == "mode"), None)
    if param is None:
        return ()
    schema = param.adapter.json_schema()
    for option in [schema, *schema.get("anyOf", [])]:
        if "enum" in option:
            return tuple(option["enum"])
    module = getattr(action.fn, "__module__", "")
    if module.endswith("_core"):
        handler: type[ContentHandler] = registry.handler_class(kind)
        return handler.door_choices("search")["mode"]
    return ()


def test_search_page_names_each_kinds_own_modes(host: Host) -> None:
    listed = _modes_by_kind(_page(host, "search?"))
    for action in host.registry.searchers():
        for kind in action.kinds:
            declared = _declared_modes(host, kind)
            if declared:
                assert listed.get(kind) == declared, (kind, listed.get(kind))
            else:
                assert kind not in listed, kind


def test_every_listed_mode_is_accepted_by_its_kind(host: Host) -> None:
    """A value the page lists for a kind passes that kind's own check: the
    wrapper's validation for a legacy kind, Content's for a core one."""
    for kind, values in _modes_by_kind(_page(host, "search?")).items():
        for value in values:
            assert (
                _refusal(host, "search", {"q": "x", "t": kind, "mode": value}) is None
            )
        action = host.registry.package(kind).search
        assert action is not None
        if getattr(action.fn, "__module__", "").endswith("_core"):
            assert set(values) <= set(
                registry.handler_class(kind).door_choices("search")["mode"]
            )


def test_no_text_names_one_mode_list_for_every_kind() -> None:
    """A static text cannot know which kinds are served: it points at
    ``search?`` and names no kind-specific mode value as if global."""
    for name, text in _texts().items():
        for value in ("words", "meaning", "verbatim"):
            assert f"{value}," not in text and f", {value}" not in text, (name, value)
    assert '"search?"' in texts.SEARCH and "`mode`" in texts.SEARCH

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

import inspect
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from mcp.types import CallToolResult, TextContent

from precis.config import PrecisConfig
from precis.content import _search as content_search
from precis.content import registry
from precis.content.handler import ContentHandler
from precis.dispatch import Hub
from precis.mcpd import texts
from precis.mcpd.calls import extract
from precis.mcpd.host import Host, build_dispatch, runtime_copied_cross_kind_kinds
from precis.runtime import PrecisRuntime
from precis.runtime import search as runtime_search
from precis.skill_audit import dry_run, judgeable
from precis.tools import core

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


# ------------------------------------ cross-kind keys on search? (gr8888457)


def _across_kinds(page: str) -> tuple[str, ...]:
    """The bare key names listed on the ``Across kinds:`` line of ``search?``."""
    lines = [line for line in page.splitlines() if line.startswith("Across kinds: ")]
    assert len(lines) == 1, f"expected one Across kinds line:\n{page}"
    body = lines[0].removeprefix("Across kinds: ").rstrip(".")
    return tuple(item.split(" (", 1)[0].strip() for item in body.split(", "))


def test_search_page_across_kinds_matches_copied_database_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", ",".join(sorted(registry.entries())))
    copied_host = Host(build_dispatch(), copied_cross_kind_kinds=lambda: ("memory",))
    listed = _across_kinds(_page(copied_host, "search?"))
    declared = tuple(f.name for f in fields(content_search._Query) if f.name != "q")
    assert listed == declared
    assert "limit" in listed and "offset" in listed
    assert "page_size" not in listed and "sort" not in listed


def test_every_copied_across_kinds_key_is_accepted_by_served_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every key ``search?`` lists across kinds on a copied database is accepted
    by the real copied-database cross-kind dispatch; refused legacy keys stay off."""
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    handler = registry.handler_class("memory")(Mock(), actor="tester")
    fake_record = SimpleNamespace(
        id=1, type="memory", owner=None, retired_at=None, replaced_by=None
    )

    class StubContent:
        _embed = object()

        def get(self, *_args: Any, **_kwargs: Any) -> list[Any]:
            return [fake_record]

        def find(self, *, count: bool | str = False, **_kwargs: Any) -> list[Any] | int:
            return 0 if count else []

    @contextmanager
    def fake_request(*, actor: str | None = None) -> Iterator[Any]:
        yield StubContent()

    monkeypatch.setattr(handler, "_request", fake_request)
    hub = Hub(copied_database=True)
    handler._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_runtime", runtime)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)

    copied_host = Host(build_dispatch())
    assert runtime.copied_cross_kind_kinds() == ("memory",)
    assert runtime_copied_cross_kind_kinds() == ("memory",)
    listed = _across_kinds(_page(copied_host, "search?"))
    assert listed == tuple(
        f.name for f in fields(content_search._Query) if f.name != "q"
    )

    samples: dict[str, dict[str, Any]] = {
        "mode": {"q": "hello", "mode": "words"},
        "tags": {"q": "hello", "tags": ["SPACE:repo-dev"]},
        "without": {"q": "hello", "without": ["STATUS:closed"]},
        "since": {"q": "hello", "since": "2026-01-01T00:00:00Z"},
        "until": {"q": "hello", "until": "2027-01-01T00:00:00Z"},
        "under": {"q": "hello", "under": 1},
        "parent": {"q": "hello", "parent": 1},
        "owner": {"q": "hello", "owner": "tester"},
        "where": {"q": "hello", "where": {"type": "reference"}},
        "limit": {"q": "hello", "limit": 5},
        "offset": {"q": "hello", "offset": 0},
        "view": {"q": "hello", "view": "summary"},
        "count": {"count": True},
    }
    assert set(listed) == set(samples), (
        f"listed cross-kind keys drifted from samples: {set(listed) ^ set(samples)}"
    )
    for key in listed:
        result = copied_host.execute("search", samples[key])
        assert not (isinstance(result, CallToolResult) and result.isError), (
            key,
            result,
        )

    for refused_key, payload in (
        ("page_size", {"q": "hello", "page_size": 5}),
        ("sort", {"q": "hello", "sort": "recency"}),
    ):
        assert refused_key not in listed
        result = copied_host.execute("search", payload)
        assert isinstance(result, CallToolResult) and result.isError
        body = "".join(b.text for b in result.content if isinstance(b, TextContent))
        assert "[error:BadInput]" in body and refused_key in body


@pytest.mark.parametrize(
    ("core_kinds_env", "register_memory"),
    [
        pytest.param(None, False, id="core-kinds-unset"),
        pytest.param(None, True, id="core-kinds-unset-with-registered-handler"),
        pytest.param("memory", False, id="configured-kind-unregistered"),
    ],
)
def test_copied_cross_kind_empty_selection_omits_keys_and_refuses(
    monkeypatch: pytest.MonkeyPatch,
    core_kinds_env: str | None,
    register_memory: bool,
) -> None:
    """On a copied database with no available cross-kind handler, ``search?``
    omits the ``Across kinds:`` key list and cross-kind search refuses with
    ``Unsupported``."""
    if core_kinds_env is None:
        monkeypatch.delenv("PRECIS_CORE_KINDS", raising=False)
    else:
        monkeypatch.setenv("PRECIS_CORE_KINDS", core_kinds_env)

    hub = Hub(copied_database=True)
    if register_memory:
        handler = registry.handler_class("memory")(Mock(), actor="tester")
        handler._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_runtime", runtime)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)

    assert runtime.copied_cross_kind_kinds() == ()
    assert runtime_copied_cross_kind_kinds() == ()

    for copied_host in (
        Host(build_dispatch()),
        Host(
            build_dispatch(),
            copied_cross_kind_kinds=runtime_copied_cross_kind_kinds,
        ),
    ):
        page = _page(copied_host, "search?")
        assert "Across kinds:" not in page, page
        result = copied_host.execute("search", {"q": "hello", "limit": 5})
        assert isinstance(result, CallToolResult) and result.isError
        body = "".join(b.text for b in result.content if isinstance(b, TextContent))
        assert "[error:Unsupported]" in body


def test_search_page_across_kinds_derives_from_query_declaration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing ``_Query`` changes the copied-database help line: no hand list."""

    @dataclass
    class FakeQuery:
        q: str | None = None
        alpha: int = 1
        beta: str | None = None

    monkeypatch.setattr(content_search, "_Query", FakeQuery)
    copied_host = Host(build_dispatch(), copied_cross_kind_kinds=lambda: ("memory",))
    assert _across_kinds(_page(copied_host, "search?")) == ("alpha", "beta")


def test_search_page_across_kinds_matches_legacy_declarations(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted = runtime_search._FAN_OUT_CONSUMED | (
        runtime_search._SOURCE_SEARCH_TRIGGERS & runtime_search._SOURCE_SEARCH_CONSUMED
    )
    expected = tuple(
        name
        for name in inspect.signature(core.search).parameters
        if name != "q" and name in accepted
    )
    listed = _across_kinds(_page(host, "search?"))
    assert listed == expected
    assert {"page_size", "sort", "since", "until"} <= set(listed)
    assert not ({"include_ref_ids", "exclude_ref_ids", "top_k"} & set(listed))

    monkeypatch.setattr(
        runtime_search, "_SOURCE_SEARCH_SORTS", ("relevance", "recency", "custom")
    )
    assert "sort (relevance or recency or custom)" in _page(host, "search?")

"""gr693011: an undeclared wire kwarg refuses loudly, never drops silently.

``link(..., dry_run=True)`` used to vanish inside FastMCP's arg model
(``extra='ignore'``) and the edge wrote for real. The profiles validate
undeclared arguments before invoking a verb:

- typed profile — :func:`precis.server._strict_wire_verb` wraps every
  non-slim verb; a bind failure renders as ``[error:BadInput]``;
- command profile — ``precis(command=...)`` binds the parsed kwargs the
  same way, so the refusal is byte-identical. Binding first also means
  a ``TypeError`` raised *inside* the verb propagates as the fault it
  is instead of being misreported as BadInput;
- dispatch profile — the host validates the arguments of the selected
  action, including those of a search scoped to one kind.

Typed and command binding refusals render through ``_verb_typeerror_result`` →
``tools.core._get_runtime()``, which would lazily build the real
configured runtime when none is mounted — so each test mounts a
stateless (or test-store) runtime onto ``tools_core._runtime`` and
restores the previous value afterwards.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult
from mcp_dispatch_pg import Content

from precis import server
from precis.mcpd.call import PrecisCall
from precis.mcpd.host import get_host
from precis.runtime import PrecisRuntime
from precis.tools import TOOL_REGISTRY
from precis.tools import core as tools_core


@pytest.fixture
def profile_server(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Register tools after selecting the host's supported Content kinds."""
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo")
    monkeypatch.setattr(server, "mcp", FastMCP("active-wire"))
    monkeypatch.setattr(
        server, "_mcp_profile", lambda: getattr(request, "param", "typed")
    )
    get_host.cache_clear()
    try:
        server._register_tools_from_registry()
    finally:
        get_host.cache_clear()


pytestmark = pytest.mark.usefixtures("profile_server")


@pytest.fixture
def mounted_runtime(runtime: PrecisRuntime) -> Iterator[PrecisRuntime]:
    """Stateless runtime on the tool path; refusal rendering must never
    fall through to ``_get_runtime``'s lazy real-runtime build."""
    saved = tools_core._runtime
    tools_core._runtime = runtime
    try:
        yield runtime
    finally:
        tools_core._runtime = saved


def _body(out: Any) -> str:
    if isinstance(out, CallToolResult):
        return "".join(getattr(b, "text", "") for b in out.content)
    return str(out)


def _sentinel(exc: BaseException) -> Any:
    """A registry stand-in with the verb's fixed signature that must
    never be reached."""

    def fn(
        kind: str | None = None,
        id: str | int | list | None = None,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        element: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        note: str | None = None,
        ctx: Any = None,
    ) -> str:
        raise exc

    return fn


def _command(verb: str, **kwargs: Any) -> str:
    """The command profile's input form: ``verb(key=literal, ...)``.

    Built from keywords, not written as a literal: the command profile parses
    only this legacy form (``precis.tools.command_parser``), and the call-form
    codemod rewrites literal calls in tests to the dispatch form.
    """
    return f"{verb}({', '.join(f'{k}={v!r}' for k, v in kwargs.items())})"


def _swap_verb(monkeypatch: pytest.MonkeyPatch, verb: str, exc: BaseException) -> None:
    fn = _sentinel(exc)
    monkeypatch.setitem(TOOL_REGISTRY, verb, {**TOOL_REGISTRY[verb], "func": fn})


@pytest.mark.parametrize("profile_server", ["command"], indirect=True)
def test_unknown_kwarg_is_refused_before_the_verb_runs(
    mounted_runtime: PrecisRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``zzz_bogus=`` never reaches dispatch: the bind fails first and
    the envelope names the bad kwarg."""
    _swap_verb(monkeypatch, "link", AssertionError("link dispatch reached"))
    out = server.precis(
        command=_command("link", kind="todo", id=1, target="todo:2", zzz_bogus=1)
    )
    body = _body(out)
    assert "[error:BadInput]" in body, body
    assert "zzz_bogus" in body


@pytest.mark.parametrize(
    ("profile_server", "tool"),
    [("command", "precis"), ("dispatch", "create")],
    indirect=["profile_server"],
)
def test_link_dry_run_over_the_wire_is_refused(
    copied_memory: PrecisRuntime,
    content: Content,
    tool: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr693011: refuse an undeclared dry_run on link before writing an edge."""
    monkeypatch.setattr(tools_core, "_runtime", copied_memory)
    src = content.put("memory", text="dry-run src")
    dst = content.put("memory", text="dry-run dst")
    arguments: dict[str, Any]
    if tool == "precis":
        arguments = {
            "command": _command(
                "link",
                kind="memory",
                id=src.id,
                target=f"memory:{dst.id}",
                rel="cites",
                dry_run=True,
            )
        }
    else:
        arguments = {
            "path": "memory/link",
            "id": src.id,
            "target": f"memory:{dst.id}",
            "rel": "cites",
            "dry_run": True,
        }
    out = asyncio.run(server.mcp.call_tool(tool, arguments))
    assert isinstance(out, CallToolResult) and out.isError, out
    body = _body(out)
    assert "[error:BadInput]" in body, body
    assert "dry_run" in body
    assert content.links(src.id) == []


@pytest.mark.parametrize("profile_server", ["command"], indirect=True)
def test_internal_typeerror_is_not_misreported_as_badinput(
    mounted_runtime: PrecisRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bind-first (review td701893): a ``TypeError`` raised *inside* the
    verb is a real fault and must propagate, not render as BadInput."""
    _swap_verb(monkeypatch, "link", TypeError("boom inside link"))
    with pytest.raises(TypeError, match="boom inside link"):
        server.precis(command=_command("link", kind="todo", id=1, target="todo:2"))


def test_strict_wrapper_passes_through_internal_typeerror() -> None:
    """The typed profile's wrapper binds too: same propagation rule."""

    def verb(kind: str | None = None) -> str:
        raise TypeError("boom inside verb")

    strict = server._strict_wire_verb("link", verb)
    with pytest.raises(TypeError, match="boom inside verb"):
        strict(kind="todo")


def test_strict_wrapper_refuses_unknown_kwarg_with_alias_hint(
    mounted_runtime: PrecisRuntime,
) -> None:
    """Bind failure still renders the BadInput envelope (and the
    ``to=`` → ``target=`` hint survives the wrapper, gr338670)."""

    def verb(
        kind: str | None = None,
        id: str | int | None = None,
        target: str | None = None,
        ctx: Any = None,
    ) -> str:
        raise AssertionError("verb reached")

    strict = server._strict_wire_verb("link", verb)
    with pytest.raises(AssertionError):
        strict(kind="todo", id=1)  # valid kwargs reach the verb
    out = strict(kind="todo", id=1, to="todo:2")
    body = _body(out)
    assert "[error:BadInput]" in body, body
    assert "target=" in body


@pytest.mark.parametrize("profile_server", ["dispatch"], indirect=True)
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get", {"path": "todo/get", "id": 1}),
        ("search", {"t": "todo", "q": "probe"}),
        ("create", {"path": "todo/put", "text": "probe"}),
        ("destroy", {"path": "todo/delete", "id": 1}),
    ],
)
def test_dispatch_refuses_unknown_kwarg_before_core(
    tool: str,
    arguments: dict[str, Any],
    mounted_runtime: PrecisRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError(f"{tool} reached core with an unknown argument")

    monkeypatch.setattr(PrecisCall, "verb", unexpected)
    out = asyncio.run(server.mcp.call_tool(tool, {**arguments, "zzz_bogus": 1}))
    assert isinstance(out, CallToolResult) and out.isError, out
    body = _body(out)
    assert "[error:BadInput]" in body, body
    assert "unknown argument `zzz_bogus`" in body, body

"""Tests for the ``ctx``-to-serve-ledger wiring at the tool boundary
(docs/backlog/skill-graph.md slice 1).

``tools.core.get``/``search`` bind the session carried by FastMCP's
injected ``Context`` for the duration of the dispatch call, so
:mod:`precis.handlers.skill` can key the serve ledger off the real MCP
session without threading an extra kwarg through the generic handler
dispatch. The binding tests stub ``_dispatch``. The wire tests send a
write through each profile and inspect the row in the test store.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session

from precis import principal, serve_ledger
from precis.tools import core
from tests.test_token_budget import profile_server as profile_server

if TYPE_CHECKING:
    from types import ModuleType

    from mcp.server.fastmcp import Context

    from precis.runtime import PrecisRuntime
    from precis.store import Store


class _FakeSession:
    pass


def _fake_ctx(session: object | None) -> Context:
    """A duck-typed stand-in for FastMCP's Context — only ``.session``
    is read by the wiring under test; cast keeps mypy on the real
    signature at the call sites."""

    class _FakeCtx:
        def __init__(self) -> None:
            self.session = session

    return cast("Context", _FakeCtx())


def test_get_binds_ctx_session_around_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object | None] = {}

    def fake_dispatch(verb: str, payload: dict, ctx: object = None) -> str:
        captured["verb"] = verb
        captured["session"] = serve_ledger._current_session.get()
        return "ok"

    monkeypatch.setattr(core, "_dispatch", fake_dispatch)
    session = _FakeSession()

    result = core.get(kind="skill", id="x", ctx=_fake_ctx(session))

    assert result == "ok"
    assert captured["verb"] == "get"
    assert captured["session"] is session
    # Unbound again once the call returns.
    assert serve_ledger._current_session.get() is None


def test_search_binds_ctx_session_around_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object | None] = {}

    def fake_dispatch(verb: str, payload: dict, ctx: object = None) -> str:
        captured["session"] = serve_ledger._current_session.get()
        return "ok"

    monkeypatch.setattr(core, "_dispatch", fake_dispatch)
    session = _FakeSession()

    result = core.search(kind="skill", q="orientation", ctx=_fake_ctx(session))

    assert result == "ok"
    assert captured["session"] is session
    assert serve_ledger._current_session.get() is None


def test_get_without_ctx_binds_no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object | None] = {}

    def fake_dispatch(verb: str, payload: dict, ctx: object = None) -> str:
        captured["session"] = serve_ledger._current_session.get()
        return "ok"

    monkeypatch.setattr(core, "_dispatch", fake_dispatch)
    core.get(kind="skill", id="x")
    assert captured["session"] is None


@pytest.mark.parametrize("verb", ["put", "edit", "delete", "tag", "link"])
def test_write_verbs_bind_ctx_session_around_dispatch(
    verb: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr504485: write verbs bind the injected MCP session the same way
    get()/search() do, so ``tool_calls`` rows carry session_id + client
    on the write path (30% of the ledger was NULL-attributed)."""
    captured: dict[str, object | None] = {}

    def fake_dispatch(v: str, payload: dict, ctx: object = None) -> str:
        captured["session"] = serve_ledger._current_session.get()
        return "ok"

    monkeypatch.setattr(core, "_dispatch", fake_dispatch)
    session = _FakeSession()
    ctx = _fake_ctx(session)

    if verb == "put":
        result = core.put(kind="memory", text="x", ctx=ctx)
    elif verb == "edit":
        result = core.edit(kind="memory", id=1, mode="replace", text="x", ctx=ctx)
    elif verb == "delete":
        result = core.delete(kind="memory", id=1, ctx=ctx)
    elif verb == "tag":
        result = core.tag(kind="memory", id=1, add=["t"], ctx=ctx)
    else:
        result = core.link(kind="memory", id=1, target="memory:2", ctx=ctx)

    assert result == "ok"
    assert captured["session"] is session
    assert serve_ledger._current_session.get() is None


_ALL_CTX_VERBS = ("get", "search", "put", "edit", "delete", "tag", "link")


def test_dispatch_folds_only_for_a_bound_mcp_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr513762: the write-time fold keys off the bound session — a
    session-bound (agent-facing) call folds, an in-process call
    (ctx=None or unbound) does not."""

    class _Runtime:
        def __init__(self) -> None:
            self.fold: bool | None = None

        def dispatch_with_status(
            self, verb: str, payload: dict, *, fold: bool = False
        ) -> tuple[str, bool]:
            self.fold = fold
            return "ok", False

        def render_error(self, err: Exception) -> str:
            return f"rendered: {err}"

    rt = _Runtime()
    monkeypatch.setattr(core, "_get_runtime", lambda: rt)
    monkeypatch.setattr(core, "_log_tool_call", lambda **kw: None)

    core.get(kind="skill", id="x")
    assert rt.fold is False
    core.get(kind="skill", id="x", ctx=_fake_ctx(_FakeSession()))
    assert rt.fold is True
    # A ctx that isn't bound to a live request counts as in-process too.
    assert core._ctx_session(_fake_ctx(None)) is None
    core.get(kind="skill", id="x", ctx=_fake_ctx(None))
    assert rt.fold is False


@pytest.mark.parametrize(
    ("profile_server", "verbs"),
    [("typed", _ALL_CTX_VERBS), ("dispatch", ("get", "search", "create", "destroy"))],
    indirect=["profile_server"],
    ids=["typed", "dispatch"],
)
def test_ctx_excluded_from_wire_schema(
    profile_server: ModuleType, verbs: tuple[str, ...]
) -> None:
    """``ctx`` is FastMCP's injected per-request Context — it must not
    leak into the advertised ``inputSchema`` of any tool."""
    for name in verbs:
        tool = profile_server.mcp._tool_manager.get_tool(name)
        assert tool is not None, f"{name!r} tool missing from FastMCP manager"
        assert "ctx" not in tool.parameters.get("properties", {}), (
            f"{name}'s wire schema leaked the injected ctx= parameter"
        )


@pytest.mark.parametrize(
    ("profile_server", "tool", "arguments"),
    [
        ("typed", "put", {"kind": "memory"}),
        ("dispatch", "create", {"path": "memory/put"}),
    ],
    indirect=["profile_server"],
    ids=["typed", "dispatch"],
)
def test_wire_write_records_legacy_verb_and_kind(
    profile_server: ModuleType,
    tool: str,
    arguments: dict[str, str],
    runtime_with_store: PrecisRuntime,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime_with_store)
    client = types.Implementation(name=f"ledger-{uuid4().hex}", version="1")

    async def write() -> types.CallToolResult:
        async with create_connected_server_and_client_session(
            profile_server.mcp, client_info=client
        ) as session:
            return await session.call_tool(tool, {**arguments, "text": client.name})

    result = asyncio.run(write())
    assert not result.isError, result.content
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT verb, kind FROM tool_calls WHERE client = %s",
            (f"{client.name}/{client.version}",),
        ).fetchall()
    assert rows == [("put", "memory")]


def test_ctx_excluded_from_cli_parameters() -> None:
    """The CLI argparse adapter must not advertise a ``--ctx`` flag —
    it isn't CLI-constructible and no CLI caller has an MCP session."""
    from precis.tools import get_tool_info

    for name in _ALL_CTX_VERBS:
        info = get_tool_info(name)
        assert "ctx" not in info["parameters"]


def test_skill_search_rejects_plural_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Single-kind skill search rejects the cross-kind ``tags=`` filter
    (SkillHandler would silently swallow it) and redirects to the
    singular ``tag=`` topic axis, pre-dispatch."""

    class _FakeRuntime:
        def render_error(self, err: Exception) -> str:
            return f"rendered: {err}"

    def fail_dispatch(verb: str, payload: dict, ctx: object = None) -> str:
        raise AssertionError("tags= on kind='skill' must not reach dispatch")

    monkeypatch.setattr(core, "_dispatch", fail_dispatch)
    monkeypatch.setattr(core, "_get_runtime", lambda: _FakeRuntime())

    result = cast(Any, core.search(kind="skill", q="x", tags=["orientation"]))
    assert getattr(result, "isError", False)
    assert "tag=" in result.content[0].text

    # Other kinds keep the plural filter untouched.
    monkeypatch.setattr(core, "_dispatch", lambda verb, payload, ctx=None: "ok")
    assert core.search(kind="paper", q="x", tags=["STATUS:done"]) == "ok"


def test_stateless_call_writes_ledger_group_and_resolves_ref(
    runtime_with_store: PrecisRuntime,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr660588 slice 3: under ``PRECIS_MCP_STATELESS_HTTP`` every request
    stands alone — the SDK mints a fresh session object per call — so the
    tool ledger groups by ``owner@hour`` (non-null ``session_id``) and the
    durable ``read_receipts`` row still licenses ``$ref`` across what
    stateful mode would have called two sessions."""
    from precis import serve_ledger as ledger
    from precis.store import ChunkInsert
    from precis.utils import handle_registry

    monkeypatch.setenv("PRECIS_MCP_STATELESS_HTTP", "1")

    ref = store.insert_ref(kind="paper", slug="stateless-deref", title="S")
    block = store.chunks.insert_chunks(ref.id, [ChunkInsert(ord=0, text="t")])[0]
    handle = handle_registry.format_handle("paper", block.id, chunk=True)

    with principal.bind("oauth:7"):
        # Two distinct session objects — the stateless SDK's
        # fresh-per-request stand-ins.
        with ledger.session_scope(_FakeSession()):
            runtime_with_store.dispatch("get", {"id": handle})
        # A restart loses process counters, but the owner/hour group stays.
        from precis import tool_ledger

        tool_ledger._SEQ_COUNTERS.clear()
        with ledger.session_scope(_FakeSession()):
            out, is_error = runtime_with_store.dispatch_with_status(
                "put", {"kind": "memory", "text": {"$ref": handle}}
            )
    assert not is_error, out
    assert "dereferenced text" in out

    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT session_id, seq FROM tool_calls "
            "WHERE session_id LIKE '%-st:%' ORDER BY seq"
        ).fetchall()
    assert len(rows) == 2
    (sid_a, seq_a), (sid_b, seq_b) = rows
    assert sid_a == sid_b and "st:oauth:7@" in sid_a
    assert seq_a < seq_b

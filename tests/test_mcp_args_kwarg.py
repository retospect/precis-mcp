"""Tests for the MCP boundary `args=` kwarg on the `get` tool.

The `get` tool exposes a generic `args: dict | None` kwarg that lets
view-specific parameters (e.g. python's callgraph `entry`/`depth`,
runtrace `argv`/`timeout`) cross the MCP boundary without bloating
the four-tool surface.

These tests exercise the shared ``get`` callable end-to-end with a
runtime backing it. They mount the runtime onto the module-level
``_runtime`` slot in :mod:`precis.tools.core` (where the verb lives
after the shared-tool-registry refactor) for the duration of each
test, mirroring how the FastMCP loop wires it up via
``server._init_runtime`` at boot.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolResult

from precis.dispatch import Hub
from precis.handlers.python import PythonHandler
from precis.python_index import RepoCache
from precis.runtime import PrecisRuntime
from precis.tools import core as tools_core


def _body(out: Any) -> str:
    """Pull the text body out of a tool result.

    The MCP boundary returns ``str`` on success and a ``CallToolResult``
    with ``isError=True`` on failure (so the protocol-level flag is
    correct — see MCP critic MAJOR on errors-as-strings). Tests that
    just want to grep the textual body don't care which shape they
    got; this helper papers over the difference.
    """
    if isinstance(out, CallToolResult):
        # Successful tools return a single TextContent block; errors
        # carry the same shape with isError=True.
        return out.content[0].text  # type: ignore[union-attr]
    return out


def _is_error(out: Any) -> bool:
    """True when the tool result carries the protocol-level error flag."""
    return isinstance(out, CallToolResult) and bool(out.isError)


def _summary_line(body: str, prefix: str) -> str:
    """The ``prefix`` summary line with the volatile corpus cost note
    stripped (gr525769): which call paid the cold build is runtime
    variance, not payload."""
    line = next(ln for ln in body.splitlines() if ln.startswith(prefix))
    return re.sub(
        r" · (?:cold corpus|corpus refresh)[^·]*?later calls reuse it", "", line
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def server_runtime(tmp_path: Path, runtime: PrecisRuntime) -> Iterator[PrecisRuntime]:
    """Mount a `runtime` instance into ``precis.tools.core._runtime``
    and add a python handler pointing at a fixture repo, so
    ``tools_core.get(...)`` can be invoked directly the way FastMCP
    would call it.

    The fixture repo carries a single module so callgraph + outline
    paths have something to render.
    """
    # Build a tiny indexable repo.
    pkg = tmp_path / "demo" / "demopkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "m.py").write_text(
        "def helper():\n    return 1\n\n\ndef main():\n    return helper()\n",
        encoding="utf-8",
    )

    # Splice a python handler into the runtime's registry by
    # invoking ``_register_with`` directly. Under the new dispatch
    # layer the registry is a flat (kind, verb, mode) -> callable
    # table plus a handlers-by-kind map; ``_register_with`` mutates
    # both in one step, atomic for the caller.
    py = PythonHandler(hub=Hub(), roots={"demo": tmp_path / "demo"}, cache=RepoCache())
    py._register_with(runtime.hub)

    # ``tools.core._get_runtime()`` reads this module-level slot;
    # mounting our test runtime here makes every verb-call below
    # use the seeded runtime instead of lazy-building a real one.
    tools_core._runtime = runtime
    try:
        yield runtime
    finally:
        tools_core._runtime = None


# ---------------------------------------------------------------------------
# Reserved-key validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "shadowed",
    [{"id": "demo"}, {"view": "outline"}, {"q": "x"}, {"kind": "python"}],
)
def test_args_rejects_reserved_keys(
    server_runtime: PrecisRuntime, shadowed: dict
) -> None:
    """Passing kind/id/view/q inside args= is a programming mistake;
    surface it at the MCP boundary so the recovery hint is sharp."""
    out = tools_core.get(kind="python", id="demo", args=shadowed)
    assert _is_error(out)
    body = _body(out)
    assert "[error:BadInput]" in body
    assert "shadows the explicit kwargs" in body


def test_args_reserved_check_lists_all_overlaps(
    server_runtime: PrecisRuntime,
) -> None:
    """Multiple overlapping keys all surface in the message."""
    out = tools_core.get(kind="python", id="demo", args={"id": "x", "view": "outline"})
    assert _is_error(out)
    body = _body(out)
    assert "'id'" in body and "'view'" in body


# ---------------------------------------------------------------------------
# Pass-through to handler
# ---------------------------------------------------------------------------


def test_args_passes_through_to_python_callgraph(
    server_runtime: PrecisRuntime,
) -> None:
    """The whole point: `entry=` and `depth=` reach the python handler
    via args= and produce a real callgraph response."""
    out = tools_core.get(
        kind="python",
        id="demo",
        view="callgraph",
        args={"entry": "demopkg.m.main", "depth": 2},
    )
    assert "Static call graph from demo/demopkg/m.py/main" in out
    assert "depth=2" in out
    assert "demo/demopkg/m.py/helper" in out


def test_args_pass_through_supports_cross_repo_flag(
    server_runtime: PrecisRuntime,
) -> None:
    """`cross_repo=True` is a bool that must survive JSON-ish transport."""
    out = tools_core.get(
        kind="python",
        id="demo",
        view="callgraph",
        args={"entry": "demopkg.m.main", "depth": 1, "cross_repo": True},
    )
    assert "cross-repo" in out


def test_args_none_is_noop(server_runtime: PrecisRuntime) -> None:
    """`args=None` (the default) leaves the dispatch payload identical
    to the no-args code path."""
    with_none = tools_core.get(kind="python", id="demo", view="toc")
    explicit_none = tools_core.get(kind="python", id="demo", view="toc", args=None)
    # Observation times and reparse/reuse counts vary between calls; the
    # navigation payload and indexed identity must be unchanged by args=None.
    assert (
        with_none.partition("\n\nPython content:\n")[2]
        == explicit_none.partition("\n\nPython content:\n")[2]
    )
    assert with_none.splitlines()[0] == explicit_none.splitlines()[0]
    for prefix in ("checkout:",):
        # The corpus cost note (gr525769) marks the call that paid the
        # cold build — runtime variance, not a payload difference.
        assert _summary_line(with_none, prefix) == _summary_line(explicit_none, prefix)
    assert "demopkg" in with_none


def test_args_empty_dict_is_noop(server_runtime: PrecisRuntime) -> None:
    """An empty dict shouldn't cause any reserved-key error or change
    behaviour. Treat it the same as no args."""
    out = tools_core.get(kind="python", id="demo", view="toc", args={})
    assert "[error:" not in out
    assert "demopkg" in out


# ---------------------------------------------------------------------------
# Bad inputs from the handler still surface
# ---------------------------------------------------------------------------


def test_args_with_bad_value_surfaces_handler_error(
    server_runtime: PrecisRuntime,
) -> None:
    """If the handler rejects an arg (e.g. callgraph depth out of range),
    the error round-trips back through the runtime's error renderer
    rather than crashing."""
    out = tools_core.get(
        kind="python",
        id="demo",
        view="callgraph",
        args={"entry": "demopkg.m.main", "depth": 999},
    )
    assert _is_error(out)
    body = _body(out)
    assert "[error:BadInput]" in body
    assert "depth must be" in body


def test_args_callgraph_unknown_entry_returns_not_found(
    server_runtime: PrecisRuntime,
) -> None:
    out = tools_core.get(
        kind="python",
        id="demo",
        view="callgraph",
        args={"entry": "demopkg.m.does_not_exist"},
    )
    assert _is_error(out)
    body = _body(out)
    assert "[error:NotFound]" in body
    assert "callgraph entry" in body


# ---------------------------------------------------------------------------
# Backwards compatibility — existing tools still work without args=
# ---------------------------------------------------------------------------


def test_get_without_args_still_works(server_runtime: PrecisRuntime) -> None:
    out = tools_core.get(kind="python", id="demo", view="outline")
    assert "demopkg" in out
    assert "[error:" not in out


def test_handle_through_get_tool_unchanged(server_runtime: PrecisRuntime) -> None:
    out = tools_core.get(kind="handle", id=648264)
    assert "sticky otter" in out


def test_expected_root_crosses_mcp_boundary(server_runtime: PrecisRuntime) -> None:
    """The identity assertion reaches the handler through generic args."""
    handler = server_runtime.hub.handler_for("python")
    assert isinstance(handler, PythonHandler)
    root = handler.roots["demo"]
    out = tools_core.get(kind="python", id="demo", args={"expected_root": str(root)})
    assert not _is_error(out)
    wrong = tools_core.get(
        kind="python", id="demo", args={"expected_root": str(root / "other")}
    )
    assert _is_error(wrong)
    assert "root mismatch" in _body(wrong)
    assert handler.roots == {"demo": root}


def test_delete_verb_forwards_base_sha(monkeypatch) -> None:
    from precis.tools import core as tools_core

    seen: dict = {}

    def fake_dispatch(verb, payload, ctx=None):
        seen["verb"], seen["payload"] = verb, payload
        return "ok"

    monkeypatch.setattr(tools_core, "_dispatch", fake_dispatch)
    out = tools_core.delete(kind="python", id="r/m.py~L1-L2", base_sha="abcd1234")
    assert out == "ok"
    assert seen["verb"] == "delete"
    assert seen["payload"]["base_sha"] == "abcd1234"


def test_link_verb_forwards_note(monkeypatch) -> None:
    """td658272/gr657066: ``note=`` is declared on the wire verb so
    ``StructureHandler.link``'s documented call reaches dispatch —
    before it was declared the call TypeError'd at the verb itself."""
    seen: dict = {}

    def fake_dispatch(verb, payload, ctx=None):
        seen["verb"], seen["payload"] = verb, payload
        return "ok"

    monkeypatch.setattr(tools_core, "_dispatch", fake_dispatch)
    out = tools_core.link(
        kind="structure", id="s1", target="paper:pa1", note="designed because"
    )
    assert out == "ok"
    assert seen["verb"] == "link"
    assert seen["payload"]["note"] == "designed because"

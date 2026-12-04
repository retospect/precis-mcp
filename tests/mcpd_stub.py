"""Stub kinds and a fake core, for tests of the dispatch host.

The stub plugins are what a real kind wrapper looks like to the host: tagged
actions whose body is one ``call.verb(verb, kind, **flat)``. ``FakeCore``
stands in for the seven core verbs (``precis.tools.TOOL_REGISTRY``), records
what reached them and answers as a test says, so a host test needs no
database and no handler.

``ask`` runs tool calls against a real FastMCP over in-memory streams with the
host's tools registered through the production ``_offload_sync`` seam.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from mcp.client.session import ClientSession
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent
from mcp_dispatch import GET, Dispatch, Plugin, action, searches
from mcp_dispatch.tags import CREATE, DESTROY

from precis import server
from precis.mcpd.host import Host, build_dispatch
from precis.mcpd.tools import register_dispatch_tools
from precis.mcpd.wire import LEGACY_VERBS
from precis.tools import TOOL_REGISTRY


class Memory(Plugin):
    """Notes that are kept: short text with tags and links."""

    @action(GET)
    def get(
        self,
        call: Any,
        *,
        id: str | list[str] | None = None,
        view: str | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a note or list them.

        Args:
            id: A handle such as me1, or a list of them.
            view: How to show it.
            extent: How much of it.

        Example: get {"path": "memory/get", "id": "me1"}
        """
        return call.verb("get", "memory", id=id, view=view, extent=extent)

    @action(CREATE)
    def put(
        self,
        call: Any,
        *,
        title: str | None = None,
        text: str | None = None,
        tags: list[str] | None = None,
    ) -> str:
        """Add a note.

        Args:
            title: Its title.
            text: Its text.
            tags: Tags to give it.
        """
        return call.verb("put", "memory", title=title, text=text, tags=tags)

    @action(CREATE)
    def edit(
        self,
        call: Any,
        *,
        id: str | None = None,
        find: str | None = None,
        text: str | None = None,
    ) -> str:
        """Change a note's text.

        Args:
            id: The handle.
            find: The text to replace.
            text: What replaces it.
        """
        return call.verb("edit", "memory", id=id, find=find, text=text)

    @action(CREATE)
    def tag(
        self, call: Any, *, id: str | None = None, add: list[str] | None = None
    ) -> str:
        """Tag a note.

        Args:
            id: The handle.
            add: Tags to add.
        """
        return call.verb("tag", "memory", id=id, add=add)

    @action(DESTROY)
    def delete(self, call: Any, *, id: str | None = None) -> str:
        """Delete a note.

        Args:
            id: The handle.
        """
        return call.verb("delete", "memory", id=id)

    @searches(kinds=["memory"])
    def search(
        self, call: Any, *, q: str | None = None, page_size: int | None = None
    ) -> str:
        """Find notes.

        Args:
            q: What to look for, in plain words.
            page_size: How many answers at most.

        Example: search {"q": "ligand", "t": "memory"}
        """
        return call.verb("search", "memory", q=q, page_size=page_size)


class Paper(Plugin):
    """Papers that were read."""

    @action(GET)
    def get(self, call: Any, *, id: str | None = None) -> str:
        """Read a paper.

        Args:
            id: A handle such as pa12.
        """
        return call.verb("get", "paper", id=id)

    @searches(kinds=["paper"])
    def search(self, call: Any, *, q: str | None = None) -> str:
        """Find papers.

        Args:
            q: What to look for.
        """
        return call.verb("search", "paper", q=q)


class Gripe(Plugin):
    """Complaints about the tool itself."""

    @action(CREATE)
    def put(self, call: Any, *, text: str | None = None) -> str:
        """File a gripe.

        Args:
            text: Command, expected, actual.
        """
        return call.verb("put", "gripe", text=text)

    @action(DESTROY)
    def delete(self, call: Any, *, id: str | None = None) -> str:
        """Delete a gripe.

        Args:
            id: The handle.
        """
        return call.verb("delete", "gripe", id=id)


class Plain(Plugin):
    """A package whose action never reaches core, like precis-static's."""

    @action(GET)
    def echo(self, call: Any, *, q: str | None = None) -> str:
        """Say it back.

        Args:
            q: The text.
        """
        from mcp_dispatch import DispatchError

        if not q:
            raise DispatchError(
                "BadInput",
                "echo needs `q`",
                hint='get {"path": "plain/echo", "q": "hi"}',
            )
        return f"echo {q}"


STUB_KINDS: dict[str, type[Plugin]] = {
    "memory": Memory,
    "paper": Paper,
    "gripe": Gripe,
    "plain": Plain,
}


def stub_dispatch() -> Dispatch:
    return build_dispatch(STUB_KINDS)


def stub_host(**options: Any) -> Host:
    return Host(stub_dispatch(), **options)


Reply = Callable[[str, dict[str, Any]], Any]


def _default_reply(verb: str, kwargs: dict[str, Any]) -> str:
    shown = ", ".join(f"{k}={v!r}" for k, v in kwargs.items() if k != "ctx")
    return f"{verb}({shown})"


class FakeCore:
    """The seven core verbs, recording what reaches them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reply: Reply = _default_reply

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeCore:
        for verb in LEGACY_VERBS:
            monkeypatch.setitem(TOOL_REGISTRY[verb], "func", self._verb(verb))
        return self

    def _verb(self, verb: str) -> Callable[..., Any]:
        def run(**kwargs: Any) -> Any:
            self.calls.append((verb, {k: v for k, v in kwargs.items() if k != "ctx"}))
            return self.reply(verb, kwargs)

        return run

    @property
    def verbs(self) -> list[str]:
        return [verb for verb, _ in self.calls]


def mcp_for(host: Host) -> FastMCP:
    mcp = FastMCP("host-test")
    register_dispatch_tools(mcp, host, offload=server._offload_sync)
    return mcp


def ask(host: Host, *calls: tuple[str, dict[str, Any]]) -> list[CallToolResult]:
    """Each ``(tool, arguments)`` over one real in-memory MCP session."""
    mcp = mcp_for(host)

    async def go() -> list[CallToolResult]:
        async with create_connected_server_and_client_session(mcp) as session:
            return [await session.call_tool(tool, args) for tool, args in calls]

    return asyncio.run(go())


def list_tools(host: Host) -> list[Any]:
    mcp = mcp_for(host)

    async def go() -> list[Any]:
        async with create_connected_server_and_client_session(mcp) as session:
            assert isinstance(session, ClientSession)
            return (await session.list_tools()).tools

    return asyncio.run(go())


def text_of(result: CallToolResult) -> str:
    return "".join(
        block.text for block in result.content if isinstance(block, TextContent)
    )

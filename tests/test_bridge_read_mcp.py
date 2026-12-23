"""A bridge MCP client can invoke only its scoped reads over stdio."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from precis.acting_user import BRIDGE_READ_KINDS_ENV

# Boot the same FastMCP registry and read-only tool filter as serve, with a
# deterministic read implementation and no database or provider calls.
_SERVE = """
from precis import server

async def read(**kwargs):
    return "scoped read"

for name in ("get", "search"):
    server.mcp._tool_manager.get_tool(name).fn = read
server._restrict_to_read_verbs(server.mcp)
server.mcp.run(transport="stdio")
"""


def test_bridge_stdio_exposes_only_reads_and_checks_kind() -> None:
    asyncio.run(_assert_scoped_stdio())


async def _assert_scoped_stdio() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", _SERVE],
        env={
            "PRECIS_CORE_KINDS": "memory,seal,todo",
            BRIDGE_READ_KINDS_ENV: "todo,skill",
            "PRECIS_MCP_PROFILE": "typed",
        },
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as mcp:
        await mcp.initialize()
        assert {tool.name for tool in (await mcp.list_tools()).tools} == {
            "get",
            "search",
        }
        assert not (await mcp.call_tool("get", {"kind": "todo", "id": "td1"})).isError
        assert (await mcp.call_tool("get", {"kind": "python", "id": "x"})).isError
        assert (await mcp.call_tool("search", {"kind": "todo,job", "q": "x"})).isError
        assert (await mcp.call_tool("search", {"q": "x"})).isError
        assert (await mcp.call_tool("put", {"kind": "todo", "text": "x"})).isError


# The same serve in the dispatch profile: a tool takes one JSON object, so the
# stand-in read takes the whole object.
_SERVE_DISPATCH = """
from precis import server

async def read(arguments, ctx=None):
    return "scoped read"

for name in ("get", "search"):
    server.mcp._tool_manager.get_tool(name).fn = read
server._restrict_to_read_verbs(server.mcp)
server.mcp.run(transport="stdio")
"""


def test_bridge_stdio_in_the_dispatch_profile_judges_the_path_kind_and_t() -> None:
    asyncio.run(_assert_scoped_dispatch_stdio())


async def _assert_scoped_dispatch_stdio() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", _SERVE_DISPATCH],
        env={
            "PRECIS_CORE_KINDS": "memory,seal,todo",
            BRIDGE_READ_KINDS_ENV: "todo,skill",
            "PRECIS_MCP_PROFILE": "dispatch",
        },
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as mcp:
        await mcp.initialize()
        assert {tool.name for tool in (await mcp.list_tools()).tools} == {
            "get",
            "search",
        }
        served: list[tuple[str, dict[str, Any]]] = [
            ("get", {"path": "todo/get", "id": "td1"}),
            ("get", {"path": "skill/get", "id": "toc"}),
            ("get", {"path": "todo/?"}),
            ("search", {"t": "todo", "q": "x"}),
            ("search", {"t": "todo,skill", "q": "x"}),
        ]
        for tool, arguments in served:
            assert not (await mcp.call_tool(tool, arguments)).isError, (tool, arguments)
        refused: list[tuple[str, dict[str, Any]]] = [
            ("get", {"path": "python/get", "id": "x"}),
            ("get", {"path": "memory/?"}),
            ("get", {"path": "?"}),
            ("get", {"path": "todo/put", "text": "x"}),
            ("get", {"kind": "todo", "id": "td1"}),
            ("search", {"t": "todo,job", "q": "x"}),
            ("search", {"t": "*", "q": "x"}),
            ("search", {"q": "x"}),
            ("search", {"path": "todo/get", "q": "x"}),
            ("get", {"calls": [{"path": "todo/get"}, {"path": "job/get"}]}),
            ("create", {"path": "todo/put", "text": "x"}),
            ("destroy", {"path": "todo/delete", "id": "td1"}),
        ]
        for tool, arguments in refused:
            assert (await mcp.call_tool(tool, arguments)).isError, (tool, arguments)

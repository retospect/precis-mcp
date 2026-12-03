"""A bridge MCP client can invoke only its scoped reads over stdio."""

from __future__ import annotations

import asyncio
import sys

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
        env={BRIDGE_READ_KINDS_ENV: "paper,skill", "PRECIS_MCP_PROFILE": "typed"},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as mcp:
        await mcp.initialize()
        assert {tool.name for tool in (await mcp.list_tools()).tools} == {
            "get",
            "search",
        }
        assert not (await mcp.call_tool("get", {"kind": "paper", "id": "p1"})).isError
        assert (await mcp.call_tool("get", {"kind": "python", "id": "x"})).isError
        assert (await mcp.call_tool("search", {"kind": "paper,job", "q": "x"})).isError
        assert (await mcp.call_tool("search", {"q": "x"})).isError
        assert (await mcp.call_tool("put", {"kind": "paper", "text": "x"})).isError

"""A bridge MCP client can invoke only its scoped reads over stdio."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from asa_bot import bridge_policy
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
        env={BRIDGE_READ_KINDS_ENV: "paper,skill", "PRECIS_MCP_PROFILE": "dispatch"},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as mcp:
        await mcp.initialize()
        assert {tool.name for tool in (await mcp.list_tools()).tools} == {
            "get",
            "search",
        }
        served: list[tuple[str, dict[str, Any]]] = [
            ("get", {"path": "paper/get", "id": "p1"}),
            ("get", {"path": "skill/get", "id": "toc"}),
            ("get", {"path": "paper/?"}),
            ("search", {"t": "paper", "q": "x"}),
            ("search", {"t": "paper,skill", "q": "x"}),
        ]
        for tool, arguments in served:
            assert not (await mcp.call_tool(tool, arguments)).isError, (tool, arguments)
        refused: list[tuple[str, dict[str, Any]]] = [
            ("get", {"path": "python/get", "id": "x"}),
            ("get", {"path": "memory/?"}),
            ("get", {"path": "?"}),
            ("get", {"path": "paper/put", "text": "x"}),
            ("get", {"kind": "paper", "id": "p1"}),
            ("search", {"t": "paper,job", "q": "x"}),
            ("search", {"t": "*", "q": "x"}),
            ("search", {"q": "x"}),
            ("search", {"path": "paper/get", "q": "x"}),
            ("get", {"calls": [{"path": "paper/get"}, {"path": "job/get"}]}),
            ("create", {"path": "paper/put", "text": "x"}),
            ("destroy", {"path": "paper/delete", "id": "p1"}),
        ]
        for tool, arguments in refused:
            assert (await mcp.call_tool(tool, arguments)).isError, (tool, arguments)


def test_the_bridge_allows_the_two_read_tools_in_both_profiles() -> None:
    """The tool names a bridge turn may call are the same in the typed and the
    dispatch profile; ``create`` and ``destroy`` are never among them."""
    assert {"get", "search"} == bridge_policy.READ_VERBS
    assert bridge_policy.MCP_TOOLS == ("mcp__precis__get", "mcp__precis__search")
    allowed = bridge_policy.CLI_ARGS[bridge_policy.CLI_ARGS.index("--allowedTools") + 1]
    assert allowed.split(",") == list(bridge_policy.MCP_TOOLS)
    for tool in ("create", "destroy", "put", "edit", "delete", "tag", "link"):
        assert f"mcp__precis__{tool}" not in allowed


def test_the_bridge_serve_is_read_only_with_its_kind_list_in_its_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "mcp.json"
    source.write_text(
        json.dumps(
            {"mcpServers": {"precis": {"command": "precis", "args": ["serve"]}}}
        ),
        encoding="utf-8",
    )
    target = tmp_path / "bridge.json"
    bridge_policy.write_read_config(
        source,
        target,
        acting_user="someone",
        allowed_kinds=frozenset({"skill", "paper"}),
        disabled_kinds="web",
        conv_slug="cv1",
        call_source="chat",
    )
    server = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["precis"]
    assert "--read-only" in server["args"]
    assert server["env"][BRIDGE_READ_KINDS_ENV] == "paper,skill"
    # the profile pin is the switch's to change; the gates judge either
    assert server["env"]["PRECIS_MCP_PROFILE"] == "typed"
    # the list the bridge writes replaces the sandbox allowlist: a kind the
    # allowlist serves is refused, one it does not serve is allowed
    from precis.workers.executors._sandbox_read_mcp import kind_refusal

    assert kind_refusal("get", "memory") is None
    assert kind_refusal("get", "paper") is not None
    monkeypatch.setenv(BRIDGE_READ_KINDS_ENV, server["env"][BRIDGE_READ_KINDS_ENV])
    assert kind_refusal("get", "memory") is not None
    assert kind_refusal("get", "paper") is None

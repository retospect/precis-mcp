"""MCP annotations and metadata on each profile's tools/list response."""

from __future__ import annotations

import asyncio
from types import ModuleType

import pytest
from mcp.types import ListToolsResult

from tests.test_token_budget import profile_server as profile_server

_READ = {"readOnlyHint": True}
_WRITE = {"readOnlyHint": False, "destructiveHint": False}
_DELETE = {"readOnlyHint": False, "destructiveHint": True}


@pytest.mark.parametrize(
    ("profile_server", "expected"),
    [
        pytest.param(
            "typed",
            {
                "get": _READ,
                "search": _READ,
                "put": _WRITE,
                "edit": _WRITE,
                "delete": _DELETE,
                "tag": _WRITE,
                "link": _WRITE,
            },
            id="typed",
        ),
        pytest.param(
            "dispatch",
            {
                "get": {**_READ, "openWorldHint": False},
                "search": {**_READ, "openWorldHint": False},
                "create": {**_WRITE, "openWorldHint": False},
                "destroy": {**_DELETE, "openWorldHint": False},
            },
            id="dispatch",
        ),
    ],
    indirect=["profile_server"],
)
def test_tools_list_annotations_and_eager_loading(
    profile_server: ModuleType, expected: dict[str, dict[str, bool]]
) -> None:
    result = ListToolsResult(tools=asyncio.run(profile_server.mcp.list_tools()))
    wire = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert {tool["name"]: tool["annotations"] for tool in wire["tools"]} == expected
    assert {
        tool["name"]: tool["_meta"]["anthropic/alwaysLoad"] for tool in wire["tools"]
    } == dict.fromkeys(expected, True)

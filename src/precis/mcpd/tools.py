"""Register the host's four tools with a FastMCP server.

Each tool takes one JSON object, not a fixed signature, so the tool object is
the library's ``PathTool`` shape: the whole object goes to the host, FastMCP
does no argument validation, and a ``CallToolResult`` the host returns passes
through (``convert_result`` returns it verbatim, as ``core.py`` relies on).
The registration touches a private SDK attribute (``mcp._tool_manager``), as
``server.py`` already does.

The sync body (check, run, shape) goes through the server's own
``_offload_sync``, passed in as ``offload``: the fair semaphore, the in-flight
count, the detached-call log and the call-latency record stay exactly as they
are for the old tools. This module does not import ``precis.server``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.tools.base import Tool as McpTool
from mcp.server.fastmcp.utilities.func_metadata import func_metadata
from mcp_dispatch import mcp_tools

from precis.mcpd.host import Host

#: ``precis.server._offload_sync``: wraps a sync callable to run off the loop
Offload = Callable[[Callable[..., Any]], Callable[..., Awaitable[Any]]]


def _shape(path: str) -> str:  # only its metadata is used: text in, text out
    return path


class PathTool(McpTool):
    """A tool whose arguments are not a fixed signature."""

    async def run(
        self,
        arguments: dict[str, Any],
        context: Any = None,
        convert_result: bool = False,
    ) -> Any:
        result = await self.fn(arguments, context)
        return self.fn_metadata.convert_result(result) if convert_result else result


def _caller(
    host: Host, tool: str, offload: Offload
) -> Callable[[Mapping[str, Any], Any], Awaitable[Any]]:
    def run_tool(
        arguments: Mapping[str, Any],
        ctx: Any = None,
        kind: str | None = None,
        view: str | None = None,
        verb: str | None = None,
    ) -> Any:
        # kind, view and verb are for the offload wrapper (calllat, the
        # detached-call log): today's words for what this request is
        return host.execute(tool, arguments, ctx)

    # the wrapper's fallback verb for its logs is the function's name
    run_tool.__name__ = tool
    offloaded = offload(run_tool)

    async def call(arguments: Mapping[str, Any], ctx: Any) -> Any:
        verb, kind, view = host.describe(tool, arguments)
        return await offloaded(
            arguments=arguments, ctx=ctx, kind=kind, view=view, verb=verb
        )

    return call


def register_dispatch_tools(mcp: FastMCP, host: Host, *, offload: Offload) -> None:
    """Add the four tools to ``mcp``, in the order a client sees them.

    ``offload`` is ``precis.server._offload_sync``. Annotations come from the
    library (``get`` and ``search`` read only, ``create`` writes, ``destroy`` is
    destructive); every tool is always loaded by the client.
    """
    registry = host.registry
    for tool in mcp_tools.listed(registry):
        mcp._tool_manager._tools[tool.name] = PathTool(
            fn=_caller(host, tool.name, offload),
            name=tool.name,
            title=None,
            description=tool.description,
            parameters=mcp_tools.schema(tool),
            fn_metadata=func_metadata(_shape, structured_output=False),
            is_async=True,
            context_kwarg=None,
            annotations=mcp_tools.tool_annotations(tool),
            meta={"anthropic/alwaysLoad": True},
        )

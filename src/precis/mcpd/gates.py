"""What the scope gates see of a request in the mcp-dispatch form."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mcp_dispatch.errors import DispatchError
from mcp_dispatch.registry import Registry

from precis.mcpd import routes
from precis.mcpd.wire import Refusal, to_legacy


def request_calls(
    registry: Registry, tool: str, arguments: Mapping[str, Any]
) -> list[tuple[str, dict[str, Any]] | Refusal] | None:
    """The legacy ``(verb, payload)`` of each call a request would run.

    Parses with ``registry.batch``, the function the host re-parses with, so
    both sides read the same calls. ``None`` when the batch cannot be read:
    nothing will run, and the host answers the same ``DispatchError``.
    """
    try:
        batch = routes.batch(registry, tool, arguments)
    except DispatchError:
        return None
    items = (arguments,) if batch is None else batch.calls
    # A whole file or inventory needs access to Oracle as a whole. A
    # particular entry's grant alone must never expose an entire tradition.
    return [
        ("get", {"kind": "oracle"})
        if tool == "get" and str(item.get("path", "")).strip() == "package-file/get"
        else to_legacy(tool, item)
        for item in items
    ]

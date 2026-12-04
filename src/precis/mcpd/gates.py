"""What the scope gates see of a request in the mcp-dispatch form."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mcp_dispatch.errors import DispatchError
from mcp_dispatch.registry import Registry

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
        batch = registry.batch(arguments, tool)
    except DispatchError:
        return None
    if batch is None:
        return [to_legacy(tool, arguments)]
    return [to_legacy(tool, item) for item in batch.calls]

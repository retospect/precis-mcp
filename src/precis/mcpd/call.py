"""Run a wrapper action through the full precis verb with its MCP context."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from mcp.server.fastmcp import Context
from mcp.types import CallToolResult, ImageContent, TextContent

from precis.content import core_kind_for
from precis.errors import BadInput
from precis.mcpd.calls import render
from precis.mcpd.wire import TOOL_VERBS
from precis.tools import TOOL_REGISTRY, core
from precis.tools.mcp_slim import fold_call


@dataclass
class ToolResult:
    """The fitted core text and MCP content the host sends for one item."""

    text: str
    is_error: bool
    images: list[ImageContent]


@dataclass
class PrecisCall:
    """The host creates one per item, including each member of a batch."""

    ctx: Context | None
    tool: str
    # Bound keys distinguish an omitted optional argument from explicit null.
    supplied: frozenset[str] | None = None
    result: ToolResult | None = field(default=None, init=False)

    @cached_property
    def actor(self) -> str:
        """Trusted attribution shared with the host's content doors."""
        from precis.dispatch import content_viewer
        from precis.runtime.dispatch import request_actor

        if (
            core._runtime is not None
            and (store := core._runtime.hub.live_store) is not None
        ):
            if viewer := content_viewer(store):
                return viewer
        return request_actor()

    @property
    def code_anchors(self) -> Any:
        from precis.content.handler import ContentHandler
        from precis.mcpd.code_anchors import CodeAnchors

        if core._runtime is None:
            return None
        doors = {
            kind: door
            for kind in ("memory", "todo")
            if isinstance((door := core._runtime.hub.handler_for(kind)), ContentHandler)
        }
        return CodeAnchors(doors, self.tool == "create") if doors else None

    @property
    def groups(self) -> tuple[int, ...] | None:
        """Current installs apply credential gates in Python."""
        return None

    @property
    def may_fetch(self) -> bool:
        from precis.content import gate

        who = gate.principal()
        return (
            os.environ.get("PRECIS_ALLOW_FETCH") == "1"
            and not who.read_only
            and "doc" not in who.disabled
            and who.owner
            and who.credential is None
            and self.actor != "agent"
        )

    @property
    def may_spend(self) -> bool:
        return self.may_fetch and os.environ.get("PRECIS_ALLOW_SPEND") == "1"

    @contextmanager
    def connection(self) -> Iterator[Any]:
        """One plugin transaction on the live store, with a bound identity."""
        from mcp_dispatch import DispatchError

        from precis.content import gate

        if gate.principal().credential is not None:
            raise DispatchError(
                "Denied",
                "This plugin needs an unrestricted store session",
                hint="use the scoped content doors",
            )
        store = core._get_runtime().hub.live_store
        if store is None:
            raise DispatchError(
                "Unavailable", "A store is required", hint="use a store-backed host"
            )
        _ = self.actor  # Resolve the viewer before borrowing a connection.
        with store.pool.connection() as conn, conn.transaction():
            yield conn

    def verb(self, verb: str, kind: str | None, /, **flat: Any) -> str:
        """Fold the action's arguments and invoke the registered core verb."""
        native = dict(flat)
        if verb not in TOOL_VERBS.get(self.tool, ()):
            return self._refuse(
                f"{verb!r} does not go through the `{self.tool}` tool",
                hint=render("get", "?"),
            )

        explicit = flat.pop("args", None)
        if explicit is not None and not isinstance(explicit, dict):
            return self._refuse('"args" must be an object', hint=self._help(verb, kind))

        # Search's paging rules inspect both levels together. When a wrapper
        # supplies args.<key>, validate the entire call before folding only
        # the flat keys: the explicit keys already have their final location.
        check_nested = verb == "search" and bool(explicit)
        if check_nested:
            checked = fold_call(verb, kind, {**flat, "args": explicit})
            if checked.refusal is not None:
                return self._stash(checked.refusal)
        folded = fold_call(verb, kind, flat, refuse=not check_nested)
        if folded.refusal is not None:
            return self._stash(folded.refusal)
        kwargs = folded.call
        if explicit:
            kwargs["args"] = {**kwargs.get("args", {}), **explicit}

        entry = TOOL_REGISTRY[verb]
        signature = entry["signature"]
        if "ctx" in signature.parameters:
            kwargs["ctx"] = self.ctx
        try:
            signature.bind(**kwargs)
        except TypeError as exc:
            return self._refuse(f"{verb}(...): {exc}", hint=self._help(verb, kind))
        if self.supplied is not None and core_kind_for(kind) is not None:
            if "args" in native:
                native["__extras__"] = native.pop("args")
            assert kind is not None
            token = core._TYPED_CONTENT_CALL.set((verb, kind, native))
            try:
                return self._stash(entry["func"](**kwargs))
            finally:
                core._TYPED_CONTENT_CALL.reset(token)
        return self._stash(entry["func"](**kwargs))

    def _help(self, verb: str, kind: str | None) -> str:
        return render(self.tool, f"{kind}/{verb}?" if kind else f"{verb}?")

    def _refuse(self, message: str, *, hint: str) -> str:
        body = core._get_runtime().render_error(BadInput(message, next=hint))
        return self._stash(core._validation_error(body))

    def _stash(self, value: str | CallToolResult) -> str:
        if isinstance(value, str):
            self.result = ToolResult(value, False, [])
        else:
            text = "\n".join(
                p.text for p in value.content if isinstance(p, TextContent)
            )
            images = [p for p in value.content if isinstance(p, ImageContent)]
            self.result = ToolResult(text, value.isError, images)
        return self.result.text

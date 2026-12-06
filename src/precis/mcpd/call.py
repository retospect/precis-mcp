"""Run a wrapper action through the full precis verb with its MCP context."""

from __future__ import annotations

from dataclasses import dataclass, field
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

"""precis.handlers.gtd.GtdHandler"""

from __future__ import annotations

from typing import Any

from mcp_dispatch import CREATE, GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "gtd"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Gtd(Plugin):
    """The owner's private inbox: capture an item and read it back."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one captured inbox item by its gt<N> id.

        There is no list or search read; any other address is not found.

        Args:
            id: The captured item, written as gt<N>, e.g. "gt12".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Always refused here: an inbox item has no graph node. Omit it, e.g. "fisheye".

        Returns:
            The item as "gt<N> [list/state] text", then the text as first captured.

        Example:
            get {"path": "gtd/get", "id": "gt12"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        text: str | dict[str, str] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Capture one thing into the owner's private inbox.

        Capture only: pass text and no id.

        Args:
            id: Must be omitted; any id is refused, e.g. "gt12".
            text: The thing to capture: not blank, at most 4000 UTF-8 bytes, no control
                characters except newline and tab, e.g. "Check the cooling loop before Friday.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            "Captured: <text>. gt<N>" with the new item's id.

        Example:
            create {"path": "gtd/put", "text": "Check the cooling loop before Friday."}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

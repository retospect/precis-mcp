"""precis.handlers.handle.HandleHandler"""

from __future__ import annotations

from typing import Any

from mcp_dispatch import CREATE, GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "handle"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Handle(Plugin):
    """Converter between a numeric ref id and a spoken word handle."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: str | None = None,
        q: str | None = None,
        of_kind: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        candidate_kind: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Convert between a numeric ref id and its spoken word handle.

        id=648264 returns two words ("brave dog"), or three with a clash note
        when another live ref shares the pair. The words are not accepted as
        id= by other kinds.

        Args:
            id: The numeric ref id to convert; a list of ids returns one "id = words" line each, e.g. 648264.
            view: Not used by this kind; omit it, e.g. "list".
            q: Words to convert back: three words return the number, two words the live refs sharing that pair; with candidate_kind, a description returns spoken-name candidates, e.g. "amber brave dog".
            of_kind: With a two-word q, only refs of this kind, e.g. "memory".
            page: With a two-word q, which page of the candidates, from 1; refused with a number id, e.g. 2.
            page_size: With a two-word q, candidates per page, default 20, at most 100, e.g. 20.
            candidate_kind: With a descriptive q and no id: "paper", "gripe", "todo" or "memory"; up to five candidates come back, e.g. "paper".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Refused: a handle has no graph neighbourhood to read; omit it, e.g. "fisheye".

        Returns:
            The word form for an id, the number for a full word handle, or the
            candidate list for a pair or phrase.

        Example:
            get {"path": "handle/get", "id": 648264}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        text: str | dict[str, str] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Pin this session's word-handle switch: while on, rows gain a word column.

        Refused when there is no live MCP session or connector credential.

        Args:
            text: "on" or "off", e.g. "on". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation of the switch state.

        Example:
            create {"path": "handle/put", "text": "on"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

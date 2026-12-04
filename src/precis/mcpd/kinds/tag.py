"""precis.handlers.tag.TagHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "tag"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "get": {
        "extent": "a tag is a vocabulary row, not a graph node; the eye ladder always refuses it",
    }
}


class Tag(Plugin):
    """Tag."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        page: int | None = None,
        page_size: int | None = None,
        scope: str | None = None,
        ring: dict[str, Any] | None = None,
    ) -> str:
        """List tags in use, or read metadata and sample refs for one tag.

        Tags are read here; add or remove them with the tag verb on the owning kind.

        Args:
            id: One tag, e.g. "topic:co2-capture", "STATUS:done" or a bare flag
                "pinned". Omit it to list tags most-used first.
            page: Which page of the tag list, counting from 1, e.g. 2.
            page_size: How many tags at most on one list page, e.g. 20.
            scope: Only when listing (no id): tags used on this kind, e.g. "paper".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.

        Returns:
            A usage-counted table of tag slugs, or one tag's axis, live and
            cumulative counts, first and last use, and up to five sample refs.

        Example:
            get {"path": "tag/get", "id": "topic:co2-capture"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        scope: str | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Find existing tags by exact wording or meaning.

        Lexical substring hits come first; semantic hits are appended when an
        embedder is available. q is required unless scope lists one kind's tags.

        Args:
            q: Tag words or meaning to find, e.g. "carbon capture".
            page: Which page of each hit stream, counting from 1, e.g. 2.
            page_size: How many lexical and semantic hits at most per page, e.g. 20.
            scope: Used only when q is empty: lists the tags used on this kind
                instead, e.g. "paper".
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Matching tag slugs with usage counts, divided into lexical and
            semantic sections; use a returned slug as id on get.

        Example:
            search {"q": "carbon capture", "t": "tag"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

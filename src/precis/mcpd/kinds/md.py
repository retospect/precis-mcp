"""precis.handlers.md.MdHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "md"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Md(Plugin):
    """Read-only hybrid index over configured workspace markdown roots."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: Literal["outline", "source"] | None = None,
        q: str | None = None,
        max_bytes: int | str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read markdown roots, one file or section, or a batch of addresses.

        No id lists the configured roots; a root alone gives its overview. This kind is read-only.

        Args:
            id: Root alias, file or heading address, or a list of addresses,
                e.g. "docs/conventions/shipping.md~Long form".
            view: outline (the default for a file) gives its headings; source gives
                the whole file text and needs a file id.
            q: Find matching passages inside the file named by id, e.g. "ship gate".
            max_bytes: With a list id, byte budget before the answer pages, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the neighbourhood instead of the plain page, e.g. "fisheye".

        Returns:
            The root index or overview, a heading outline, full source, one
            section, matching passages, or one block per id in a batch.

        Example:
            get {"path": "md/get", "id": "docs/conventions/shipping.md", "view": "outline"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        scope: str | None = None,
        page_size: int | None = None,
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
        """Search indexed workspace markdown by words and meaning.

        Args:
            q: The query text; required, e.g. "ship gate".
            scope: One root alias, subtree or file to search; default is every root, e.g. "docs/conventions".
            page_size: How many hits at most, default 10, e.g. 20.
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
            Ranked block addresses with scores, heading breadcrumbs, file lines
            and excerpts; the headline says how much semantic coverage indexed.

        Example:
            search {"q": "ship gate", "t": "md", "scope": "docs"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

"""precis.handlers.part.PartHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "part"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Part(Plugin):
    """Part."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['brief', 'categories', 'facts', 'footprint', 'pinmap'] accepted=['brief', 'categories', 'facts', 'footprint', 'pinmap'] skills=['categories', 'facts', 'footprint']
        view: Literal["brief", "categories", "facts", "footprint", "pinmap"]
        | None = None,
        max_bytes: int | str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one LCSC/JLCPCB catalog part, its datasheet extract, footprint or the category tree.

        `id` is the LCSC C-number; a pasted lcsc.com or jlcpcb.com product URL is accepted too.

        Args:
            id: The catalog part C-number, any letter case or product URL; a list reads several parts in order. Required, except with view "categories", where it is a category path, e.g. "C25804".
            view: "brief" is the datasheet distillation, "facts" its machine-shaped pin table, "footprint" the cached pad geometry, "pinmap" only pad number to pin name, "categories" browses the live JLCPCB taxonomy (id "Capacitors/Supercapacitors" lists a leaf's parts).
            max_bytes: For a list of ids, the caller's byte bound before the answer pages, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the part's graph neighbourhood instead of its catalog page, e.g. "fisheye".

        Returns:
            The catalog row with manufacturer part, package, stock, Basic flag, datasheet state and part handle;
            a batch gives one block per id, with misses named.

        Example:
            get {"path": "part/get", "id": "C25804"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        category: str | None = None,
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
        """Find assemblable LCSC/JLCPCB catalog parts by electrical spec, package or manufacturer part.

        Results are hard-filtered to parts JLCPCB can assemble, then ranked Basic-first, turnover and price.

        Args:
            q: Required. The part specification or keyword query; a C-number is a point lookup, e.g. "0.1uF 0402 X7R 16V".
            category: Only parts whose category name contains this text, e.g. "Capacitors".
            page_size: How many results at most (default 20), e.g. 20.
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
            Rows with LCSC C-number, manufacturer part, description, Basic flag, stock, restocks, package and price.
            On a catalog miss the live JLCPCB listing is searched and its hits are catalogued.

        Example:
            search {"q": "0.1uF 0402 X7R 16V", "t": "part"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

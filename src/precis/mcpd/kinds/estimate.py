"""precis_estimate.handler.EstimateHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "estimate"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Estimate(Plugin):
    """Millisecond semi-empirical chemistry workups for compositions and held structures."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: str | None = None,
        q: str | None = None,
        mode: str | None = None,
        cursor: str | None = None,
        limit: Any = None,
        rel: str | None = None,
        of_kind: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        ttl_days: int | None = None,
        refresh: bool | None = None,
        no_fetch: bool | None = None,
        literal: bool | None = None,
        context: Any = None,
        meta_key: str | None = None,
        against: str | int | None = None,
        ops: list[dict[str, Any]] | None = None,
        quest: str | int | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Run or read a cached composition/structure chemistry workup.

        These rows are hypothesis generators, not evidence for a ruling; validate before citing.
        Composition tier takes q (element symbols); structure tier takes a held structure's handle as id.

        Args:
            id: A structure handle for the structure tier, e.g. "st245406"; otherwise the composition query when q is absent, or a cached estimate to search with q.
            view: "panel" is the ordinary workup (the default); "compare" needs a structure id and against and adds the numeric delta table, e.g. "compare".
            q: Element symbols or a concatenated formula for the composition tier, e.g. "Pd Zr H"; an unknown symbol is refused. With a cached id, text to find inside it.
            mode: "refresh" recomputes the cached answer, e.g. "refresh".
            cursor: Has no effect; estimate serves no links view, e.g. "<cursor from the answer>".
            limit: Has no effect; estimate serves no links view, e.g. 20.
            rel: Has no effect; estimate serves no links view, e.g. "cites".
            of_kind: Has no effect; estimate serves no links view, e.g. "structure".
            tags: Tags to add to the cached ref, each plain or AXIS:value, e.g. ["SPACE:design"].
            untags: Tags to remove from the cached ref, e.g. ["STATUS:draft"].
            ttl_days: Freshness in days for a fresh compute; answers default to pinned, so a positive value only shortens it, e.g. 7.
            refresh: Recompute instead of reading the stored copy; same as mode "refresh".
            no_fetch: Read only what is stored; never compute a missing answer.
            literal: Has no effect on estimate; composition tokens are always canonicalised.
            context: With id and q, lines around each match, default 3, at most 25, e.g. 5.
            meta_key: Has no effect; estimate serves no raw view, e.g. "symbols".
            against: With view "compare", the other structure's handle, e.g. "st237458".
            ops: With a structure id, operation objects applied to a copy of that structure as a what-if; the held design is untouched, e.g. [{"op": "add_atom_site", "element": "H", "site": {"type": "hollow", "anchors": [1, 2, 3]}}].
            quest: With a structure id, the quest handle whose served structures ground dedup and own-campaign BEP scaling, e.g. "qu164903".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the cached ref's graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            The cached composition panel or structure workup with geometry lint, coordination/strain,
            symmetry, dedup and BEP rows; compare adds the delta table. The answer names the estimate ref.

        Example:
            get {"path": "estimate/get", "q": "Pd Zr H"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        page_size: int | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        folder: str | int | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Search cached estimate workup text block by block.

        Args:
            q: Words or exact text to find in cached estimate rows; required, e.g. "Pd Zr".
            mode: Retrieval mode: hybrid, lexical-only, semantic-only, or exact verbatim.
            page_size: How many results at most, default 10, e.g. 20.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Matching cached blocks with their estimate refs and scores; it never computes a new workup.

        Example:
            search {"q": "Pd Zr", "t": "estimate"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

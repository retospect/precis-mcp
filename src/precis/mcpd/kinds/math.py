"""precis.handlers.math.MathHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "math"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Math(Plugin):
    """Wolfram Alpha computation: facts, world data, conversions and math expressions, cached as searchable answers."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=[]
        view: Literal["body", "links"] | None = None,
        q: str | None = None,
        mode: str | None = None,
        cursor: str | None = None,
        limit: int | str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        ttl_days: int | None = None,
        refresh: bool | None = None,
        no_fetch: bool | None = None,
        literal: bool | None = None,
        context: int | str | None = None,
        meta_key: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Compute an answer through Wolfram Alpha, or read a cached answer.

        Costs a small fee per fresh query, so repeats read the cache: answers are pinned
        and never expire. For arithmetic on values you already have, prefer the free calc kind.
        With both id and q, id must name a cached answer and q only searches it; no other argument
        then, apart from tags, untags and context.

        Args:
            id: The question or expression; id and q alone are equivalent. With q or view "links", it may be a cached answer's id or handle, e.g. "population of Ireland".
            view: "body" reads the cached answer without fetching, not with refresh; "links" lists its links and needs it cached. Not with q.
            q: Alone, the same input id takes; with id, text to find inside the cached answer, e.g. "orbital period".
            mode: "refresh" computes again; no other mode is accepted, e.g. "refresh".
            cursor: With view "links", the cursor from the previous page, e.g. "out:123".
            limit: With view "links", how many link rows at most, e.g. 20.
            rel: With view "links", only links of this relation, e.g. "related-to".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            tags: Tags to put on the answer this call returns, e.g. ["bookmark"].
            untags: Tags to take off the answer this call returns, e.g. ["topic:old"].
            ttl_days: Freshness in days for a fresh compute; answers default to pinned, so this only shortens it, e.g. 30.
            refresh: Compute again instead of using the cache; same as mode "refresh".
            no_fetch: Read only what is already cached; never pay for a compute.
            literal: Has no effect on math; not allowed with id and q.
            context: With id and q, lines around each find match, default 3, at most 25, e.g. 5.
            meta_key: Has no effect; math serves no raw view, e.g. "query".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the answer's graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            The answer as formatted text with a Wolfram link, cache state and cost.
            Casing and whitespace variants of a query share one cache row. A failed compute
            is returned but not kept. No id or q, or "/recent", lists cached queries newest first.

        Example:
            get {"path": "math/get", "q": "orbital period of Jupiter"}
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
        """Search answers already computed and cached; this never calls Wolfram Alpha.

        Args:
            q: Words or a phrase to find in cached answers; required, e.g. "orbital period".
            mode: Match by meaning and words ("hybrid"), only meaning ("semantic"), keyword words ("lexical"), or the exact phrase ("verbatim").
            page_size: How many block hits at most, default 10, e.g. 20.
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
            Matching chunks from cached answers, each with a drill-in handle, score and preview.
            A question never computed before returns nothing — use get to compute it. A hit can
            be a stored failure row, so read the row before trusting it.

        Example:
            search {"q": "orbital period", "t": "math"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

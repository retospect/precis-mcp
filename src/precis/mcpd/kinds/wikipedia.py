"""precis.handlers.wikipedia.WikipediaHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "wikipedia"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "get": {"meta_key": "the kind has no raw view, so meta_key would be ignored"},
}


class Wikipedia(Plugin):
    """On-demand Wikipedia articles resolved from a query and cached as searchable text."""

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
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Resolve a topic to the best Wikipedia article, or read its cached extract.

        Pass a topic, not an exact title; Wikipedia search chooses the article.
        The extract is free to fetch, cached for seven days, and capped when very long.

        Args:
            id: The topic, a stored handle such as "wp42", a slug, a chunk selector, or "/recent", e.g. "CRISPR gene editing".
            view: "body" reads the cache without fetching; "links" lists the article's links.
            q: Alone, the topic to resolve; with id, text to find inside that stored article (view, mode, refresh, literal, ttl_days and paging arguments are then refused), e.g. "attention mechanism transformer".
            mode: "refresh" resolves and fetches again; no other mode is accepted, e.g. "refresh".
            cursor: With view "links", the cursor from the previous page, e.g. "out:123".
            limit: With view "links", how many link rows at most, e.g. 20.
            rel: With view "links", only links of this relation, e.g. "related-to".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            tags: Tags to put on the article this call returns, e.g. ["bookmark"].
            untags: Tags to take off the article this call returns, except the automatic ORIGIN:wikipedia tag, e.g. ["topic:old"].
            ttl_days: Days the article written by this call stays fresh instead of the default 7; 0 or less pins it, e.g. 30.
            refresh: Resolve and fetch again instead of using the cache.
            no_fetch: Read only what is already cached; fail rather than query Wikipedia.
            literal: Read the input verbatim as a topic, never as a cached ref's handle; canonicalisation still applies.
            context: With id and q, how many lines around each find match, capped at 25, e.g. 5.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the article's graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            The article's plain-text extract with its resolved title, article URL, cache state,
            cite handle and follow-up chunk reads. A topic with no match returns, and caches, a
            no-match note. Every article gets an ORIGIN:wikipedia tag, which keeps it out of
            cross-kind search. The links view returns the edge table; a bare or "/recent" call
            lists cached articles newest first.

        Example:
            get {"path": "wikipedia/get", "id": "CRISPR gene editing"}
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
        """Search Wikipedia articles already fetched; this never queries Wikipedia itself.

        Args:
            q: Words or a phrase to find in cached articles, e.g. "soft attention weights".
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
            Matching article chunks, each with a drill-in handle, score, article title and preview.
            Searching this kind explicitly includes Wikipedia hits that cross-kind search fences out.

        Example:
            search {"q": "soft attention weights", "t": "wikipedia"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> str:
        """Add or remove tags on one cached Wikipedia article.

        Removing the automatic ORIGIN:wikipedia provenance tag is not refused here,
        but the next get on the article stamps it again.

        Args:
            id: The article's stored handle, ref id or exact slug, e.g. "wp42".
            add: Tags to add, e.g. ["bookmark"].
            remove: Tags to remove, e.g. ["topic:old"].

        Returns:
            How many tags were added and removed, naming the article acted on.

        Example:
            create {"path": "wikipedia/tag", "id": "wp42", "add": ["bookmark"]}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["add", "remove"] | None = None,
        target: str | None = None,
        rel: str | None = None,
    ) -> str:
        """Link one cached Wikipedia article to another ref, or remove that link.

        Args:
            id: The article's stored handle, ref id or exact slug, e.g. "wp42".
            mode: "add" makes the link (the default); "remove" takes it away.
            target: The other ref as a handle or kind:id, e.g. "memory:42".
            rel: The relation to record; omit for "related-to", e.g. "supports".

        Returns:
            How many links were added and removed, naming the article acted on.

        Example:
            create {"path": "wikipedia/link", "id": "wp42", "target": "memory:42", "rel": "supports"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

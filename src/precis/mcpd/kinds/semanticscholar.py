"""precis.handlers.semanticscholar.SemanticScholarHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "semanticscholar"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "get": {"meta_key": "the kind has no raw view, so meta_key would be ignored"},
}


class Semanticscholar(Plugin):
    """Semantic Scholar paper search, identifier lookup and citation/author graph walks, cached as searchable listings."""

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
        exclude: list[str] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        ttl_days: int | None = None,
        refresh: bool | None = None,
        no_fetch: bool | None = None,
        literal: bool | None = None,
        complete: bool | None = None,
        cursor: str | None = None,
        limit: int | str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        context: int | str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Search Semantic Scholar, look up one paper, or walk its citation/author graph.

        The id chooses the mode: plain words run a topic search, an identifier resolves
        one paper, and a prefixed form walks a graph. Results are cached 30 days.

        Args:
            id: A topic in plain words, a bare or "doi:"-prefixed DOI, a bare or "arxiv:"-prefixed arXiv id, or a graph walk: "refs:<paper-id>", "cites:<paper-id>", "authors:<paper-id>" or "author:<authorId>", e.g. "refs:10.1038/nature12373".
            view: "body" reads the cache without fetching; "links" lists the stored ref's links.
            q: Alone, the same input id takes; with id, text to find inside that stored listing (view, mode, refresh, literal, ttl_days and paging arguments are then refused), e.g. "graph neural network force field".
            mode: "refresh" queries the API again; no other mode is accepted, e.g. "refresh".
            exclude: On a topic search only, drop papers already cited by a container: a paper slug or id, a draft handle, or a draft-chunk subtree, e.g. ["dr42"].
            tags: Tags to put on the listing this call returns, e.g. ["topic:force-fields"].
            untags: Tags to take off the listing this call returns, e.g. ["topic:old"].
            ttl_days: Days the listing written by this call stays fresh instead of the default 30; 0 or less pins it, e.g. 7.
            refresh: Query the API again instead of using the cache.
            no_fetch: Read only what is already cached; fail rather than query the API.
            literal: Read the input verbatim as the query, never as a cached ref's handle.
            complete: With id "author:<authorId>" only, walk the full paginated works list (up to 2000) instead of the capped top-50 table.
            cursor: With view "links", the cursor from the previous page, e.g. "out:123".
            limit: With view "links", how many link rows at most, e.g. 20.
            rel: With view "links", only links of this relation, e.g. "related-to".
            of_kind: With view "links", only links to refs of this kind, e.g. "paper".
            context: With id and q, how many lines around each find match, capped at 25, e.g. 5.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the listing's graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            A topic search renders the top 10 hits as a structured listing, each flagged
            held / stub / NEW against the corpus, with title, authors, year, venue, abstract,
            citation count and DOI or arXiv id. A lookup renders one paper the same way. The
            refs/cites walks list the cited or citing papers with their DOIs for acquisition;
            authors: lists a paper's authors with ORCID, h-index and the senior author flagged;
            author: renders that author's works as a compact ranked table with a corpus column.

        Example:
            get {"path": "semanticscholar/get", "id": "graph neural network force field"}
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
        """Search cached Semantic Scholar listings; only a DOI or arXiv id as q calls the API.

        A q that is a bare DOI or arXiv id is looked up on Semantic Scholar instead, like get.

        Args:
            q: Words or a phrase to find in cached search results and graph walks, e.g. "graph neural network force field".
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
            Matching chunks from cached listings, each with a drill-in handle, score and preview.
            A paper not yet fetched in any listing is not here — run get to query the live API.

        Example:
            search {"q": "graph neural network force field", "t": "semanticscholar"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

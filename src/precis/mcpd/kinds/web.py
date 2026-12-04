"""precis.handlers.web.WebHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "web"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "get": {"meta_key": "the kind has no raw view, so meta_key would be ignored"},
}


class Web(Plugin):
    """Cached readable web pages and repository snapshots fetched from public URLs."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['tree']
        view: Literal["body", "links", "tree"] | None = None,
        q: str | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        ttl_days: int | None = None,
        refresh: bool | None = None,
        no_fetch: bool | None = None,
        literal: bool | None = None,
        cursor: str | None = None,
        limit: int | str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        context: int | str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Fetch a public URL as readable Markdown, or read its cached page or repo snapshot.

        The first fetch of a URL reads the public web; later reads use the cache for seven days.
        A GitHub or GitLab repository root snapshots licence, readme and packaging files instead;
        read one file with id "web:<ref id>~<file path>".

        Args:
            id: The http(s) URL, a stored handle such as "wb42", a slug, a chunk selector, or "/recent", e.g. "https://blog.langchain.com/agentic-rag/".
            view: "body" reads the cache without fetching, "links" lists links, and "tree" lists a cached repository snapshot's files (never fetches; needs id or q naming the cached repo).
            q: Alone, the URL to fetch; with id, text to find inside that stored page (view, mode, refresh, literal, ttl_days and paging arguments are then refused), e.g. "retrieval-augmented generation".
            mode: "refresh" fetches the URL again; no other mode is accepted, e.g. "refresh".
            tags: Open tags (or CACHE/WATCH axes) to put on the page this call returns, e.g. ["bookmark"].
            untags: Tags to take off the page this call returns, e.g. ["read-later"].
            ttl_days: Days the page written by this call stays fresh instead of the default 7; 0 or less pins it, e.g. 30.
            refresh: Fetch the URL again instead of using the cache.
            no_fetch: Read only what is already cached; fail rather than fetch the URL.
            literal: Read the input verbatim as a URL, never as a cached ref's handle; URL canonicalisation still applies.
            cursor: With view "links", the cursor from the previous page, e.g. "out:123".
            limit: With view "links", how many link rows at most, e.g. 20.
            rel: With view "links", only links of this relation, e.g. "related-to".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            context: With id and q, how many lines around each find match, capped at 25, e.g. 5.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the page's graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            The readable article or PDF text, or a repository file/listing, with source URL,
            fetch date, cache state, cite handle and follow-up chunk reads. The links view returns
            the edge table; a bare or "/recent" call lists cached pages newest first.

        Example:
            get {"path": "web/get", "id": "https://blog.langchain.com/agentic-rag/"}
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
        """Search the text of web pages already fetched; this does not crawl or fetch new pages.

        Args:
            q: Words or a phrase to find in cached pages, e.g. "retrieval-augmented generation".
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
            Matching page chunks, each with a drill-in handle, score, page title and preview.

        Example:
            search {"q": "retrieval-augmented generation", "t": "web"}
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
        """Add or remove tags on one cached web page or repository snapshot.

        Open tags only, plus the CACHE and WATCH closed axes; other closed-axis tags are refused.

        Args:
            id: The page's stored handle, ref id or exact slug, e.g. "wb42".
            add: Tags to add, e.g. ["bookmark"].
            remove: Tags to remove, e.g. ["read-later"].

        Returns:
            How many tags were added and removed, naming the page acted on.

        Example:
            create {"path": "web/tag", "id": "wb42", "add": ["bookmark"]}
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
        """Link one cached web page or repository snapshot to another ref, or remove that link.

        Args:
            id: The page's stored handle, ref id or exact slug, e.g. "wb42".
            mode: "add" makes the link (the default); "remove" takes it away.
            target: The other ref as a handle or kind:id, e.g. "memory:42".
            rel: The relation to record; omit for "related-to", e.g. "cites".

        Returns:
            How many links were added and removed, naming the page acted on.

        Example:
            create {"path": "web/link", "id": "wb42", "target": "memory:42", "rel": "cites"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

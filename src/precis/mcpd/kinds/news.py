"""precis.handlers.news.NewsHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "news"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class News(Plugin):
    """News articles fetched on demand or polled from registered feeds, cached as searchable text."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['body', 'links', 'raw', 'log'] accepted=[] skills=[]
        view: Literal["body", "links", "raw", "log"] | None = None,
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
        """Fetch one news article by URL, or read a cached article.

        Articles are pinned in the cache: they never expire. The URL is canonicalised
        before lookup, so tracking parameters do not fork the entry.

        Args:
            id: The article URL, a stored handle such as "nw42", a slug, a chunk selector, or "/recent", e.g. "https://www.bbc.com/news/articles/abc123".
            view: "body" reads the cache without fetching, "links" lists links, "raw" the stored record, "log" its event trail.
            q: Alone, the article URL to fetch; with id, text to find inside that stored article
                (then view, mode, refresh, literal, ttl_days and paging arguments are refused),
                e.g. "semiconductor export controls".
            mode: "refresh" fetches the article again; no other mode is accepted, e.g. "refresh".
            cursor: With view "links", the cursor from the previous page, e.g. "out:123".
            limit: With view "links", how many link rows at most, e.g. 20.
            rel: With view "links", only links of this relation, e.g. "related-to".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            tags: Tags to put on the article this call returns, e.g. ["bookmark"].
            untags: Tags to take off the article this call returns, e.g. ["read-later"].
            ttl_days: Freshness override in days for the article written by this call; the default is pinned, so this only shortens it, e.g. 30.
            refresh: Fetch the article again instead of using the cache.
            no_fetch: Read only what is already cached; fail rather than fetch the URL.
            literal: Read the input verbatim as a URL, never as a cached ref's handle; URL canonicalisation still applies.
            context: With id and q, how many lines around each find match, capped at 25, e.g. 5.
            meta_key: With view "raw", show only this one field of the article's meta, whole, e.g. "url".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the article's graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            The extracted article text with its title, source URL, cache state, cite handle and
            follow-up chunk reads. Articles ingested from a registered feed carry the tags
            category:news, source:<slug> and, when dated, published:<date>. The links view returns
            the edge table, raw the stored record, log the event trail; a bare or "/recent" call
            lists cached articles newest first.

        Example:
            get {"path": "news/get", "id": "https://www.bbc.com/news/articles/abc123"}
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
        """Search the text of news articles already ingested; this never fetches new articles.

        Args:
            q: Words or a phrase to find in cached articles, e.g. "semiconductor export controls".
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

        Example:
            search {"q": "semiconductor export controls", "t": "news"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Register a subreddit or Mastodon account as a news feed source.

        Nothing is fetched now: the next scheduled news poll ingests the feed. A mistyped
        name is not caught here; the feed's first poll shows the error and backs off.

        Args:
            id: The source spec when text is not given, e.g. "reddit:r/python".
            text: The source spec: "reddit:r/<name>" (the r/ is optional) or "mastodon:<user>@<instance>", e.g. "mastodon:Gargron@mastodon.social". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: The feed's human label; omit for the derived default, e.g. "Python subreddit".
            tags: Tags stamped on every article this feed mints, e.g. ["topic:python"].
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The registered feed's id, resolved RSS URL and source:<slug> tag. Re-registering
            an existing feed is a no-op that re-enables a parked row. Articles from the feed
            appear in search as they are polled.

        Example:
            create {"path": "news/put", "text": "reddit:r/python"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> str:
        """Add or remove tags on one cached news article.

        Args:
            id: The article's stored handle, ref id or exact slug, e.g. "nw42".
            add: Tags to add, e.g. ["bookmark"].
            remove: Tags to remove, e.g. ["read-later"].

        Returns:
            How many tags were added and removed, naming the article acted on.

        Example:
            create {"path": "news/tag", "id": "nw42", "add": ["bookmark"]}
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
        """Link one cached news article to another ref, or remove that link.

        Args:
            id: The article's stored handle, ref id or exact slug, e.g. "nw42".
            mode: "add" makes the link (the default); "remove" takes it away.
            target: The other ref as a handle or kind:id, e.g. "memory:42".
            rel: The relation to record; omit for "related-to", e.g. "cites".

        Returns:
            How many links were added and removed, naming the article acted on.

        Example:
            create {"path": "news/link", "id": "nw42", "target": "memory:42", "rel": "cites"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

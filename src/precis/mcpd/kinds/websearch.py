"""precis.handlers.perplexity.WebsearchHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "websearch"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "get": {"meta_key": "the kind has no raw view, so meta_key would be ignored"},
}


class Websearch(Plugin):
    """Fast paid web search through Perplexity Sonar, cached after the first answer."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['body', 'links'] accepted=[] skills=['links']
        view: Literal["body", "links"] | None = None,
        q: str | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        ttl_days: int | None = None,
        refresh: bool | None = None,
        no_fetch: bool | None = None,
        literal: bool | None = None,
        no_sources: bool | None = None,
        max_bytes: int | None = None,
        cursor: str | None = None,
        limit: int | str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        context: int | str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Ask Perplexity Sonar a fast factual question, or read its cached answer.

        A new query is a paid web search (about $0.001); a stored handle, ref id or slug reads the cache.
        With no id, the recent cached answers are listed.

        Args:
            id: The question to ask, a stored ref handle such as "wx170350", a slug, "/recent", or a chunk range "<slug>~0..3" of a stored answer (never a new query), e.g. "who is the CEO of Anthropic".
            view: "body" reads one stored answer whole without fetching; "links" lists its links.
            q: Alone, the question to ask; with id, text to find inside that stored answer (view, mode, refresh, literal, ttl_days, no_sources, max_bytes and paging arguments are then refused), e.g. "post-quantum signature schemes".
            mode: "refresh" forces a new paid answer; no other mode is accepted, e.g. "refresh".
            tags: Open tags (or CACHE/WATCH axes) to put on the answer this call returns, e.g. ["topic:post-quantum"].
            untags: Tags to take off the answer this call returns, e.g. ["topic:old"].
            ttl_days: Days the answer written by this call stays fresh; the default is pinned, a stale one is asked again (paid) when read by its question, 0 or less pins it, e.g. 7.
            refresh: Force a new paid answer instead of using the cache.
            no_fetch: Read only what is already cached; fail rather than pay for a new answer.
            literal: Treat a lone bare-number or section-handle-shaped query as literal search text.
            no_sources: Omit the trailing Sources URL list from the returned text only; it stays cached.
            max_bytes: Return at most this many bytes of a whole answer, with an outline for the rest, e.g. 4096.
            cursor: With view "links", the cursor from the previous page, e.g. "out:123".
            limit: With view "links", how many link rows at most, e.g. 20.
            rel: With view "links", only links of this relation, e.g. "related-to".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            context: With id and q, how many lines around each find match, capped at 25, e.g. 5.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the answer's graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            The answer with inline citation markers and source links, its cite handle, cache cost,
            and follow-up reads; a links view returns the edge table.

        Example:
            get {"path": "websearch/get", "q": "who is the CEO of Anthropic"}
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
        """Search the text of websearch answers already cached; this never calls Perplexity.

        Args:
            q: Words or a phrase to find in cached answers, e.g. "post-quantum signature schemes".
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
            Matching answer chunks, each with a drill-in handle, score, answer title and preview.

        Example:
            search {"q": "post-quantum signature schemes", "t": "websearch"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["import"] | None = None,
        text: str | dict[str, str] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Store a Perplexity answer generated elsewhere as the cached answer for its query.

        Only mode "import" is accepted. The id must be the exact query a later get will use.

        Args:
            id: The original question text, e.g. "who is the CEO of Anthropic".
            mode: Must be "import".
            text: The Markdown answer to store, e.g. "Anthropic's CEO is Dario Amodei.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Not accepted here; import first, then use the tag action, e.g. ["topic:anthropic"].
            untags: Not accepted here; use the tag action after importing, e.g. ["topic:old"].
            link: Not accepted here; use the link action after importing, e.g. "memory:42".
            unlink: Not accepted here; use link with mode "remove", e.g. "memory:42".
            rel: Not accepted here; pass the relation on the link action, e.g. "related-to".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The stored answer's slug and block count. A repeat import of the same query replaces
            the current snapshot; later reads of that query cost nothing.

        Example:
            create {"path": "websearch/put", "id": "who is the CEO of Anthropic", "text": "Anthropic's CEO is Dario Amodei.", "mode": "import"}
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
        """Add or remove tags on one cached websearch answer.

        Open tags only, plus the CACHE and WATCH closed axes; other closed-axis tags are refused.

        Args:
            id: The answer's stored handle, ref id or exact slug, e.g. "wx170350".
            add: Tags to add, e.g. ["topic:post-quantum"].
            remove: Tags to remove, e.g. ["topic:old"].

        Returns:
            How many tags were added and removed, naming the answer acted on.

        Example:
            create {"path": "websearch/tag", "id": "wx170350", "add": ["topic:post-quantum"]}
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
        """Link one cached websearch answer to another ref, or remove that link.

        Args:
            id: The answer's stored handle, ref id or exact slug, e.g. "wx170350".
            mode: "add" makes the link (the default); "remove" takes it away.
            target: The other ref as a handle or kind:id, e.g. "memory:42".
            rel: The relation to record; omit for "related-to", e.g. "supports".

        Returns:
            How many links were added and removed, naming the answer acted on.

        Example:
            create {"path": "websearch/link", "id": "wx170350", "target": "memory:42", "rel": "supports"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

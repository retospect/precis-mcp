"""precis.handlers.youtube.YouTubeHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "youtube"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "get": {"meta_key": "the kind has no raw view, so meta_key would be ignored"},
}


class Youtube(Plugin):
    """YouTube video transcripts fetched by id or URL and cached as timestamped searchable chunks."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['languages', 'body', 'toc', 'links'] accepted=[] skills=['languages', 'toc']
        view: Literal["languages", "body", "toc", "links"] | None = None,
        q: str | None = None,
        mode: str | None = None,
        languages: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        page: int | None = None,
        page_size: int | None = None,
        no_fetch: bool | None = None,
        refresh: bool | None = None,
        ttl_days: int | None = None,
        literal: bool | None = None,
        cursor: str | None = None,
        limit: int | str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        context: int | str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Fetch a YouTube video's transcript by id or URL, or read a cached transcript.

        Free, no API key; a transcript stays fresh 30 days. Never fan out parallel fetches:
        YouTube throttles bursts, and a throttled call refuses with a backoff hint.

        Args:
            id: The 11-character video id, any YouTube URL form, a stored handle such as "yt42", a chunk selector like "dQw4w9WgXcQ~0..3", or "/recent", e.g. "https://youtu.be/dQw4w9WgXcQ".
            view: "languages" asks YouTube which transcript tracks the video has (needs id), "toc" maps a cached transcript's chunks, "body" reads the cache without fetching, "links" lists links.
            q: Alone, the video id or URL; with id, text to find inside that stored transcript (view, mode, refresh, literal, languages, ttl_days, page and paging arguments are then refused), e.g. "attention is all you need".
            mode: "refresh" fetches the transcript again; no other mode is accepted, e.g. "refresh".
            languages: Comma-separated transcript language preference, cached separately per language set; default "en", e.g. "en,es".
            tags: Open tags (or CACHE/WATCH axes) to put on the transcript this call returns, e.g. ["bookmark"].
            untags: Tags to take off the transcript this call returns, e.g. ["watch-later"].
            page: With id "/recent" or a bare call, which page of the cached-video listing, counting from 1; refused on a transcript read, e.g. 2.
            page_size: With id "/recent" or a bare call, how many rows per page; refused on a transcript read, e.g. 20.
            no_fetch: Read only what is already cached; fail rather than fetch from YouTube.
            refresh: Fetch the transcript again instead of using the cache.
            ttl_days: Freshness override in days for the transcript written by this call; 0 or less pins it, e.g. 30.
            literal: Read the input verbatim as a video reference, never as a cached ref's handle.
            cursor: With view "links", the cursor from the previous page, e.g. "out:123".
            limit: With view "links", how many link rows at most, e.g. 20.
            rel: With view "links", only links of this relation, e.g. "related-to".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            context: With id and q, how many lines around each find match, capped at 25, e.g. 5.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the video's graph neighbourhood instead of its transcript, e.g. "fisheye".

        Returns:
            The transcript text with the watch link, cache state and cite handle. A long transcript
            returns its head plus a chunk outline naming the first range read; chunks are time-windowed
            with start/end seconds. The toc view maps every chunk, languages the available tracks,
            links the edge table; a bare or "/recent" call lists cached videos newest first.

        Example:
            get {"path": "youtube/get", "id": "dQw4w9WgXcQ"}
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
        page: int | None = None,
        per_paper: int | None = None,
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
        """Search video titles, channels and cached transcript text; this never fetches new videos.

        Args:
            q: Words or a phrase to find, e.g. "transformer architecture explained".
            mode: Match by meaning and words ("hybrid"), only meaning ("semantic"), keyword words ("lexical"), or the exact phrase ("verbatim").
            page_size: How many results at most on one page, 1 to 100, default 10, e.g. 20.
            page: Which page of the results, counting from 1, e.g. 2.
            per_paper: How many transcript hits at most from one video, default 1, e.g. 3.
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
            One row per matching video, fusing title and channel matches with transcript-chunk
            hits, each with its handle, score and preview.

        Example:
            search {"q": "transformer architecture explained", "t": "youtube"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        ids: list[str] | None = None,
        languages: str | None = None,
        op: Literal["fetch_many"] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Enqueue one background job that fetches many transcripts serially.

        This is the only way to fetch a list of videos: never run parallel get calls,
        which trip YouTube's throttle together. Already-cached ids are skipped.

        Args:
            id: Not accepted; the video list goes in ids, e.g. "dQw4w9WgXcQ".
            tags: Tags to put on the fetch job, e.g. ["topic:llm"].
            untags: Not accepted on this verb; passing a list is refused, e.g. ["watch-later"].
            ids: Required. The videos to fetch, each an 11-char id or any YouTube URL form, at most 2000, e.g. ["dQw4w9WgXcQ", "https://youtu.be/9bZkp7q19f0"].
            languages: Comma-separated transcript language preference for every fetch, e.g. "en,de".
            op: Required; the only operation is "fetch_many".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The queued job's id; the job walks the ids serially on a worker, backing off about
            60 seconds on each throttle instead of failing. Re-submitting the same id set reuses
            the existing job. Read the job for per-id progress.

        Example:
            create {"path": "youtube/put", "op": "fetch_many", "ids": ["dQw4w9WgXcQ"]}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

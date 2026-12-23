"""Generated Content wrapper for precis.content.kinds.seal.SealHandler.

Regenerate with scripts/gen_mcpd_wrappers.py --core --kind seal.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward_content

KIND = "seal"
RENAMES: dict[str, dict[str, str]] = {}
EXCLUDED: dict[str, dict[str, str]] = {}


class Seal(Plugin):
    """A pinned witness on a memory revision."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | list[str | int] | None = None,
        view: Literal[
            "full", "summary", "keywords", "fisheye", "meta", "links", "history"
        ]
        | None = None,
        depth: int | None = None,
        limit: int | None = None,
        mark: Literal["read"] | None = "read",
        max_fanout: int = 20,
        working: bool = False,
        before: str | int | None = None,
    ) -> str:
        """Read one or more handles with a shared depth-1 fisheye.

        Full shows only the focus. The default shows the newest visible log
        entries and unique neighbors. Use before to page through older entries.

        Args:
            id: Existing record handle or numeric id; get/tag also accept ordered lists, e.g. "me12".
            view: Default is a shared depth-1 fisheye. full is title plus exact text alone; meta is Record JSON, links lists edges, history is change JSON; fisheye composes depth/limit, e.g. "full". Accepted: full, summary, keywords, fisheye, meta, links, history.
            depth: Fisheye hop depth, an integer from 1 to 3; default 1. Without a view it reads the fisheye, e.g. 1.
            limit: Positive fisheye neighbourhood cap (default 60; without a view it reads the fisheye); kinds declaring /open also use this as a page size from 1 to 100 (default 10); kinds keeping a body use it as the size of the body window, e.g. 10.
            mark: Read attention marker; null skips attention, e.g. "read". Accepted: read.
            max_fanout: Show hubs with more than this many links without expanding them, e.g. 20.
            working: Read your private draft for each focus, e.g. true. Defaults to committed text.
            before: Show older visible log entries before this piece handle, e.g. "tc12".

        Returns:
            Rendered blocks in caller order, with per-handle errors in a batch; one handle without a view is its depth-1 fisheye.

        Example:
            get {"path": "seal/get", "id": "me12"}
        """
        return forward_content(call, "get", KIND, locals())

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        sort: str | None = None,
        mode: str | None = "both",
        tags: list[str] | None = None,
        without: list[str] | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        under: str | int | None = None,
        parent: str | int | None = None,
        owner: str | None = None,
        where: dict[str, Any] | None = None,
        limit: int = 10,
        offset: int = 0,
        view: Literal["summary", "keywords", "full"] | None = None,
        count: bool | str = False,
    ) -> str:
        """Find this type through Content, preserving its ranking and projections.

        Args:
            q: Query text; absent, blank or * lists records, e.g. "migration".
            sort: Sort lexical matches or listings by newest first, e.g. "recency".
            mode: Words/meaning combination; spelling ignores case and surrounding whitespace. Meaning needs an embedder; both discloses lexical fallback, e.g. "both". Accepted: words, lexical, meaning, semantic, both, hybrid.
            tags: Tag names; creation merges kind and session defaults by namespace, e.g. ["SPACE:repo-dev"].
            without: Exclude records carrying these tag names, e.g. ["STATUS:closed"].
            since: Inclusive ISO timestamp bound (naive timestamps mean UTC), e.g. "2026-01-01T00:00:00Z".
            until: ISO timestamp upper bound (naive timestamps mean UTC), e.g. "2027-01-01T00:00:00Z".
            under: Existing ancestor handle or positive id; no depth fence, e.g. "me12".
            parent: Existing direct parent handle or positive id, e.g. "me12".
            owner: Owner filter forwarded to Content, e.g. "user:reader".
            where: Content data filters, e.g. {"type": "reference"}.
            limit: Page size, an integer from 1 to 100; default 10, e.g. 10.
            offset: Nonnegative integer page offset; default 0, e.g. 10.
            view: Search projection; lists use the kind default, queries use summary. Where supported, index includes selected tags and stored hook, e.g. "summary". Accepted: summary, keywords, full.
            count: true counts records; a nonempty string counts a tag namespace. Counts with q refuse, e.g. "SPACE".

        Returns:
            Ranked blocks, count JSON, or namespace count JSON; a full page includes the next offset call.

        Example:
            search {"t": "seal", "q": "migration", "mode": "words"}
        """
        return forward_content(call, "search", KIND, locals())

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        level: str | None = None,
        expect: str | None = None,
        model: str | None = None,
        vendor: str | None = None,
        text: str | None = None,
    ) -> str:
        """Pin the exact current revision. Robo seals require independent verification.

        Args:
            id: Existing record to append to: a comment where the kind declares comments (tags and link apply to that record), or pieces at the end of its body where the kind keeps one, e.g. 12.
            level: Seal level, human or robo, e.g. "robo".
            expect: Current memory hash required to sign it, e.g. "<64 hex>".
            model: Verifier model matching the independent review, e.g. "gpt-6".
            vendor: Verifier vendor matching the independent review, e.g. "openai".
            text: Exact stored prose, e.g. "One claim with its evidence.".

        Returns:
            Created record handle and title.

        Example:
            create {"path": "seal/put", "text": "One claim with its evidence."}
        """
        return forward_content(call, "put", KIND, locals())


WRAPPER = Seal

"""Generated Content wrapper for precis.content.kinds.memory.MemoryHandler.

Regenerate with scripts/gen_mcpd_wrappers.py --core --kind memory.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward_content

KIND = "memory"
RENAMES: dict[str, dict[str, str]] = {}
EXCLUDED: dict[str, dict[str, str]] = {}


class Memory(Plugin):
    """Stored prose and its graph neighbourhood."""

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
        offset: int = 0,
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
            offset: For one handle with view="links", skip this many visible links. Start at 0 and follow the returned next call, e.g. 10.

        Returns:
            Rendered blocks in caller order, with per-handle errors in a batch; one handle without a view is its depth-1 fisheye.

        Example:
            get {"path": "memory/get", "id": "me12"}
        """
        return forward_content(call, "get", KIND, locals())

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        sort: str | None = None,
        sealed: str | None = None,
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
        view: Literal["summary", "keywords", "full", "index"] | None = None,
        count: bool | str = False,
    ) -> str:
        """Find this type through Content, preserving its ranking and projections.

        Args:
            q: Query text; absent, blank or * lists records, e.g. "migration".
            sort: Sort lexical matches or listings by newest first, e.g. "recency".
            sealed: Restrict memory revisions by seal state, e.g. "human", "robo", "stale", "unsealed".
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
            view: Search projection; lists use the kind default, queries use summary. Where supported, index includes selected tags and stored hook, e.g. "summary". Accepted: summary, keywords, full, index.
            count: true counts records; a nonempty string counts a tag namespace. Counts with q refuse, e.g. "SPACE".

        Returns:
            Ranked blocks, count JSON, or namespace count JSON; a full page includes the next offset call.

        Example:
            search {"t": "memory", "q": "migration", "mode": "words"}
        """
        return forward_content(call, "search", KIND, locals())

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        text: str | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        link: str | int | None = None,
        rel: str | None = None,
        links: list[dict[str, Any]] | None = None,
        evidence: Any = None,
        expires: Any = None,
        hook: Any = None,
        order: Any = None,
        rule: Any = None,
        type: Any = None,
        warrant: Any = None,
    ) -> str:
        """Store prose or a comment, logging opted-in attempts before validation.

        Args:
            text: Exact stored prose, e.g. "One claim with its evidence.".
            title: Explicit title; put otherwise derives it from the first nonempty text line, e.g. "Evidence scope".
            tags: Tag names; creation merges kind and session defaults by namespace, e.g. ["SPACE:repo-dev"].
            meta: Writable kind data object; use meta or data, with no duplicate flat keys, e.g. {"hook": "Start here"}.
            data: Alias for meta; copied historical keys survive edits, e.g. {"hook": "Start here"}.
            link: One existing readable record to link on creation; never lazily creates targets, e.g. "me12".
            rel: Alias for relation on link; initial relation on put defaults to related-to, e.g. "cites".
            links: Typed links added atomically alongside link, e.g. [{"target":"me12", "rel":"cites"}].
            evidence: Proof covered by the memory hash, e.g. [{"id":"cp12","quote":"exact passage","hash":"<64 hex>"}].
            expires: Stored expiry value; no duration normalization or expiry policy, e.g. "2027-01-01T00:00:00Z".
            hook: Stored index hook; any JSON value, with no one-line validation, e.g. "Start here".
            order: Stored ordering data; any JSON value, e.g. 1.
            rule: Stored argument rule; any JSON value, e.g. "The cited source supports the claim".
            type: Stored data type; any JSON value, with no legacy enum validation, e.g. "reference".
            warrant: Stored argument warrant; any JSON value, e.g. "The conditions match".

        Returns:
            Created record handle and title.

        Example:
            create {"path": "memory/put", "text": "One claim with its evidence."}
        """
        return forward_content(call, "put", KIND, locals())

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["replace", "find-replace"] = "replace",
        text: str | None = None,
        title: str | None = None,
        meta: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        old: str | None = None,
        new: str | None = None,
        find: str | None = None,
        expect: str | None = None,
        evidence: Any = None,
        expires: Any = None,
        hook: Any = None,
        order: Any = None,
        rule: Any = None,
        type: Any = None,
        warrant: Any = None,
    ) -> str:
        """Replace prose, retitle, merge permitted data or splice one exact anchor.

        Args:
            id: Existing record handle or numeric id; get/tag also accept ordered lists, e.g. "me12".
            mode: replace updates text/title/data; find-replace splices find with text. Both modes also support one exact old/new anchor where applicable, e.g. "replace". Accepted: replace, find-replace.
            text: Exact stored prose, e.g. "One claim with its evidence.".
            title: Explicit title; put otherwise derives it from the first nonempty text line, e.g. "Evidence scope".
            meta: Writable kind data object; use meta or data, with no duplicate flat keys, e.g. {"hook": "Start here"}.
            data: Alias for meta; copied historical keys survive edits, e.g. {"hook": "Start here"}.
            old: Nonempty exact passage occurring once; pass with new and without text, e.g. "old claim".
            new: Replacement for old; empty text deletes the anchor, e.g. "revised claim".
            find: Exact unique anchor for mode=find-replace, replaced by text; cannot combine with old/new, e.g. "old claim".
            expect: Current SHA-256 hex hash from meta; stale edits refuse atomically, e.g. "<64 hex digits>".
            evidence: Proof covered by the memory hash, e.g. [{"id":"cp12","quote":"exact passage","hash":"<64 hex>"}].
            expires: Stored expiry value; no duration normalization or expiry policy, e.g. "2027-01-01T00:00:00Z".
            hook: Stored index hook; any JSON value, with no one-line validation, e.g. "Start here".
            order: Stored ordering data; any JSON value, e.g. 1.
            rule: Stored argument rule; any JSON value, e.g. "The cited source supports the claim".
            type: Stored data type; any JSON value, with no legacy enum validation, e.g. "reference".
            warrant: Stored argument warrant; any JSON value, e.g. "The conditions match".

        Returns:
            Edited record handle and title; optimistic conflicts refuse.

        Example:
            create {"path": "memory/edit", "id": "me12", "title": "Revised claim"}
        """
        return forward_content(call, "edit", KIND, locals())

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        replaced_by: str | int | None = None,
        restore: bool = False,
    ) -> str:
        """Retire or restore a record, optionally naming a live successor.

        On a kind whose comments are part of its record (gripe, todo) a
        comment is not deleted: add a comment that corrects it.

        Args:
            id: Existing record handle or numeric id; get/tag also accept ordered lists, e.g. "me12".
            replaced_by: Optional live successor of the same kind; tags/edges stay on the retired record, e.g. "me13".
            restore: Restore the named record instead of retiring it; cannot combine with replaced_by, e.g. true.

        Returns:
            Retirement or restoration receipt, with a restore call after retirement.

        Example:
            destroy {"path": "memory/delete", "id": "me12"}
        """
        return forward_content(call, "delete", KIND, locals())

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: str | int | list[str | int] | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> str:
        """Apply named tags and declared status releases to one record or an atomic batch.

        Args:
            id: Existing record handle or numeric id; get/tag also accept ordered lists, e.g. "me12".
            add: Nonempty tag names to add atomically; namespace values replace existing values. System-owned names refuse, e.g. ["project:tools"].
            remove: Tag names to remove atomically; absent tags report unchanged, e.g. ["project:old"].

        Returns:
            Per-record tag changes and resulting tags.

        Example:
            create {"path": "memory/tag", "id": "me12", "add": ["project:tools"]}
        """
        return forward_content(call, "tag", KIND, locals())

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        relation: str | None = None,
        target: str | int | None = None,
        note: str | None = None,
        remove: bool = False,
        rel: str | None = None,
    ) -> str:
        """Link existing records, accepting the legacy rel spelling.

        Args:
            id: Existing record handle or numeric id; get/tag also accept ordered lists, e.g. "me12".
            relation: Registered edge relation; pass relation or rel, e.g. "cites".
            target: One existing readable core record handle or positive id; selectors and lazy targets refuse, e.g. "me13".
            note: Optional edge note text; no legacy verdict ledger or reason validation, e.g. "Supports the claim".
            remove: Whether to remove this edge; omitted means add, e.g. false.
            rel: Alias for relation on link; initial relation on put defaults to related-to, e.g. "cites".

        Returns:
            Both endpoint orientations of the stored or removed edge.

        Example:
            create {"path": "memory/link", "id": "me12", "relation": "cites", "target": "me13"}
        """
        return forward_content(call, "link", KIND, locals())


WRAPPER = Memory

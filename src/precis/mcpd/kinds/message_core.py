"""Generated Content wrapper for precis.content.kinds.message.MessageHandler.

Regenerate with scripts/gen_mcpd_wrappers.py --core --kind message.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward_content

KIND = "message"
RENAMES: dict[str, dict[str, str]] = {}
EXCLUDED: dict[str, dict[str, str]] = {}


class Message(Plugin):
    """An outbound message: the text is the body and target says where it is delivered. Every message is searchable history."""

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
    ) -> str:
        """Read handles; one handle with no view reads its depth-1 fisheye.

        The plain get of one handle is exactly view=fisheye with depth 1 (a
        comment piece's own handle reads full). view=full is the record
        alone. Explicit view, depth or limit win: depth or limit without a
        view read the fisheye. A list of handles reads full. Declared open
        listings (id="/open") take search's limit and offset.

        Args:
            id: Existing record handle or numeric id; get/tag also accept ordered lists, e.g. "me12".
            view: Omitted, one handle reads as the depth-1 fisheye; a list reads full. full is title plus exact text alone; meta is Record JSON, links lists edges, history is change JSON; fisheye composes depth/limit, e.g. "full". Accepted: full, summary, keywords, fisheye, meta, links, history.
            depth: Fisheye hop depth, an integer from 1 to 3; default 1. Without a view it reads the fisheye, e.g. 1.
            limit: Positive fisheye neighbourhood cap (default 60; without a view it reads the fisheye); kinds declaring /open also use this as a page size from 1 to 100 (default 10); kinds keeping a body use it as the size of the body window, e.g. 10.
            mark: Read attention marker; null skips attention, e.g. "read". Accepted: read.

        Returns:
            Rendered blocks in caller order, with per-handle errors in a batch; one handle without a view is its depth-1 fisheye.

        Example:
            get {"path": "message/get", "id": "me12"}
        """
        return forward_content(call, "get", KIND, locals())

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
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
            search {"t": "message", "q": "migration", "mode": "words"}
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
        attachments: Any = None,
        author: Any = None,
        reason: Any = None,
        target: Any = None,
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
            attachments: Attachment specs for the delivery layer, e.g. [{"filename": "a.pdf", "content_type": "application/pdf", "archive_path": "reports/a.pdf"}].
            author: Who is speaking, e.g. "asa".
            reason: Short trace of why it was sent, e.g. "cron:42 fired".
            target: Where the message is delivered, e.g. "discord/<g>/<c>/<t>".

        Returns:
            Created record handle and title.

        Example:
            create {"path": "message/put", "text": "One claim with its evidence."}
        """
        return forward_content(call, "put", KIND, locals())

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
            destroy {"path": "message/delete", "id": "me12"}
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
            create {"path": "message/tag", "id": "me12", "add": ["project:tools"]}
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
            create {"path": "message/link", "id": "me12", "relation": "cites", "target": "me13"}
        """
        return forward_content(call, "link", KIND, locals())


WRAPPER = Message

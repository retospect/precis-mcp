"""The ``anki`` kind: spaced-repetition cloze cards.

Delegates to the anki handler through the host (``call.verb``); nothing here
reads the store.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "anki"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Anki(Plugin):
    """Anki cloze cards."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=[]
        view: str | None = None,
        q: str | None = None,
        of_kind: str | None = None,
        rel: str | None = None,
        direction: str | None = None,
        since: str | int | None = None,
        closed_since: str | None = None,
        closed_until: str | None = None,
        meta_key: str | None = None,
        depth: int | str | None = None,
        limit: int | str | None = None,
        cursor: str | None = None,
        reason: str | None = None,
        relation: str | None = None,
        src_kind: str | None = None,
        dst_kind: str | None = None,
        include_structural: bool | None = None,
        count: bool | None = None,
        space: str | None = None,
        under: str | int | None = None,
        endpoint: str | None = None,
        tag_prefixes: str | None = None,
        event_id: int | str | None = None,
        payload_offset: int | str | None = None,
        max_bytes: int | str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one Anki card, or list recent or bad-recall cards.

        extent reads the card's neighbourhood instead; q on a concrete id finds inside it.

        Args:
            id: The card: integer id or handle, e.g. "ak204". "/recent" or no id lists the 20 newest cards; "/leeches" lists bad-recall cards. This kind takes no id list on get.
            view: The read variant: "links", "dependants", "log", "raw", "history", "diff", "retired", "meta", "tags" or "full", e.g. "raw".
            q: On a concrete id, text to find inside the card, e.g. "capital"; with extent, expands matching neighbours.
            of_kind: With view "links", only links whose other end is this kind, e.g. "concept".
            rel: With view "links", only this relation slug, e.g. "represented-by"; in the missing-reason queue, a fallback relation filter.
            direction: With view "links" or the missing-reason queue, "out", "in" or "both", e.g. "out".
            since: With view "diff", the content hash to compare from, e.g. "a1b2c3".
            closed_since: Refused on a single card; this kind has no closure list views, so omit it, e.g. "2026-11-20".
            closed_until: Refused on a single card; this kind has no closure list views, so omit it, e.g. "2026-12-01".
            meta_key: With view "raw" on one card, show only this meta field in full, e.g. "deck".
            depth: With view "dependants", how many link steps to walk, e.g. 2.
            limit: With view "dependants" or the missing-reason queue, how many rows at most, e.g. 20.
            cursor: Where the last dependants or missing-reason page ended, as its next line gives it, e.g. "<cursor from the answer>".
            reason: Only the value "missing" is accepted, and only with view "links" or id "/links", e.g. "missing".
            relation: In the missing-reason queue, only this relation slug, e.g. "part-of".
            src_kind: In the missing-reason queue, only links starting at this kind, e.g. "memory".
            dst_kind: In the missing-reason queue, only links ending at this kind, e.g. "finding".
            include_structural: In the missing-reason queue, include structural and system-provenance links too.
            count: In the missing-reason queue, return only the number of rows.
            space: In the missing-reason queue, only refs carrying this SPACE value, without the prefix, e.g. "repo-dev".
            under: In the missing-reason queue, only refs in the subtree below this ref, root included, e.g. "dr42995".
            endpoint: In the missing-reason queue, the end kind and space filters apply to: "src", "dst" or "either", e.g. "src".
            tag_prefixes: Only a batch read uses it, and this kind takes no id list on get; omit it, e.g. "thread,fix".
            event_id: With view "log" on one card, the one log event to read in full, e.g. 1204.
            payload_offset: With event_id, the character where the stored event text is read from, e.g. 4000.
            max_bytes: Only a batch read uses it, and this kind takes no id list on get; omit it, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: The neighbourhood read instead of the page: "kwd", "summary", "verbatim", "fisheye", "fisheye+1hop" or "fisheye+2hop", optionally with "+recall", e.g. "fisheye+1hop".

        Returns:
            The card read with its links, or the requested list/table with ak handles.

        Example:
            get {"path": "anki/get", "id": "ak204"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=[] accepted=[] skills=[]
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        page_size: int | None = None,
        page: int | None = None,
        sort: str | None = None,
        group_by: str | list[str] | None = None,
        agg: str | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        closed_since: str | datetime | None = None,
        closed_until: str | datetime | None = None,
        exclude_ref_ids: list[int] | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        chunk_scope: str | None = None,
        include_speculative: bool | None = None,
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        project: str | None = None,
        tag_prefixes: str | None = None,
        offset: int | str | None = None,
        comments: int | str | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        folder: str | int | None = None,
        uncited: str | None = None,
        cited: str | None = None,
        novel_for: str | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Search cards by text, tags or a linked ref.

        Args:
            view: "ids" or "list" for a compact hit listing, "count" for aggregate counts, "meta" for meta keys, "tags" for tag counts, "flow" for opened/closed buckets, "keywords" for keyword rows, or "plan" for the route without ranking, e.g. "ids".
            q: Words to match, e.g. "capital of France". Without it, give tags or link to list; a time window alone is refused.
            mode: "hybrid" mixes term and meaning match, "lexical" is term match, "semantic" is meaning match and "verbatim" is exact text.
            status: Refused unless "*": cards carry no STATUS tags; omit it, e.g. "open".
            tags: Only cards carrying every one of these tags, each a plain tag or AXIS:value, e.g. ["topic:cell-bio"].
            link: Only cards linked to this target, either side of the edge, as a handle or kind:id, e.g. "cn12".
            page_size: How many results at most on one page, default 10, e.g. 20.
            page: Which page of results, counting from 1, e.g. 2.
            sort: With q, "relevance" or "recency" takes the source-search route, e.g. "relevance". Other values are refused, and so are link and group_by with it.
            group_by: With view "count", what to count by: "state", "meta.<key>" or "tag:<axis>", comma-separated or a list, e.g. "state".
            agg: With view "count" and group_by, a per-group aggregate over a meta key: avg, sum, min or max, e.g. "avg:meta.cost".
            since: Only refs created at or after this ISO date or span such as 30m; use it with q, view "count" or view "flow", e.g. "2026-11-01".
            until: Only refs created before this ISO date or span; use it with q, view "count" or view "flow", e.g. "2026-12-01".
            closed_since: Closure window; cards have no closing lifecycle, so omit it, e.g. "2026-11-20".
            closed_until: Closure window; cards have no closing lifecycle, so omit it, e.g. "2026-12-01".
            exclude_ref_ids: Numeric ref ids to leave out of the result set, e.g. [12, 13].
            semantic_exclude_ref_ids: Numeric ref ids to leave out of the meaning-based retrieval leg only, e.g. [12, 13].
            include_ref_ids: Only these numeric ref ids may appear in the result set, e.g. [12, 13].
            chunk_scope: No effect on this kind; omit it, e.g. "title".
            include_speculative: No effect on this kind; omit it.
            id_min: Only refs whose numeric id is at least this, e.g. 1000.
            id_max: Only refs whose numeric id is at most this, e.g. 2000.
            project: Refused on this kind; omit it, e.g. "backend" is gripe-only.
            tag_prefixes: Tag axes to show as chips on each row, comma-separated, e.g. "thread,fix".
            offset: Refused on this kind; omit it, e.g. 0 belongs to gripe exports.
            comments: Refused on this kind; omit it, e.g. 5 belongs to gripe exports.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            uncited: Leave out sources this draft already cites, by draft handle, e.g. "dr12".
            cited: Only sources this draft already cites, by draft handle, e.g. "dr12".
            novel_for: Leave out sources judged not useful for this memory or question, by handle, e.g. "me12".
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            A hit table of cards with ak handles, or the compact/count/meta/tag view requested.

        Example:
            search {"q": "capital of France", "t": "anki"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: str | None = None,
        image: str | None = None,
        auto_refresh_days: int | None = None,
        text: str | dict[str, str] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        idem_key: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create one cloze card; a card's body cannot change after creation.

        The text needs at least one {{cN::...}} deletion; a lone --- line starts Back Extra.
        Cards about project work, or linked to a todo or gripe, are refused.

        Args:
            id: Refused; put creates only, e.g. "ak42".
            mode: Refused; put has no modes, e.g. "replace".
            image: A direct public HTTPS PNG or JPEG up to 1 MiB, served without HTTP compression; its bytes are copied and the URL is not retained, e.g. "https://example.org/speakers/avery-chen.jpg".
            auto_refresh_days: After how many days the card is due for a fresh look, e.g. 30.
            text: The cloze markup, e.g. "The {{c1::Krebs}} cycle occurs in the mitochondrial matrix.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Tags to add at creation; "deck-<topic>" files the card in that sub-deck, e.g. ["deck-cell-bio"].
            untags: Refused; use tag to remove tags later, e.g. ["deck-old"].
            link: A ref to link the new card to, as a handle or kind:id, e.g. "cn12".
            unlink: Refused; use link with mode "remove" later, e.g. "cn12".
            rel: The creation link's relation slug; requires link, e.g. "represented-by".
            idem_key: Your retry key; a second create with the same key returns the first card, e.g. "reading-2026-11-13:2".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created card's integer id, follow-up reads, and any non-fatal cloze lint warnings.

        Example:
            create {"path": "anki/put", "text": "The {{c1::mitochondrion::organelle}} is the cell's ATP-producing organelle.", "tags": ["deck-cell-bio"]}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        reason: str | None = None,
        superseded_by: str | int | None = None,
        dry_run: bool | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-delete one card, keeping its tombstone for audit.

        Use dry_run first to see what depends on it; the retired card stays readable with view "retired".

        Args:
            id: The card to delete, as an integer id or handle, e.g. "ak42".
            reason: Why it is deleted, recorded with the deletion, e.g. "duplicate of ak42".
            superseded_by: Another live anki card that replaces this one, recorded on the tombstone, e.g. "ak43".
            dry_run: Show the delete and dependants without writing.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion acknowledgement and a dependants summary; with dry_run, the preview.

        Example:
            destroy {"path": "anki/delete", "id": "ak42", "dry_run": true}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        reason: str | None = None,
    ) -> str:
        """Add or remove tags on a card.

        A "deck-<topic>" tag change re-files the card's deck. At least one of add or remove is required.

        Args:
            id: The card to change, as an integer id or handle, e.g. "ak42". An id list applies the same change to several in one transaction.
            add: Tags to add, e.g. ["deck-cell-bio"].
            remove: Tags to remove, e.g. ["deck-old"].
            reason: Why the change is made, recorded with the retag, e.g. "deck cleanup".

        Returns:
            Which tags were added, removed, absent or displaced, per card.

        Example:
            create {"path": "anki/tag", "id": "ak42", "add": ["deck-cell-bio"]}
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
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> str:
        """Link a card to another thing, or remove that link.

        Edge metadata is not accepted on this kind; omit meta and reason.

        Args:
            id: The card at the source end, as an integer id or handle, e.g. "ak42". This kind takes no id list on link.
            mode: "add" makes the link and is the default; "remove" takes it away.
            target: The thing to link to, as a handle or kind:id, e.g. "cn12".
            rel: The relation slug, default "related-to"; on remove, only that relation is removed, or every link to the target without it, e.g. "represented-by".
            meta: Refused on this kind; omit it, e.g. {"note": "checked"} is not accepted.
            reason: Refused on this kind; omit it, e.g. "evidence checked" is not accepted.

        Returns:
            A linked or unlinked acknowledgement naming the endpoints and relation.

        Example:
            create {"path": "anki/link", "id": "ak42", "target": "cn12", "rel": "represented-by"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

"""The ``pres`` kind: slide decks and unpublished writeups.

Delegates to ``precis.handlers.presentation.PresentationHandler`` through the
host (``call.verb``); nothing here reads the store.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "pres"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Pres(Plugin):
    """Internal decks, writeups and notes: searchable blocks, attribution, PDF."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: Literal[
            "full", "bibtex", "ris", "links", "log", "raw", "pdf_link", "tags", "meta"
        ]
        | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one deck or writeup: overview, slides, citation, record or PDF link.

        Omit `id` for recent artefacts. Select one zero-based block with
        `'<slug>~2'`, a range with `'<slug>~2..10'`, or the body with view "full".

        Args:
            id: The artefact slug, `pr<N>` handle, numeric ref, or an id with a block selector, e.g. "2026-06-talk-precis-architecture~2".
            view: Omit for the overview. "full" is the whole body; "bibtex" or "ris" the
                citation; "links", "log" (event log), "raw", "meta" and "tags" the record;
                "pdf_link" a signed download link for the stored PDF. The record views read
                the whole deck even when the id selects a block.
            limit: With view "links", how many rows at most, e.g. 20.
            cursor: With view "links", continue at the cursor the previous page printed, e.g. "out:812".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood of the artefact instead of its page, e.g. "fisheye".

        Returns:
            The overview, block text or inclusive block range, or the selected citation, record, link or PDF view.

        Example:
            get {"path": "pres/get", "id": "2026-06-talk-precis-architecture~2"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        scope: str | None = None,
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
        """Search slide and paragraph text across stored presentations.

        Args:
            q: The words to find; required, e.g. "hnsw index on chunk_embeddings".
            scope: Restrict to one artefact slug or handle, e.g. "2026-06-talk-precis-architecture".
            page_size: How many block matches at most, default 10, e.g. 20.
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
            Block matches with the presentation title, block handle, score and excerpt.

        Example:
            search {"q": "vector index", "t": "pres", "scope": "2026-06-talk-precis-architecture"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        text: str | dict[str, str] | None = None,
        pos: int | None = None,
        title: str | None = None,
        meta: dict[str, Any] | None = None,
        ref_meta: dict[str, Any] | None = None,
        subtype: str | None = None,
        chunk_kind: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a presentation or append or replace one slide or paragraph block.

        The first call mints the artefact. Reusing an occupied `pos` replaces that
        block; omitting `pos` appends at the next free position.

        Args:
            id: The artefact slug to create or write into, e.g. "2026-06-talk-precis-architecture".
            text: The slide or paragraph body; required, e.g. "Slide 2 body: what is precis?". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            pos: Zero-based block position; omit to append, e.g. 1.
            title: Title used only when the first call creates the artefact, e.g. "Precis architecture (talk @ Cluster Demo Day)".
            meta: Metadata for this one block, such as slide index, slide title or figure references, e.g. {"slide_title": "Architecture"}.
            ref_meta: Metadata for the artefact, used only when this call creates it, such as
                authors, venue or date, e.g. {"venue": "cluster demo day", "date": "2026-06-04"}.
            subtype: Subtype tag, set only when this call creates the artefact: "slides",
                "writeup" or "notes", e.g. "slides".
            chunk_kind: Block kind; the default is a slide, use "paragraph" for prose writeups, e.g. "paragraph".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Whether the block was created, appended or overwritten, and its block handle.

        Example:
            create {"path": "pres/put", "id": "2026-06-talk-precis-architecture", "text": "Slide 1 body: title, author, date.", "pos": 0, "title": "Precis architecture", "subtype": "slides"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        title: str | None = None,
        authors: list[str | dict[str, Any]] | str | None = None,
        venue: str | None = None,
        date: str | None = None,
        url: str | None = None,
        note: str | None = None,
        bibtex_type: str | None = None,
        meta: dict[str, Any] | None = None,
        reextract: bool | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Edit presentation attribution metadata, or queue PDF text re-extraction.

        Only the fields given change; an empty string clears a scalar. `reextract` must be true,
        cannot combine with metadata edits, needs a stored source PDF and does no OCR.

        Args:
            id: The artefact slug, `pr<N>` handle or numeric ref, e.g. "pr123".
            title: Replacement artefact title, e.g. "Precis architecture (talk @ Cluster Demo Day)".
            authors: Replacement author names, as a list or a newline/semicolon-separated string; an empty list clears them, e.g. ["Stamm, Reto"].
            venue: Venue or publication venue stored for citations, e.g. "cluster demo day".
            date: Presentation or writeup date stored for citations, e.g. "2026-06-04".
            url: Public or source URL stored for citations, e.g. "https://example.org/talk".
            note: Citation note stored with the artefact, e.g. "internal talk".
            bibtex_type: Citation entry type: "misc", "unpublished" or "inproceedings", e.g. "inproceedings".
            meta: Additional artefact metadata fields to merge, e.g. {"audience": "internal"}.
            reextract: Must be true: queue a job that re-extracts text from the stored PDF;
                unchanged slides keep their handles. Refused for a photo-slide deck.
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The updated fields, or the re-extraction job handle to watch.

        Example:
            create {"path": "pres/edit", "id": "pr123", "venue": "cluster demo day", "date": "2026-06-04"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-delete a whole presentation; its slides and PDF are retained.

        Args:
            id: The artefact slug, `pr<N>` handle or numeric ref; block selectors are refused, e.g. "pr5".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deleted presentation handle; it disappears from listings and search but remains recoverable.

        Example:
            destroy {"path": "pres/delete", "id": "pr5"}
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
    ) -> str:
        """Add or remove open tags on one presentation or a batch of them.

        Args:
            id: The artefact slug, handle, numeric ref, or a list of them, e.g. "pr5".
            add: Tags to add, e.g. ["topic:agent-architecture"].
            remove: Tags to remove, e.g. ["ocr:needed"].

        Returns:
            How many tags were added and removed; a batch reports each artefact and rolls back together on failure.

        Example:
            create {"path": "pres/tag", "id": "pr5", "add": ["topic:agent-architecture"]}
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
        """Link a presentation to another ref, or remove that link.

        Args:
            id: The artefact slug, handle or numeric ref, e.g. "2026-06-talk-precis-architecture".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: What to link to, as a handle or kind:id, e.g. "pa5".
            rel: The relation, e.g. "cites".

        Returns:
            How many links were added or removed.

        Example:
            create {"path": "pres/link", "id": "2026-06-talk-precis-architecture", "target": "pa5", "rel": "cites"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

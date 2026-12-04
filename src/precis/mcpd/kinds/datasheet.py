"""precis.handlers.datasheet.DatasheetHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "datasheet"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Datasheet(Plugin):
    """Datasheet."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['abstract', 'toc', 'health', 'log', 'abbrevs', 'links', 'raw', 'page_image'] accepted=['abbrevs', 'abstract', 'health', 'links', 'log', 'page_image', 'raw', 'toc'] skills=['links', 'toc']
        view: str | None = None,
        q: str | None = None,
        after_ord: int | None = None,
        bbox: list[float] | None = None,
        comment: int | None = None,
        comments: int | str | None = None,
        confirm_bulk: bool | None = None,
        count: bool | None = None,
        cursor: str | None = None,
        direction: str | None = None,
        dst_kind: str | None = None,
        endpoint: str | None = None,
        include_structural: bool | None = None,
        limit: int | None = None,
        match: str | None = None,
        meta_key: str | None = None,
        of_kind: str | None = None,
        offset: int | None = None,
        ord: int | None = None,
        page: int | None = None,
        page_size: int | None = None,
        question: str | None = None,
        queue: str | None = None,
        reading: str | None = None,
        reason: str | None = None,
        rel: str | None = None,
        relation: str | None = None,
        space: str | None = None,
        src_kind: str | None = None,
        table: int | str | None = None,
        ttl_s: int | None = None,
        under: str | int | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a component datasheet or one of its document views.

        The "page_image" and "health" views are refused on the read-only server.

        Args:
            id: The datasheet to act on: its handle, slug or numeric id, e.g. "da519921".
            view: What to show: "abstract", "toc", "health", "log", "abbrevs", "links", "raw" or "page_image", e.g. "toc".
            q: Find text inside the datasheet before showing the matching place, e.g. "I2C address timing".
            after_ord: Unused: a datasheet has no table view, e.g. 4.
            bbox: Unused: a datasheet has no region-read view, e.g. [0.1, 0.2, 0.9, 0.5].
            comment: Unused: a datasheet has no comments view, e.g. 3.
            comments: Unused: a datasheet has no comments view, e.g. 5.
            confirm_bulk: Confirm a bulk read the handler otherwise refuses, e.g. true.
            count: With a missing-link scan, return only the count, e.g. true.
            cursor: Where the last page ended, as the previous answer's next line gives it, e.g. "<cursor from the answer>".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g. "out".
            dst_kind: Only links that end at a ref of this kind, e.g. "finding".
            endpoint: Which end of a link the kind and space filters apply to: "src", "dst" or "either", e.g. "src".
            include_structural: With a missing-link scan, include structural and system provenance links, e.g. true.
            limit: How many rows at most, e.g. 20.
            match: Unused: a datasheet has no table view, e.g. "output voltage".
            meta_key: With view "raw", show only this one field of the ref's meta, whole, e.g. "part_lcsc".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            offset: Where in the list to continue; the previous answer's next line gives it, e.g. 0.
            ord: With view "page_image", the PDF page ordinal to render, e.g. 2.
            page: Which page of the results, counting from 1, e.g. 2.
            page_size: How many results at most on one page, up to 100, e.g. 20.
            question: Unused: a datasheet has no region-read view, e.g. "What tolerance is shown?".
            queue: Unused for a stored datasheet, e.g. "explicit".
            reading: Unused: a datasheet has no table view, e.g. "vision".
            reason: With view "links", use "missing" to scan for missing link reasons, e.g. "missing".
            rel: The link relation, a slug, e.g. "related-to".
            relation: Only links of this relation, a slug, e.g. "part-of".
            space: Only refs tagged with this SPACE value, e.g. "repo-dev".
            src_kind: Only links that start at a ref of this kind, e.g. "memory".
            table: Unused: a datasheet has no table view, e.g. 1.
            ttl_s: Seconds before a signed page-image link expires where the view signs one, e.g. 600.
            under: With a missing-link scan, only refs in the subtree below this memory, the root included, e.g. "me47".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: How far around the ref to read: a rung of the fisheye ladder, optionally with the suffix +recall, e.g. "fisheye".

        Returns:
            The datasheet card or requested view, with datasheet and chunk handles shown where they identify rows.

        Example:
            get {"path": "datasheet/get", "id": "da519921", "view": "toc"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=['abstract', 'toc', 'health', 'log', 'abbrevs', 'links', 'raw', 'page_image'] accepted=['abbrevs', 'abstract', 'health', 'links', 'log', 'page_image', 'raw', 'toc'] skills=['ingest', 'status', 'stubs']
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        scope: str | None = None,
        tags: list[str] | None = None,
        page_size: int | None = None,
        page: int | None = None,
        exclude: list[str] | None = None,
        after: int | str | None = None,
        before: int | str | None = None,
        queries: list[str] | None = None,
        answers: list[str] | None = None,
        per_paper: int | None = None,
        unique_per: str | None = None,
        good: bool | None = None,
        title: str | None = None,
        author: str | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        kw: str | list[str] | None = None,
        group_by: str | list[str] | None = None,
        agg: str | None = None,
        since: str | None = None,
        until: str | None = None,
        ids: list[str] | None = None,
        days: int | None = None,
        serves: str | None = None,
        has_fulltext: bool | None = None,
        record_type: str | None = None,
        chunk_kind: str | list[str] | None = None,
        stamp: str | None = None,
        linked_from: str | None = None,
        lacks: str | None = None,
        min_quartile: str | None = None,
        unread: bool | None = None,
        ingested_after: str | datetime | None = None,
        ingested_before: str | datetime | None = None,
        id_min: int | str | None = None,
        id_max: int | str | None = None,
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
        """Search datasheet passages and records, or list datasheet pull state.

        View "status" needs ids; view "ingest" lists recent arrivals; view "stubs" lists
        datasheets still waiting for a PDF.

        Args:
            view: A listing instead of hits: "stubs", "status", "ingest" or "count", e.g. "stubs".
            q: Passage or title text to search, e.g. "I2C address timing".
            mode: Passage matching mode; omit it for the default hybrid search.
            scope: Restrict passage search to one datasheet or chunk, e.g. "da519921".
            tags: Tags to put on, each a plain tag or AXIS:value, e.g. ["SPACE:repo-dev"].
            page_size: How many results at most on one page, up to 100, e.g. 20.
            page: Which page of the results, counting from 1, e.g. 2.
            exclude: Datasheets or containers to leave out, e.g. ["da519921"].
            after: Only datasheets published after this year or date, e.g. 2020.
            before: Only datasheets published before this year or date, e.g. 2024.
            queries: More ways to word the same question, each searched and merged with q, e.g. ["thermal resistance of a heat sink"].
            answers: Passages that would answer the question, each searched and merged with q, e.g. ["The resistance falls as the fin area grows."].
            per_paper: How many hits at most from one datasheet, e.g. 3.
            unique_per: What one row stands for: "paper" means one row per datasheet, "chunk" keeps chunk rows, e.g. "paper".
            good: Run a deeper search as a background job and return its handle instead of hits.
            title: Find datasheets by title words instead of passages, e.g. "buck converter".
            author: Find datasheets by this author name when one is set, e.g. "Fourier".
            exclude_ref_ids: Refs to leave out of the results, by number, e.g. [12, 13].
            include_ref_ids: Only these refs may appear in the results, by number, e.g. [12, 13].
            kw: Require extracted chunk keywords; one word or a list, e.g. ["pinout", "i2c"].
            group_by: With view "count", what to count by: state, meta.<key> or tag:<axis>, comma-separated, e.g. "state".
            agg: With view "count" and group_by, a figure to work out per group, as avg, sum, min or max of a meta key, e.g. "avg:meta.cost".
            since: Only things from after this point: a date, a span such as 30m, or with view "diff" a content hash, e.g. "2026-11-01".
            until: Only things before this point: a date or a span such as 30m, e.g. "2026-12-01".
            ids: For view "status", datasheet handles, slugs or part C-numbers, e.g. ["da519921", "C2895249"].
            days: For view "ingest", how many days back to list, 1 to 90, default 14, e.g. 7.
            serves: Only datasheets linked as serving this quest, e.g. "quest:qu12".
            has_fulltext: Restrict to datasheets with body text, or without it when false.
            record_type: Whole-record type filter, rarely meaningful for a datasheet, e.g. "dataset".
            chunk_kind: Only hits in chunks of this kind or kinds, e.g. "table".
            stamp: Only datasheets carrying this metadata worker or enrichment stamp, e.g. "s2_enrich_failed".
            linked_from: Only datasheets with an inbound link from a live ref of this kind, e.g. "part".
            lacks: Only datasheets with no live link to or from this kind, e.g. "part".
            min_quartile: Venue-quartile filter, rarely meaningful for a datasheet, e.g. "Q2".
            unread: Paper-only read-state filter; refused for datasheets.
            ingested_after: Only datasheets whose body landed after this ISO date or datetime, e.g. "2026-10-01".
            ingested_before: Only datasheets whose body landed before this ISO date or datetime, e.g. "2026-11-01".
            id_min: Only refs whose number is at least this, e.g. 1000.
            id_max: Only refs whose number is at most this, e.g. 2000.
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
            Ranked datasheet or chunk rows with handles, or the requested stub/status/ingest/count listing.

        Example:
            search {"q": "I2C address timing", "t": "datasheet", "page_size": 5}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        manufacturer: str | None = None,
        mfr_part: str | None = None,
        part: str | None = None,
        file_path: str | None = None,
        stub: bool | None = None,
        url: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Queue a datasheet PDF pull for a part, or mint a manual-fill stub.

        Name the part with `part` (an LCSC part) or, for a part with no C-number, `mfr_part`
        with `url`. One of them is required; the pull also queues the part's fact read.

        Args:
            manufacturer: With mfr_part, the manufacturer, used to pick or create the component, e.g. "KEMET".
            mfr_part: Manufacturer part number of a non-LCSC part; needs url, not with part or stub, e.g. "FC0V474ZFTBR24".
            part: LCSC C-number, or a manufacturer part number matching exactly one catalog row, e.g. "C19191684".
            file_path: Always refused, because the pull worker cannot read your files; give url instead, e.g. "sheet.pdf".
            stub: With part and no url, mint a bodiless datasheet linked to the part, to be filled by hand, e.g. true.
            url: Public http(s) PDF address to pull; needed with mfr_part; with part it defaults to the catalog's; refused with stub, e.g. "https://example.org/x.pdf".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            What was queued or reused, with the part or component id to inspect for the pull outcome.

        Example:
            create {"path": "datasheet/put", "part": "C19191684", "url": "https://example.org/x.pdf"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        vendor: str | None = None,
        subtype: str | None = None,
        part_lcsc: str | None = None,
        title: str | None = None,
        year: int | None = None,
        authors: list[str | dict[str, Any]] | str | None = None,
        abstract: str | None = None,
        doi: str | None = None,
        arxiv: str | None = None,
        journal: str | None = None,
        entry_type: str | None = None,
        dry_run: bool | str | None = None,
        clear: list[str] | None = None,
        move_identifier_to: dict[str, Any] | None = None,
        pdf_pointer: str | None = None,
        args_reason: str | None = None,
        reason: str | None = None,
        mode: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Edit datasheet metadata, or run one audited repair door.

        A blank string clears vendor, subtype or part_lcsc. A repair door (clear,
        move_identifier_to, pdf_pointer) needs args_reason and cannot be combined with field edits.

        Args:
            id: The datasheet to act on: its handle, slug or numeric id, e.g. "da519921".
            vendor: Manufacturer or vendor name written into the datasheet metadata, e.g. "Espressif Systems".
            subtype: Document subtype: "datasheet", "app-note", "reference-manual" or "errata", e.g. "app-note".
            part_lcsc: LCSC C-number of the documented part; also moves the datasheet-of link, e.g. "C2934569".
            title: Replacement datasheet title, e.g. "ESP32-C3 datasheet".
            year: The year of publication, e.g. 2021.
            authors: The authors, one name each, e.g. ["J. Fourier"].
            abstract: Replacement summary or abstract text, e.g. "Low-power microcontroller datasheet...".
            doi: The DOI of the document, if it has one, e.g. "10.1000/xyz123".
            arxiv: The arXiv id of the document, if it has one, e.g. "2301.01234".
            journal: Venue field, rarely meaningful for a datasheet, e.g. "Espressif".
            entry_type: Bibliographic entry type, e.g. "manual".
            dry_run: Preview the metadata patch without writing, e.g. true.
            clear: Fields to blank, "authors" and/or "year", with args_reason, e.g. ["authors", "year"].
            move_identifier_to: Move one identifier row to another live datasheet, with args_reason, e.g. {"scheme": "doi", "value": "10.1000/xyz", "to": "da519922"}.
            pdf_pointer: Point the datasheet at another PDF sha256 it already carries, with args_reason, e.g. "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08".
            args_reason: Why, required by clear, move_identifier_to and pdf_pointer, e.g. "correct converted metadata".
            reason: Why the metadata edit is made, kept with the change, e.g. "corrected vendor metadata".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The edited datasheet id and the metadata fields or door outcome; a dry run returns the preview only.

        Example:
            create {"path": "datasheet/edit", "id": "da519921", "vendor": "Espressif Systems", "subtype": "datasheet"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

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
        """Add or remove tags on one datasheet or a batch.

        Args:
            id: The datasheet to act on: its handle, slug or numeric id, e.g. "da519921".
            add: Tags to add, e.g. ["SPACE:design"].
            remove: Tags to remove, e.g. ["SPACE:old"].
            reason: Why the tags change, kept with the change, e.g. "triaged for the design".

        Returns:
            A receipt with how many tags were added and removed and the affected ids.

        Example:
            create {"path": "datasheet/tag", "id": "da519921", "add": ["SPACE:design"]}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["add", "remove"] | None = None,
        target: str | None = None,
        rel: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> str:
        """Link a datasheet to a part or another thing, or remove that link.

        Args:
            id: The datasheet to act on: its handle, slug or numeric id, e.g. "da519921".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: What to link to, as a handle or kind:id, e.g. "part:C19191684".
            rel: The relation slug; use "datasheet-of" for the documented part, e.g. "datasheet-of".
            meta: Edge metadata for an added link, e.g. {"note": "family datasheet"}.
            reason: Why the link changes, kept in the edge metadata, e.g. "documents the part".

        Returns:
            A receipt with how many links were added and removed.

        Example:
            create {"path": "datasheet/link", "id": "da519921", "target": "part:C19191684", "rel": "datasheet-of"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

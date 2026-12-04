"""precis.handlers.cfp.CfpHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "cfp"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Cfp(Plugin):
    """Call for Proposal."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['abstract', 'toc', 'health', 'log', 'abbrevs', 'links', 'raw'] accepted=['abbrevs', 'abstract', 'health', 'links', 'log', 'raw', 'toc'] skills=['toc']
        view: str | None = None,
        q: str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a call for proposal or one of its document views.

        With no `id` it lists the calls.

        Args:
            id: The call document to act on: its handle, slug or numeric id, e.g. "cf12".
            view: What to show: "abstract", "toc", "health", "log", "abbrevs", "links" or "raw", e.g. "toc".
            q: Find text inside the call document before showing the matching place, e.g. "eligibility".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: How far around the ref to read: a rung of the fisheye ladder, optionally with the suffix +recall, e.g. "fisheye".

        Returns:
            The call document card or requested view, with document and chunk handles shown where they identify rows.

        Example:
            get {"path": "cfp/get", "id": "cf12", "view": "toc"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=['abstract', 'toc', 'health', 'log', 'abbrevs', 'links', 'raw'] accepted=['abbrevs', 'abstract', 'health', 'links', 'log', 'raw', 'toc'] skills=[]
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        sort: str | None = None,
        kw: str | list[str] | None = None,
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
        """Search call documents, or browse them by deadline.

        Without q, title or author it lists calls by deadline; only tags, ids, page,
        page_size and sort narrow that list.

        Args:
            view: "count" counts the matching calls (see group_by) instead of listing hits, e.g. "count".
            q: Passage or title text to search, e.g. "deadline extension".
            mode: Passage matching mode; omit it for the default hybrid search.
            sort: Browse order, refused when q, title or author is given: "deadline" (the
                default), "opens_on" or "recency", e.g. "deadline".
            kw: Require extracted chunk keywords; one word or a list, e.g. ["eligibility", "budget"].
            scope: Restrict passage search to one call document or chunk, e.g. "cf12".
            tags: Tags to put on, each a plain tag or AXIS:value, e.g. ["SPACE:repo-dev"].
            page_size: How many results at most on one page, up to 100, e.g. 20.
            page: Which page of the results, counting from 1, e.g. 2.
            exclude: Call documents or containers to leave out, e.g. ["cf12"].
            after: Only call documents published after this year or date, e.g. 2025.
            before: Only call documents published before this year or date, e.g. 2027.
            queries: With q, more ways to word the same question, each searched and merged, e.g. ["thermal resistance of a heat sink"].
            answers: With q, passages that would answer the question, each searched and merged, e.g. ["The resistance falls as the fin area grows."].
            per_paper: With q, how many hits at most from one call document, e.g. 3.
            unique_per: What one row stands for: "paper" means one row per call document, "chunk" keeps chunk rows, e.g. "paper".
            good: With q, run a deeper search as a background job and return its handle instead of hits.
            title: Find call documents by title words instead of passages, e.g. "infrastructure call".
            author: Find call records by this author field when one is set, e.g. "Fourier".
            exclude_ref_ids: With q, refs to leave out of the results, by number, e.g. [12, 13].
            include_ref_ids: With q, only these refs may appear in the results, by number, e.g. [12, 13].
            group_by: With view "count", what to count by: state, meta.<key> or tag:<axis>, comma-separated, e.g. "state".
            agg: With view "count" and group_by, a figure to work out per group, as avg, sum, min or max of a meta key, e.g. "avg:meta.cost".
            since: Only things from after this point: a date, a span such as 30m, or with view "diff" a content hash, e.g. "2026-11-01".
            until: Only things before this point: a date or a span such as 30m, e.g. "2026-12-01".
            ids: The call documents to inspect in a status-style listing, e.g. ["cf12", "cf13"].
            days: How many days back, e.g. 7.
            serves: Only call documents linked as serving this quest, e.g. "quest:qu12".
            has_fulltext: Restrict to call documents with body text, or without it when false.
            record_type: Whole-record type filter, rarely meaningful for a call document, e.g. "dataset".
            chunk_kind: Only hits in chunks of this kind or kinds, e.g. "table".
            stamp: Only call documents carrying this metadata worker or enrichment stamp, e.g. "s2_enrich_failed".
            linked_from: Only call documents with an inbound link from a live ref of this kind, e.g. "memory".
            lacks: Only call documents with no live link to or from this kind, e.g. "project".
            min_quartile: Venue-quartile filter, rarely meaningful for a call document, e.g. "Q2".
            unread: Paper-only read-state filter; refused for call documents.
            ingested_after: Only call documents whose body landed after this ISO date or datetime, e.g. "2026-10-01".
            ingested_before: Only call documents whose body landed before this ISO date or datetime, e.g. "2026-11-01".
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
            Ranked call-document or chunk rows with handles, or a deadline-sorted browse/listing with call ids.

        Example:
            search {"t": "cfp", "sort": "deadline", "page_size": 5}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        title: str | None = None,
        tags: list[str] | None = None,
        url: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Mint a bodiless call document from the call's web page.

        `url` is required. A URL a call already tracks returns that call, and tags still apply.

        Args:
            title: Name of the call; the URL is used when omitted, e.g. "NSF cyberinfrastructure call".
            tags: Tags to apply in the same transaction, such as a WATCH tag for the page, e.g. ["WATCH:weekly"].
            url: The call's public http(s) web page, stored for later re-checks; nothing is fetched now, e.g. "https://example.org/call".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The minted or reused call id, whether the URL was already tracked, and the tags applied.

        Example:
            create {"path": "cfp/put", "url": "https://example.org/call", "title": "Example research call"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        title: str | None = None,
        year: int | None = None,
        authors: list[str | dict[str, Any]] | str | None = None,
        abstract: str | None = None,
        doi: str | None = None,
        arxiv: str | None = None,
        journal: str | None = None,
        entry_type: str | None = None,
        booktitle: str | None = None,
        editors: list[str | dict[str, Any]] | str | None = None,
        publisher: str | None = None,
        volume: str | int | float | None = None,
        issue: str | int | float | None = None,
        pages: str | int | float | None = None,
        url: str | int | float | None = None,
        supplement_of: str | None = None,
        dry_run: bool | str | None = None,
        deadline: str | None = None,
        opens_on: str | None = None,
        source_url: str | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Edit call metadata, especially its deadline, opening date and source page.

        Args:
            id: The call document to act on: its handle, slug or numeric id, e.g. "cf12".
            title: Replacement call title, e.g. "NSF cyberinfrastructure call".
            year: The year of publication, e.g. 2021.
            authors: The authors, one name each, e.g. ["J. Fourier"].
            abstract: Replacement summary or abstract text, e.g. "This call funds research infrastructure...".
            doi: The DOI of the call document, if it has one, e.g. "10.1000/xyz123".
            arxiv: The arXiv id of the call document, if it has one, e.g. "2301.01234".
            journal: Venue field, rarely meaningful for a call document, e.g. "NSF".
            entry_type: Bibliographic entry type, rarely meaningful for a call document, e.g. "misc".
            booktitle: Book or proceedings field, rarely meaningful for a call document, e.g. "Funding calls".
            editors: Editor list, rarely meaningful for a call document, e.g. ["Editor, Ada"].
            publisher: Publisher field; use it for the issuing body when useful, e.g. "National Science Foundation".
            volume: Bibliographic volume field, e.g. "1".
            issue: Bibliographic issue field, e.g. "2".
            pages: Bibliographic page range, e.g. "1-10".
            url: The address of the page, e.g. "https://example.org/page".
            supplement_of: Supplement marker, rarely meaningful for a call document, e.g. "cf12".
            dry_run: Preview the metadata patch without writing, e.g. true.
            deadline: Proposal deadline as YYYY-MM-DD; an empty string clears it, e.g. "2026-11-15".
            opens_on: Opening date as YYYY-MM-DD; an empty string clears it, e.g. "2026-09-01".
            source_url: Public http(s) call page a WATCH tag re-checks, e.g. "https://example.org/call".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The edited call id and the metadata fields changed; a dry run returns the preview only.

        Example:
            create {"path": "cfp/edit", "id": "cf12", "deadline": "2026-11-15"}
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
        """Add or remove tags on one call document or a batch.

        Args:
            id: The call document to act on: its handle, slug or numeric id, e.g. "cf12".
            add: Tags to add, e.g. ["WATCH:weekly"].
            remove: Tags to remove, e.g. ["WATCH:weekly"].
            reason: Why the tags change, kept with the change, e.g. "watch the call page".

        Returns:
            A receipt with how many tags were added and removed and the affected ids.

        Example:
            create {"path": "cfp/tag", "id": "cf12", "add": ["WATCH:weekly"]}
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
        """Link a call document to a proposal or another thing, or remove that link.

        Args:
            id: The call document to act on: its handle, slug or numeric id, e.g. "cf12".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: What to link to, as a handle or kind:id, e.g. "project:pr12".
            rel: The relation slug; use "has-requirement" for a proposal requirement, e.g. "has-requirement".
            meta: Edge metadata for an added link, e.g. {"note": "required sections"}.
            reason: Why the link changes, kept in the edge metadata, e.g. "proposal requirement".

        Returns:
            A receipt with how many links were added and removed.

        Example:
            create {"path": "cfp/link", "id": "cf12", "target": "project:pr12", "rel": "has-requirement"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

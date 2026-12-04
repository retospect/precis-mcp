"""precis.handlers.paper.PaperHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "paper"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Paper(Plugin):
    """Paper."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['lookup', 'bibtex', 'ris', 'endnote', 'abstract', 'toc', 'summaries', 'health', 'bibliography', 'log', 'abbrevs', 'links', 'raw', 'claims', 'authors', 'chunks', 'sentences', 'ops', 'pdf_link', 'tables', 'figures', 'measures', 'page_image', 'read_region', 'comments', 'corrections', 'retired', 'tags', 'dependants', 'status', 'refs', 'si'] accepted=['abbrevs', 'abstract', 'authors', 'bibliography', 'bibtex', 'chunks', 'claims', 'comments', 'corrections', 'dependants', 'endnote', 'figures', 'health', 'links', 'log', 'lookup', 'measures', 'ops', 'page_image', 'pdf_link', 'raw', 'read_region', 'refs', 'retired', 'ris', 'sentences', 'si', 'status', 'summaries', 'tables', 'tags', 'toc'] skills=['abstract', 'authors', 'bibliography', 'bibtex', 'chunks', 'claims', 'comments', 'corrections', 'endnote', 'figures', 'full', 'links', 'log', 'lookup', 'measures', 'refs', 'ris', 'sentences', 'si', 'status', 'summaries', 'tables', 'toc']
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
        """Read a paper, one of its views, or find text inside it.

        With no id, lists the corpus (a q alone then runs a search).

        Args:
            id: The paper: handle, citation slug, numeric id or DOI, e.g. "pa496283". A list reads several; a viewless get of an unheld DOI queues its ingest.
            view: Which view, e.g. "toc"; also "abstract", "chunks", "tables", "figures", "refs", "links", "comments", "claims", "measures", "bibtex", "ris", "endnote", "pdf_link", "page_image", "read_region", "status", "retired". "lookup" says whether a DOI or handle is held, without queuing it.
            q: With id, finds matching passages inside that paper; with no id, searches the corpus, e.g. "heat transfer".
            after_ord: With view "tables", continue after this table-like body ordinal, e.g. 4.
            bbox: With view "read_region", the region as page fractions [x0, y0, x1, y1] from the top left; the whole page if omitted, e.g. [0.1, 0.2, 0.9, 0.5].
            comment: With view "comments", read just this note, by number, e.g. 3.
            comments: With view "comments", the newest K notes, e.g. 5, or a number window "A-B", e.g. "2-4".
            confirm_bulk: With a list of unheld DOIs, allow queuing past the per-call ingest cap, e.g. true.
            count: With the missing-link scan, give only the number of rows, e.g. true.
            cursor: Where the last page ended, as the previous answer's next line gives it, e.g. "<cursor from the answer>".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g. "out".
            dst_kind: Only links that end at a ref of this kind, e.g. "finding".
            endpoint: Which end of a link the kind and space filters apply to: "src", "dst" or "either", e.g. "src".
            include_structural: Also show structural relations and system provenance links, which are left out by default, e.g. true.
            limit: How many rows at most, e.g. 20.
            match: With view "tables", only tables whose header, caption or row labels match these words, e.g. "activation energy".
            meta_key: With view "raw", show only this one field of the ref's meta, whole, e.g. "job_type".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            offset: No paper read uses it; omit it, e.g. 0.
            ord: With view "page_image" or "read_region", the body chunk whose page to use; give page or ord, not both, e.g. 12.
            page: With view "page_image", "read_region" or tables with reading "vision", the 0-based PDF page, e.g. 0.
            page_size: No paper read uses it; omit it, e.g. 20.
            question: With view "read_region", the question the page-image reader should answer, e.g. "What tolerance is shown?".
            queue: Only "explicit": resubmit an unheld DOI past the daily ingest cap the answer names, e.g. "explicit".
            reading: With view "tables", use "vision" to list stored visual table readings, e.g. "vision".
            reason: With view "links", use "missing" to scan for missing link reasons, e.g. "missing".
            rel: The link relation, a slug, e.g. "related-to".
            relation: Only links of this relation, a slug, e.g. "part-of".
            space: Only refs tagged with this SPACE value, e.g. "repo-dev".
            src_kind: Only links that start at a ref of this kind, e.g. "memory".
            table: With view "tables", one table by its 1-based T number or table chunk handle, e.g. 1.
            ttl_s: With view "pdf_link" or "page_image", seconds before the signed link expires, at most 3600, e.g. 600.
            under: With a missing-link scan, only refs in the subtree below this memory, the root included, e.g. "me47".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: How far around the ref to read: a rung of the fisheye ladder, optionally with the suffix +recall, e.g. "fisheye".

        Returns:
            The paper card or requested view, with paper and chunk handles shown where they identify rows.

        Example:
            get {"path": "paper/get", "id": "pa496283", "view": "toc"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=['lookup', 'bibtex', 'ris', 'endnote', 'abstract', 'toc', 'summaries', 'health', 'bibliography', 'log', 'abbrevs', 'links', 'raw', 'claims', 'authors', 'chunks', 'sentences', 'ops', 'pdf_link', 'tables', 'figures', 'measures', 'page_image', 'read_region', 'comments', 'corrections', 'retired', 'tags', 'dependants', 'status', 'refs', 'si'] accepted=['abbrevs', 'abstract', 'authors', 'bibliography', 'bibtex', 'chunks', 'claims', 'comments', 'corrections', 'dependants', 'endnote', 'figures', 'health', 'links', 'log', 'lookup', 'measures', 'ops', 'page_image', 'pdf_link', 'raw', 'read_region', 'refs', 'retired', 'ris', 'sentences', 'si', 'status', 'summaries', 'tables', 'tags', 'toc'] skills=['chase-queue', 'count', 'ingest', 'status', 'stubs', 'toc']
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
        hubbed: bool | None = None,
        novel_for: str | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
        exhausted: bool | None = None,
    ) -> str:
        """Search paper passages and records, or list the paper corpus.

        Args:
            view: A corpus listing instead of hits: "stubs", "status" (with ids), "ingest" (with days), "count", "toc" or "chase-queue", e.g. "stubs".
            q: What to look for, in plain words, e.g. "heat transfer".
            mode: Passage matching: "hybrid" (default) mixes term and meaning, "lexical" is terms, "semantic" is meaning, "verbatim" is exact text.
            scope: Search inside this one paper, as a handle or slug; returns passage rows, e.g. "pa5".
            tags: Only papers carrying every one of these tags, each a plain tag or AXIS:value, e.g. ["SPACE:repo-dev"]. With linked_from they filter the linking refs instead.
            page_size: How many results at most on one page, up to 100, e.g. 20.
            page: Which page of the results, counting from 1, e.g. 2.
            exclude: Papers to leave out, as handles or slugs, e.g. ["pa5"].
            after: Only papers published after this year or date, e.g. 2020.
            before: Only papers published before this year or date, e.g. 2024.
            queries: More ways to word the same question, each searched and merged with q, e.g. ["thermal resistance of a heat sink"].
            answers: Passages that would answer the question, each searched and merged with q, e.g. ["The resistance falls as the fin area grows."].
            per_paper: How many hits at most from one paper, e.g. 3.
            unique_per: What one row stands for: "paper" (default) or "chunk"; scope or mode "verbatim" imply "chunk", e.g. "chunk".
            good: Run a deeper search as a background job and return its handle instead of hits; needs q.
            title: Look a paper up by its title (with or without author), no q, e.g. "Cooling loop check".
            author: Look papers up by author, a surname or a full name, no q, e.g. "Fourier".
            exclude_ref_ids: Refs to leave out of the results, by number, e.g. [12, 13].
            include_ref_ids: Only these refs may appear in the results, by number, e.g. [12, 13].
            kw: Navigate by extracted chunk keyword (with view "toc"); one word or a list, e.g. ["phonon", "interface"].
            group_by: With view "count", what to count by: state, meta.<key> or tag:<axis>, comma-separated, e.g. "state".
            agg: With view "count" and group_by, a figure to work out per group, as avg, sum, min or max of a meta key, e.g. "avg:meta.cost".
            since: Only papers added to the corpus after this ISO date or span such as 30m, e.g. "2026-11-01".
            until: Only papers added before this ISO date or span such as 30m, e.g. "2026-12-01".
            ids: With view "status", the papers to report on, as handles or slugs, e.g. ["pa5", "pa6"].
            days: With view "ingest", how many days back, e.g. 7.
            serves: Only papers linked as serving this quest, e.g. "quest:qu12".
            has_fulltext: Only papers whose full text is held.
            record_type: Only whole-record citations of this type: "software" or "dataset", e.g. "software".
            chunk_kind: Only hits in chunks of this kind or kinds, e.g. "table".
            stamp: Only papers carrying this metadata worker or enrichment stamp, e.g. "s2_enrich_failed".
            linked_from: Only papers with an inbound link from a live ref of this kind, e.g. "memory".
            lacks: Only papers with no live link to or from this kind, e.g. "project".
            min_quartile: Minimum Scimago venue quartile to keep: "Q1", "Q2", "Q3" or "Q4", e.g. "Q2".
            unread: Only papers without a closing read note; false keeps only those with one.
            ingested_after: Only papers whose body landed after this ISO date or datetime, e.g. "2026-10-01".
            ingested_before: Only papers whose body landed before this ISO date or datetime, e.g. "2026-11-01".
            id_min: Only refs whose number is at least this, e.g. 1000.
            id_max: Only refs whose number is at most this, e.g. 2000.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            uncited: Leave out sources this draft already cites, by draft handle, e.g. "dr12".
            cited: Only sources this draft already cites, by draft handle, e.g. "dr12".
            hubbed: true keeps only papers a finding hub cites; false leaves them out.
            novel_for: Leave out sources judged not useful for this memory or question, by handle, e.g. "me12".
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.
            exhausted: With view "stubs", only stubs whose automatic fetch gave up (the hand-fetch list).

        Returns:
            Ranked paper or chunk rows with handles, or the requested listing/count and its paper ids.

        Example:
            search {"q": "thermal interface resistance", "t": "paper", "page_size": 5}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["fetch-si"] | None = None,
        identifier: str | None = None,
        doi: str | list[str] | None = None,
        arxiv: str | None = None,
        title: str | None = None,
        year: int | None = None,
        authors: list[str | dict[str, Any]] | str | None = None,
        reason: str | None = None,
        context_ref_id: int | str | None = None,
        verify: bool | None = None,
        text: str | dict[str, str] | None = None,
        citation: str | None = None,
        tags: list[str] | None = None,
        record_type: str | None = None,
        dry_run: bool | str | None = None,
        correction: dict[str, Any] | None = None,
        handle: str | int | None = None,
        pdf_upload: str | None = None,
        pdf_upload_link: bool | None = None,
        pdf_url: str | None = None,
        restore: dict[str, Any] | None = None,
        restore_abort: bool | None = None,
        target: str | int | None = None,
        args_title: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Request a paper stub, or run one maintenance door on an existing paper.

        Never writes a body. With id: text adds a note; mode, pdf_url, pdf_upload, record_type, correction or restore run one door per call.

        Args:
            id: The existing paper a door acts on, e.g. "pa496283". Omit it to mint a stub.
            mode: "fetch-si" queues a supplementary-information fetch for id.
            identifier: Canonical DOI or arXiv identifier of the paper to mint, e.g. "doi:10.1038/nature10352".
            doi: The DOI of the paper to request, e.g. "10.1000/xyz123". A list queues one ingest per DOI and combines with nothing else.
            arxiv: The arXiv id of the paper, e.g. "2301.01234".
            title: When minting, the paper's title; alone it requests a title-only stub, e.g. "Heat transfer in thin films".
            year: When minting, the year of publication, e.g. 2021.
            authors: When minting, the authors, one name each, e.g. ["Fourier, J."].
            reason: Why, kept with the request; required by pdf_upload, e.g. "needed for the review".
            context_ref_id: Ref that caused this paper to be requested, e.g. "qu12".
            verify: Check the identifier in the registries before minting (default true); false is for a known registry gap.
            text: With id, a note to append to the paper, e.g. "Table 2 repeats the 2019 data.". Without id it is refused. Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            citation: A formatted citation to resolve and mint, e.g. "Phys. Rev. B 47, 558 (1993)".
            tags: When minting, tags to put on the stub, each a plain tag or AXIS:value, e.g. ["SPACE:repo-dev"].
            record_type: With id, type a chunkless record as "software" or "dataset", e.g. "software".
            dry_run: With restore, restore_abort or pdf_upload, say what would change and change nothing, e.g. true.
            correction: With id, record one passage correction: extracted_span, corrected_span, tier ("human-read", "inferred" or "confirmed-misprint") and reader, e.g. {"extracted_span": "1O2", "corrected_span": "102", "tier": "human-read", "reader": "Reto"}.
            handle: With restore and target "new", the slug of the paper the restore creates, e.g. "smith2021thermal".
            pdf_upload: SHA256 returned by the upload staging area, with reason, to attach that PDF to id, e.g. "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08".
            pdf_upload_link: With id, mint a single-use signed PDF upload link, e.g. true.
            pdf_url: With id, queue a pull of this public PDF URL into the paper, e.g. "https://example.org/paper.pdf".
            restore: One slice of the paper's ops-view export, sent one slice per call in window order, to rebuild the body of id, e.g. {"kind": "paper", "window": 1}.
            restore_abort: Abort an in-flight restore on id and clear its restore state, e.g. true.
            target: With restore, "same" (default) restores into id's paper, "new" creates one, e.g. "same".
            args_title: Same as title; the handler reads either, e.g. "Heat transfer in thin films".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The minted or reused paper id and what was queued; maintenance doors return their receipt or preview.

        Example:
            create {"path": "paper/put", "doi": "10.1038/nature10352"}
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
        attach_pdf: str | None = None,
        cite_key: str | None = None,
        clear: list[str] | None = None,
        clear_abstract: bool | None = None,
        clear_stamp: str | list[str] | None = None,
        confirm_chunk_pins: bool | None = None,
        convert_to: str | None = None,
        drop_body: bool | None = None,
        drop_identifier: dict[str, Any] | None = None,
        force: bool | None = None,
        keep_pdf: bool | None = None,
        merge_into: str | int | None = None,
        move_body_to: str | int | None = None,
        move_identifier_to: dict[str, Any] | None = None,
        move_pdf_to: str | int | None = None,
        pdf_pointer: str | None = None,
        pdf_sha256: str | None = None,
        args_reason: str | None = None,
        redirect_to: str | int | None = None,
        reextract: bool | None = None,
        retire: bool | None = None,
        split_body: dict[str, Any] | None = None,
        subtype: str | None = None,
        reason: str | None = None,
        mode: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Edit paper metadata, or run one audited repair door.

        Give metadata fields, or exactly one repair door (it takes no field); every door needs a reason.

        Args:
            id: The paper: handle, citation slug or numeric id, e.g. "pa496283". A list works only with clear_stamp.
            title: The short header of the ref, one line, e.g. "Cooling loop check".
            year: The year of publication, e.g. 2021.
            authors: Replacement authors, names like "Family, Given" or {family, given} objects; use clear to blank them, e.g. ["Fourier, J."].
            abstract: Replacement abstract text; use clear_abstract to blank it, e.g. "We measure the thermal conductivity of...".
            doi: Replacement DOI; an empty string removes it, e.g. "10.1000/xyz123".
            arxiv: Replacement arXiv id; an empty string removes it, e.g. "2301.01234".
            journal: Replacement journal or venue, e.g. "Nature".
            entry_type: Bibliographic entry type, e.g. "article".
            booktitle: Book or proceedings title for a chapter or conference entry, e.g. "Proceedings of the National Academy of Sciences".
            editors: Replacement editors as names or name dictionaries, e.g. ["Editor, Ada"].
            publisher: Replacement publisher, e.g. "Springer".
            volume: Replacement volume, e.g. "47".
            issue: Replacement issue, e.g. "2".
            pages: Replacement page range or article number, e.g. "558-565".
            url: Replacement URL of the paper, e.g. "https://example.org/page".
            supplement_of: Mark this paper as supplementary material of another paper; it does not combine with bibliographic edits, e.g. "pa496283".
            dry_run: Preview the change and write nothing, e.g. true.
            attach_pdf: Door: attach the already-held PDF with this sha256 to the paper, e.g. "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08".
            cite_key: Door: rename the citation key and move the stored PDF to match, e.g. "smith2021thermal".
            clear: Door: blank these fields, "authors" and/or "year", e.g. ["authors", "year"].
            clear_abstract: Door: blank the abstract, e.g. true.
            clear_stamp: Door: clear worker-retry stamps (a name or list) so the paper is retried; needs no reason and the only door that takes an id list, e.g. "s2_enrich_failed".
            confirm_chunk_pins: With merge_into, confirm although chunks of the duplicate are pinned, e.g. true.
            convert_to: Door: convert a misfiled paper to a "datasheet" or "pres", e.g. "datasheet".
            drop_body: Door: drop the extracted body; with keep_pdf the PDF is kept so it can be re-extracted, e.g. true.
            drop_identifier: Door: remove one identifier row, e.g. {"scheme": "doi", "value": "10.1000/bad"}.
            force: With retire true, retire a paper that has a body, PDF, identifiers or citations, e.g. true.
            keep_pdf: With drop_body only, keep the stored PDF, e.g. true.
            merge_into: Door: fold this duplicate into the surviving paper and redirect it there, e.g. "pa496284".
            move_body_to: Door: move the extracted body onto another paper, e.g. "pa496284".
            move_identifier_to: Door: move one identifier row to another live paper, e.g. {"scheme": "doi", "value": "10.1000/xyz", "to": "pa496284"}.
            move_pdf_to: Door: move the stored PDF onto another paper, e.g. "pa496284".
            pdf_pointer: Door: point the paper at another PDF sha256 it already carries, e.g. "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08".
            pdf_sha256: With drop_body, reextract or move_pdf_to, which attached PDF to keep, re-read or move, e.g. "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08".
            args_reason: Same as reason; wins when both are given, e.g. "duplicate record".
            redirect_to: Door: re-point a merge tombstone at another surviving paper, e.g. "pa496284".
            reextract: Door: drop the extracted body, keep the PDF and queue extraction again, e.g. true.
            retire: Door: retire a phantom stub; false un-retires it, e.g. true.
            split_body: Door: move the body onto a new paper made from this metadata; title is required, e.g. {"title": "The body's real title", "year": 2019}.
            subtype: With convert_to "datasheet", the datasheet subtype, e.g. "datasheet".
            reason: Why, recorded with the change; every door needs it, e.g. "duplicate record".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The edited paper id and the fields or door outcome; a dry run returns the preview only.

        Example:
            create {"path": "paper/edit", "id": "pa496283", "title": "A corrected title"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        dry_run: bool | None = None,
        comment: int | None = None,
        restore: bool | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Hide or restore one note attached to a paper.

        The paper itself is never deleted; comment is required (retire a phantom stub with edit).

        Args:
            id: The paper holding the note: handle, citation slug or numeric id, e.g. "pa496283".
            dry_run: Say what would change and change nothing.
            comment: The number of the note to hide, e.g. 3.
            restore: With comment, bring back a note that was hidden, e.g. true.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The note operation receipt, or its dry-run preview.

        Example:
            destroy {"path": "paper/delete", "id": "pa496283", "comment": 3}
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
        """Add or remove tags on one paper or a batch of papers.

        Args:
            id: The paper: handle, citation slug or numeric id, e.g. "pa496283". A list tags several in one transaction.
            add: Tags to add, e.g. ["STATUS:open"].
            remove: Tags to remove, e.g. ["SPACE:research"].
            reason: Why the change is made, recorded as an event on each paper, e.g. "reclassified".

        Returns:
            A receipt with how many tags were added and removed and the affected ids.

        Example:
            create {"path": "paper/tag", "id": "pa496283", "add": ["SPACE:research"]}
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
        """Link a paper to another thing, or remove that link.

        Args:
            id: The paper at the source end: handle, citation slug or numeric id, e.g. "pa496283". One paper only.
            mode: "add" makes the link (the default), "remove" takes it away.
            target: The thing to link to, as a handle or kind:id, e.g. "memory:me47".
            rel: The link relation, a slug, e.g. "related-to".
            meta: Edge metadata kept on the new link (add only), as a JSON object, e.g. {"note": "checked"}.
            reason: Why the link is made, kept on the edge (add only), e.g. "cited in the methods".

        Returns:
            A receipt with how many links were added and removed.

        Example:
            create {"path": "paper/link", "id": "pa496283", "target": "memory:me47", "rel": "cites"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

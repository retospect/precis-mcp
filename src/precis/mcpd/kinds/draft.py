"""The ``draft`` kind: an editable, chunk-native document.

Delegates to ``precis.handlers.draft.DraftHandler`` through the host
(``call.verb``); nothing here reads the store.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "draft"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Draft(Plugin):
    """Living documents: chunked prose, lists, figures, tables, review state."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: str | None = None,
        q: str | None = None,
        targets: list[str] | None = None,
        project: str | int | None = None,
        against: str | int | None = None,
        by_section: str | None = None,
        check: str | int | None = None,
        cols: list[str] | str | None = None,
        cursor: str | None = None,
        handles: list[str] | None = None,
        limit: int | None = None,
        meta_key: str | None = None,
        of_kind: str | None = None,
        offset: int | None = None,
        only: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        rel: str | None = None,
        rows: list[str] | str | None = None,
        where: str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read drafts, one draft outline or chunk, or an audit, links or table view.

        Omit `id` to list drafts. A chunk handle is `dc<N>`; a window such as
        `dc12-2..3` reads neighbouring chunks in reading order. Give `id` or `project`, not both.

        Args:
            id: The draft slug or ref, one chunk handle, a chunk window, or a list of up to 50 of these, e.g. "nanotrans" or "dc12".
            view: "outline" (the default), "toc", "wordcount", "hygiene", "backfill" and "render" work on a draft or a chunk. Only on a whole draft: "log", "raw", "links", "integration", "review", "cites", "citations", "cited-papers", "cite-gap". Only on a chunk: "history", "proposals", "stats", "toon", "table", "review-diff" or an eye-ladder label, e.g. "toc".
            q: Find this text inside one draft or chunk instead of rendering the plain read; not with an id list, e.g. "amine sites".
            targets: With view "backfill" on a chunk, more section handles to include in the sweep, e.g. ["dc18"].
            project: Read the draft owned by this project todo instead of using id, e.g. 745644.
            against: With view "citations", diff this draft's cited-paper set against another draft, e.g. "nanotrans-r2".
            by_section: With view "cites", also count each finding handle inside this heading's subtree, e.g. "dc20".
            check: With view "cited-papers", re-check one paper handle or every unchecked paper with "unchecked", e.g. "unchecked".
            cols: With view "toon" or "table", the column ids, names or ranges to show, e.g. ["gap_eV"].
            cursor: With view "links", continue at the cursor the previous page printed, e.g. "out:812".
            handles: With view "cites" (a single draft slug, no q, targets or project), the finding handles to count, e.g. ["fi348958"].
            limit: With view "links" or "table", how many rows at most, e.g. 20.
            meta_key: With view "raw", show only this whole meta field, e.g. "workspace".
            of_kind: With view "links", only links to refs of this kind, e.g. "paper".
            offset: With a paged table or audit view, the zero-based row to continue from, e.g. 20.
            only: With view "cited-papers", filter rows to "unchecked", "retracted" or "missing", e.g. "unchecked".
            page: With a paged audit view, which page counting from 1, e.g. 2.
            page_size: With a paged audit or history view, how many rows at most, e.g. 50.
            rel: With view "links", only links of this relation, e.g. "derived-from".
            rows: With view "toon" or "table", the row ids or ranges to show, e.g. ["r2k7..h8n3"].
            where: With view "toon" or "table", a row-filter expression over column names, e.g. "gap_eV > 1".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: The neighbourhood to read around one chunk, e.g. "fisheye+1hop".

        Returns:
            The requested draft list, outline, verbatim chunk or window, or the rows and ids of the named view.

        Example:
            get {"path": "draft/get", "id": "nanotrans", "view": "toc"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        q: str | None = None,
        mode: str | None = None,
        scope: str | int | None = None,
        flags: str | None = None,
        headings_only: bool | None = None,
        tags: list[str] | None = None,
        page_size: int | None = None,
        page: int | None = None,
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
        """Search prose across every draft, one draft, or one section subtree.

        `q` is required.

        Args:
            id: A draft or chunk scope; accepted as another spelling of scope, e.g. "dc8".
            q: The words or regular expression to find, e.g. "direct air capture".
            mode: "hybrid" (the default), "lexical", "semantic", "verbatim", or "regex" to grep with `q` as a regular expression, e.g. "lexical".
            scope: Narrow to a draft slug or the subtree under a chunk handle, e.g. "nanotrans".
            flags: With mode "regex", regex flags such as "i" or "s", e.g. "i".
            headings_only: Match only heading chunks.
            tags: Require these tags on the draft; not with mode "regex", e.g. ["topic:catalysis"].
            page_size: How many results at most on one page, e.g. 20.
            page: Which page of results, counting from 1, e.g. 2.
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
            Matching passages, each naming its draft and `dc<N>` chunk handle.

        Example:
            search {"q": "direct air capture", "t": "draft", "scope": "nanotrans"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: str | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        project: str | int | None = None,
        chunk_kind: str | None = None,
        at: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        terms: list[Any] | None = None,
        chunks: list[Any] | None = None,
        image: str | None = None,
        mime: str | None = None,
        origin: str | None = None,
        permission: dict[str, Any] | None = None,
        table: str | dict[str, Any] | None = None,
        caption: str | None = None,
        regen: dict[str, Any] | None = None,
        columns: list[dict[str, Any]] | None = None,
        rows: list[list[Any]] | None = None,
        footer: dict[str, Any] | None = None,
        render: str | None = None,
        plots: list[str] | None = None,
        voice: str | None = None,
        lang: str | None = None,
        copy_of: str | int | None = None,
        cite_gap_dismiss: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create or fork a draft, add chunks to one, or dismiss a cite-gap candidate.

        A new draft needs `id` (its slug) and `project` (a project todo that has no draft
        yet); a fork needs `copy_of` and `project`. Adding a chunk needs `id` (the draft
        slug or a chunk handle) and `text`.

        Args:
            id: The new draft's slug, the draft to write into, or a chunk whose draft receives the new chunk right after it, e.g. "nanotrans".
            mode: Only "create" is accepted and changes nothing; omit it for ordinary writes, e.g. "create".
            text: The chunk prose or figure caption, required for a chunk; a markdown bullet block becomes a structured list, e.g. "Nanoscale transistors switch at low voltage." Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: The title of a newly created or forked draft, e.g. "Nanoscale Transistors".
            project: The owning project todo id for a create or fork; a project owns one draft, and on a fork a title string mints a fresh project, e.g. 745644.
            chunk_kind: The chunk type to add, such as "heading", "paragraph", "item", "ulist", "olist", "term", "code", "figure" or "table", e.g. "paragraph".
            at: Placement for a new chunk: first/last, into a parent, or before/after an anchor, e.g. {"after": "dc12"}.
            meta: Chunk or draft metadata as a JSON object; figure view recipes and code languages use it, e.g. {"language": "python"}.
            terms: A batch of glossary term entries, each a string or an entry with text and meta; not with chunks, e.g. [{"text": "Kil Solvent Joule Warbler", "meta": {"short": "KSJW"}}].
            chunks: A batch of up to 50 chunk entries, all or nothing, each with text and optional chunk_kind, meta and at; chunk_kind, at and meta here are defaults, and the other chunk arguments are refused with it, e.g. [{"chunk_kind": "paragraph", "text": "First result."}].
            image: Base64 image bytes for a static figure chunk, e.g. "iVBORw0KGgoAAAANSUhEUg".
            mime: The figure image's MIME type when it is not to be sniffed, e.g. "image/png".
            origin: A figure's provenance: "original", "own_graph" or "third_party"; third_party needs permission, e.g. "original".
            permission: Clearance metadata for a third-party figure, including publisher, status and grant date, e.g. {"publisher": "ACS", "status": "granted", "granted_at": "2026-01-01"}.
            table: A table chunk's whole grid as a JSON object or JSON string with header and rows, e.g. {"header": ["element", "gap_eV"], "rows": [["Si", 1.12]]}.
            caption: A table's legend, separate from its data, e.g. "Measured band gaps".
            regen: Inert provenance metadata for regenerating a table, e.g. {"source": "dft", "cmd": "vasp relax"}.
            columns: Split-form table column specs, with optional type, unit or formula, e.g. [{"name": "qty"}, {"name": "cost", "formula": "qty*price"}].
            rows: Split-form table data rows in column order, e.g. [[2, 0.5]].
            footer: Table footer aggregates by column, e.g. {"cost": "sum"}.
            render: Python plotting code for a computed graph figure, e.g. "plt.plot(data['tables'][0]['rows'])".
            plots: Data or table chunk handles a computed graph reads, e.g. ["dc42"].
            voice: The narration voice for this chunk, e.g. "af_heart".
            lang: The narration language for this chunk, e.g. "en-us".
            copy_of: Fork every chunk and link of this source draft into a new draft; id names the copy (default "<source>-copy") and project is required, e.g. "nanotrans".
            cite_gap_dismiss: With id as the draft slug, a paper or patent handle to mark off-topic for it; use alone, with reason, e.g. "pa123".
            reason: Why a cite-gap candidate is dismissed, e.g. "outside the declared scope".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The new draft or inserted chunk handles; batches return one handle per top-level entry.

        Example:
            create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "paragraph", "text": "Nanoscale transistors switch at low voltage.", "at": {"after": "dc12"}}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: dict[str, Any] | None = None,
        mode: str | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        find: str | None = None,
        where: str | None = None,
        move: dict[str, Any] | None = None,
        style: str | None = None,
        list_kind: str | None = None,
        word_target: dict[str, Any] | None = None,
        char_target: dict[str, Any] | None = None,
        covers: list[Any] | None = None,
        base_sha: str | None = None,
        authors: list[dict[str, Any]] | str | None = None,
        not_abbrev: list[str] | str | None = None,
        is_abbrev: list[str] | str | None = None,
        sub: dict[str, Any] | str | None = None,
        apply: bool | None = None,
        permission: dict[str, Any] | None = None,
        origin: str | None = None,
        table: str | dict[str, Any] | None = None,
        caption: str | None = None,
        regen: dict[str, Any] | None = None,
        cell: str | dict[str, Any] | None = None,
        footer: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        voice: str | None = None,
        lang: str | None = None,
        review: str | None = None,
        verdict: str | None = None,
        authoring: bool | str | None = None,
        language: str | None = None,
        scaffold: str | None = None,
        dry_run: bool | str | None = None,
        source: dict[str, Any] | None = None,
        render: str | None = None,
        plots: list[Any] | None = None,
        patch: str | None = None,
        toon: str | None = None,
        base: str | None = None,
        add_column: dict[str, Any] | None = None,
        drop_column: str | None = None,
        rename_column: dict[str, Any] | list[Any] | None = None,
        move_column: str | None = None,
        move_row: str | None = None,
        rows: list[Any] | None = None,
        at: dict[str, Any] | str | None = None,
        drop_rows: list[Any] | None = None,
        sort: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Edit a draft or one chunk: text, structure, metadata, review, or table data.

        Use one operation family per call. Most chunk operations address a bare
        `dc<N>`; draft-level operations such as `title`, `meta` and `authoring`
        address the slug.

        Args:
            id: The chunk handle, draft slug, or `'<slug>~<heading>'` selector; a list repeats the same edit per chunk, e.g. "dc12".
            view: Replacement recipe for a structure-view figure chunk, e.g. {"source": "structure:bud22", "refine": 2}.
            mode: "insert" (needs find and where), "replace-content" (rewrite a block's own text, keeping its subsections; takes only id, text, base_sha and dry_run) or, with patch, "update" or "upsert"; omit otherwise, e.g. "replace-content".
            text: New text for a rewrite, replacement text with find, insert text, or a cell's new value, e.g. "The device switches at 0.8 V." Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: Rename the whole draft and its title heading atomically, e.g. "Nanoscale Transistors".
            find: Literal text to locate inside the chunk or table cells, e.g. "60 °C".
            where: With mode "insert" and find, insert "before" or "after" the anchor, e.g. "after".
            move: Move the chunk before/after an anchor or into a parent; first/last choose root position, e.g. {"into": "dc20"}.
            style: Stamp a heading with a section-style skill name, e.g. "paper-methods".
            list_kind: Change a list container; "normal" dissolves it back to prose, e.g. "normal".
            word_target: Set or clear a heading's word budget, e.g. {"min": 100, "max": 250}.
            char_target: Set or clear a heading's character budget, spaces included, e.g. {"max": 1800}.
            covers: Declare classifier categories this draft covers for cite-gap auditing, e.g. ["electrocatalysis"].
            base_sha: The content hash this edit was made against; a stale hash is refused, e.g. "3f9a2c1b4e7d".
            authors: Replace the draft byline; entries are author dicts or names, e.g. [{"name": "J. Fourier"}].
            not_abbrev: Tokens to silence as undefined-abbreviation warnings, e.g. ["CO2"].
            is_abbrev: Tokens to remove from the ignored-abbreviation list, e.g. ["PEC"].
            sub: Regex substitution as {"find": ..., "replace": ...} or "s/a/b/"; over a draft or section it previews unless apply is true, e.g. {"find": "\\*\\*(\\w+)\\*\\*", "replace": "\\1"}.
            apply: Commit a scoped regex substitution previewed by sub.
            permission: Replacement clearance metadata for a third-party figure, e.g. {"publisher": "ACS", "status": "granted", "granted_at": "2026-01-01"}.
            origin: Replacement figure provenance: "original", "own_graph" or "third_party", e.g. "third_party".
            table: Replace a table chunk's whole grid, as a JSON object or JSON string, e.g. {"header": ["element", "gap_eV"], "rows": [["Si", 1.12]]}.
            caption: Replace a table's legend without touching its data, e.g. "Measured band gaps".
            regen: Replace table regeneration provenance metadata, e.g. {"source": "dft", "cmd": "vasp relax"}.
            cell: One table cell as '<row-id>.<col-id>' plus text, or a dict with row, col and value, e.g. "r2k7.k5f9".
            footer: Replace footer aggregate specs on a table; an empty object clears them, e.g. {"cost": "sum"}.
            meta: Patch editable draft-level or term metadata, e.g. {"draft_refresh": {"enabled": False}}.
            voice: Set the narration voice on a chunk, e.g. "af_heart".
            lang: Set the narration language on a chunk, e.g. "en-us".
            review: Record this checker identity's sign-off on a chunk, e.g. "human".
            verdict: With review, the verdict text, default "approved"; "retract" removes that sign-off, e.g. "needs-rework".
            authoring: Turn review-persona inline authoring on or off for the draft, e.g. "on".
            language: Set the draft language used by export; an empty string clears it, e.g. "en-GB".
            scaffold: Append a document class's standard section skeleton, e.g. "paper".
            dry_run: Preview a text or table edit without writing, "full" for the whole result; other operations refuse it, e.g. "full".
            source: Provenance payload recorded with a plain text mutation, e.g. {"authored_by": "review:cites"}.
            render: Replacement Python plotting code for a computed graph figure, e.g. "plt.plot(data['tables'][0]['rows'])".
            plots: Replacement data or table chunk handles a graph reads, replacing the set wholesale, e.g. ["dc42"].
            patch: A TOON subset patch for a stable-id table; mode chooses update or upsert, e.g. "{#\\telement\\tgap_eV}\\nr2k7\\tSi\\t1.12".
            toon: A complete TOON replacement for a stable-id table, guarded with base when needed, e.g. "{#\\telement}\\nr2k7\\tSi".
            base: The table hash the write was made against, from the table read's hash line, e.g. "tbl_9f2ac41d".
            add_column: Add a table column spec, optionally positioned with at, e.g. {"name": "cost", "formula": "qty*price"}.
            drop_column: Remove this table column id or name and its cells, e.g. "cost".
            rename_column: Rename a column as {"from": "<id|name>", "to": "<name>"} or a two-item list, e.g. {"from": "k5f9", "to": "qty"}.
            move_column: Move this table column id or name, positioned with at, e.g. "qty".
            move_row: Move this table row id, positioned with at, e.g. "r2k7".
            rows: Insert these table rows in column order, positioned with at, e.g. [["Ge", 0.67]].
            at: Position for row/column insertion or movement: "start", "end", or before/after an id, e.g. {"after": "r2k7"}.
            drop_rows: Delete table rows by id or id range, e.g. ["r2k7"].
            sort: Sort table rows by a column id or name, ascending by default, e.g. "gap_eV desc".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The edit acknowledgement with affected chunk handles and, for text edits, the new content hash; dry runs return the preview instead.

        Example:
            create {"path": "draft/edit", "id": "dc12", "find": "60 °C", "text": "65 °C"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: str | None = None,
        confirm: str | None = None,
        reason: str | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-retire one draft chunk or, with confirmation, the whole draft.

        Args:
            id: A chunk handle such as "dc12", or the draft slug for the whole document, e.g. "dc12".
            mode: For a heading with children, "promote" lifts the children or "cascade" retires them too, e.g. "promote".
            confirm: Required for a whole draft: exactly "delete-draft-<slug>", e.g. "delete-draft-nanotrans".
            reason: Why the retirement is made, recorded on the delete event, e.g. "superseded by dc45".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            How much was retired; the data remains recoverable as a soft delete.

        Example:
            destroy {"path": "draft/delete", "id": "dc12", "reason": "superseded by dc45"}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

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
        """Place or bind a whole draft, record chunk provenance, or remove a link.

        Args:
            id: The draft slug for whole-draft links, or a chunk handle for derived-from and mention-edge removal, e.g. "nanotrans".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: What to link to, as a handle or kind:id, e.g. "todo:745644".
            rel: "parent", "serves", "draft-of" or "derived-from"; "related-to" is accepted only with mode "remove", e.g. "draft-of".

        Returns:
            How many links were added or removed.

        Example:
            create {"path": "draft/link", "id": "nanotrans", "target": "todo:745644", "rel": "draft-of"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

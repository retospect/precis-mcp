"""precis.handlers.markdown.MarkdownHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "markdown"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Markdown(Plugin):
    """Markdown files under the workspace root: read, search, write and link them."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: str | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a markdown file, one chunk, or the index of markdown files.

        No id lists the files; an id may name the file or select one chunk. A chunk
        selector cannot be combined with view.

        Args:
            id: File path or slug, optionally with a chunk selector (~name, ~3 or
                ~L42-58) or a chunk handle, e.g. "notes/meeting.md~conclusion".
            view: "toc" for the heading tree, "raw" for the source, "links" for
                graph links, or "log" for the file's event trail, e.g. "toc".
            q: Find matching passages inside the file named by id, e.g. "cooling loop".
            cursor: With view "links", where the last page ended, e.g. "20".
            limit: With view "links", how many links at most, e.g. 20.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the neighbourhood instead of the plain page, e.g. "fisheye".

        Returns:
            The index, file overview, source, table of contents, one chunk, or the
            requested links or event log. Chunk answers show their chunk handle.

        Example:
            get {"path": "markdown/get", "id": "notes/meeting.md", "view": "toc"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        scope: str | None = None,
        page_size: int | None = None,
        tags: list[str] | None = None,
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
        """Search markdown chunks by words, meaning, or both.

        Args:
            q: The required query text, e.g. "heat transfer".
            mode: Search method: hybrid, lexical, semantic or verbatim matching.
            scope: One file to search, as path or slug, e.g. "notes/meeting.md".
            page_size: How many hits at most, e.g. 20.
            tags: Only chunks carrying these tags, e.g. ["workspace"].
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
            Matching chunk handles with scores, file titles and excerpts.

        Example:
            search {"q": "heat transfer", "t": "markdown"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["create"] | None = None,
        name: str | None = None,
        text: str | dict[str, str] | None = None,
        tags: list[str] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a new markdown file.

        This verb only creates; use edit to change an existing file. Give id (with mode
        "create") or name.

        Args:
            id: Path or slug of the file to create, e.g. "notes/meeting.md".
            mode: Only "create"; required with id, the name form defaults to it.
            name: Bare workspace name for the new file instead of an explicit path,
                e.g. "meeting-notes".
            text: The markdown source to write, e.g. "# Meeting\\n\\nFirst item.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Tags to put on the new file, e.g. ["workspace"].
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created file's identity and write acknowledgement.

        Example:
            create {"path": "markdown/put", "id": "notes/meeting.md", "mode": "create", "text": "# Meeting\\n\\nFirst item."}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["find-replace", "append", "insert", "replace", "trust"]
        | None = None,
        text: str | dict[str, str] | None = None,
        find: str | None = None,
        before: str | None = None,
        after: str | None = None,
        where: str | None = None,
        match: str | None = None,
        nth: int | None = None,
        dry_run: bool | str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Replace, insert or append text in a markdown file.

        A chunk selector in id bounds the edit to that chunk; mode "replace" needs one.

        Args:
            id: File or chunk to edit, e.g. "notes/meeting.md~conclusion".
            mode: "find-replace" (the default) swaps found text, "insert" adds text
                beside found text, "replace" rewrites the chunk named in id, "append"
                adds text to the end of the file. "trust" records a trust act (see trust) instead of an edit.
            text: The new text; required in every mode. "" with find-replace deletes
                the match, e.g. "Updated conclusion.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            find: Exact literal text to locate; required for insert and find-replace,
                e.g. "old wording".
            before: Bytes that must immediately precede the match, e.g. "over ".
            after: Bytes that must immediately follow the match, e.g. " fence".
            where: With mode insert (required there), put text "before" or "after"
                the match, e.g. "before".
            match: Which matches to use, default "unique" (more than one match is
                refused): unique, first, all or nth, e.g. "first".
            nth: With match "nth", the 1-based occurrence to use, e.g. 2.
            dry_run: Preview find-replace or insert without writing: true or "diff"
                for a diff, "full" for more, e.g. "diff".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The write acknowledgement with the edited line span and current chunk,
            or the preview when dry_run is set.

        Example:
            create {"path": "markdown/edit", "id": "notes/meeting.md", "mode": "find-replace", "find": "old wording", "text": "new wording"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        confirm: str | None = None,
        dry_run: bool | None = None,
        reason: str | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Delete one markdown chunk, or a whole markdown file.

        A file delete needs the exact confirmation string; a chunk delete takes no reason.

        Args:
            id: Chunk selector to delete, or file to delete wholly,
                e.g. "notes/meeting.md~conclusion".
            confirm: Whole-file confirmation, exactly "delete-file-<slug>",
                e.g. "delete-file-notes--meeting".
            dry_run: Preview what would be deleted and change nothing; a whole-file
                preview needs no confirm.
            reason: Why a whole file was deleted, recorded on its retired ref; refused
                with a chunk selector, e.g. "superseded by project-notes".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            What was deleted, or the preview when dry_run is set.

        Example:
            destroy {"path": "markdown/delete", "id": "notes/meeting.md~conclusion", "dry_run": true}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> str:
        """Add or remove tags on a markdown file.

        Args:
            id: File path or slug to tag; a chunk selector is refused, e.g. "notes/meeting.md".
            add: Tags to add, e.g. ["STATUS:open"].
            remove: Tags to remove, e.g. ["STATUS:open"].

        Returns:
            How many tags were added and removed.

        Example:
            create {"path": "markdown/tag", "id": "notes/meeting.md", "add": ["STATUS:open"]}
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
    ) -> str:
        """Link a markdown file to another ref, or remove that link.

        Args:
            id: File path or slug to link from; a chunk selector is refused, e.g. "notes/meeting.md".
            mode: add makes the link, remove takes it away.
            target: The ref to link to, as kind:id or handle, e.g. "memory:me47".
            rel: The link relation, e.g. "related-to".

        Returns:
            How many links were added and removed.

        Example:
            create {"path": "markdown/link", "id": "notes/meeting.md", "target": "memory:me47", "rel": "related-to"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

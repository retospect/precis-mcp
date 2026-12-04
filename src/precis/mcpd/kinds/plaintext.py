"""precis.handlers.plaintext.PlaintextHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "plaintext"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Plaintext(Plugin):
    """Plaintext files under the workspace root: read, search, write and link them."""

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
        """Read a plaintext file, one paragraph, or the index of plaintext files.

        No id lists the files; an id may name the file or select one paragraph.

        Args:
            id: File path, slug or paragraph handle, optionally with a paragraph selector,
                e.g. "logs/2026-05.txt" or "logs/2026-05.txt~opened-laptop-at-0915".
            view: "raw" for the source, "links" for graph links, or "log" for the
                file's event trail, e.g. "raw".
            q: Find matching passages inside the file named by id, e.g. "cooling loop".
            cursor: With view "links", where the last page ended, e.g. "20".
            limit: With view "links", how many links at most, e.g. 20.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the neighbourhood instead of the plain page, e.g. "fisheye".

        Returns:
            The index, file overview, source, one paragraph, or the requested links
            or event log. Paragraph answers show their paragraph handle.

        Example:
            get {"path": "plaintext/get", "id": "logs/2026-05.txt", "view": "raw"}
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
        """Search plaintext paragraphs by words, meaning, or both.

        Args:
            q: The required query text, e.g. "heat transfer".
            mode: Search method: hybrid, lexical, semantic or verbatim matching.
            scope: One file to search, as path or slug, e.g. "logs/2026-05.txt".
            page_size: How many hits at most (default 10), e.g. 20.
            tags: Only paragraphs carrying these tags, e.g. ["workspace"].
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
            Matching paragraph handles with scores, file titles and excerpts.

        Example:
            search {"q": "heat transfer", "t": "plaintext"}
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
        """Create a new plaintext file.

        This verb only creates; use edit to change an existing file.

        Args:
            id: Path or slug of the file to create, e.g. "logs/2026-05.txt".
            mode: Creation mode; required with id, while the name form defaults to it.
            name: Bare workspace name for the new file instead of an explicit path,
                e.g. "meeting-notes".
            text: The plaintext to write, e.g. "Opened laptop at 09:15.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Tags to put on the new file, e.g. ["workspace"].
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created file's identity and write acknowledgement.

        Example:
            create {"path": "plaintext/put", "id": "captures/session-2026-05-01", "mode": "create", "text": "Opened laptop at 09:15."}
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
        """Replace, insert or append text in a plaintext file.

        A paragraph selector in id bounds the edit to that paragraph.

        Args:
            id: File or paragraph to edit, e.g. "logs/2026-05.txt~opened-laptop-at-0915".
            mode: "find-replace" (default) swaps literal text, "replace" rewrites the
                paragraph named in id (needs ~selector), "append" adds to the file,
                "insert" adds text beside a match. "trust" records a trust act (see trust) instead of an edit.
            text: Replacement or inserted text; empty text deletes the match,
                e.g. "Updated conclusion.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            find: Exact literal text to locate for insert or find-replace,
                e.g. "old wording".
            before: Bytes that must immediately precede the match, e.g. "over ".
            after: Bytes that must immediately follow the match, e.g. " fence".
            where: With mode insert, put text "before" or "after" the match,
                e.g. "before".
            match: Which matches to use: unique (default; refuses several), first, all or nth, e.g. "first".
            nth: With match "nth", the 1-based occurrence to use, e.g. 2.
            dry_run: Preview without writing; true gives a diff, or use "full",
                e.g. "diff".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The write acknowledgement with the edited line span and current paragraph,
            or the preview when dry_run is set.

        Example:
            create {"path": "plaintext/edit", "id": "logs/2026-05.txt", "mode": "find-replace", "find": "old wording", "text": "new wording"}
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
        """Delete one plaintext paragraph, or a whole plaintext file.

        A file delete needs the exact confirmation string the refusal names.

        Args:
            id: Paragraph selector to delete, or file to delete wholly,
                e.g. "logs/2026-05.txt~opened-laptop-at-0915".
            confirm: Whole-file confirmation, exactly "delete-file-<slug>",
                e.g. "delete-file-logs--2026-05".
            dry_run: Preview what would be deleted and change nothing.
            reason: Why a whole file was deleted, recorded on its retired ref;
                refused with a paragraph selector, e.g. "superseded by project-notes".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            What was deleted, or the preview when dry_run is set.

        Example:
            destroy {"path": "plaintext/delete", "id": "logs/2026-05.txt~opened-laptop-at-0915", "dry_run": true}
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
        """Add or remove tags on a plaintext file.

        Args:
            id: File path or slug to tag, e.g. "logs/2026-05.txt".
            add: Tags to add, e.g. ["topic:cooling"].
            remove: Tags to remove, e.g. ["topic:draft"].

        Returns:
            How many tags were added and removed.

        Example:
            create {"path": "plaintext/tag", "id": "logs/2026-05.txt", "add": ["topic:cooling"]}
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
        """Link a plaintext file to another ref, or remove that link.

        Args:
            id: File path or slug to link from, e.g. "logs/2026-05.txt".
            mode: add makes the link, remove takes it away.
            target: The ref to link to, as kind:id or handle, e.g. "memory:me47".
            rel: The link relation, e.g. "related-to".

        Returns:
            How many links were added and removed.

        Example:
            create {"path": "plaintext/link", "id": "logs/2026-05.txt", "target": "memory:me47", "rel": "related-to"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

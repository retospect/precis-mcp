"""precis.handlers.tex.TexHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "tex"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Tex(Plugin):
    """LaTeX files under the workspace root: section-aware reading, search and edits."""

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
        """Read a LaTeX file, one section-aware block, or the file index.

        In path form keep the .tex extension; no id lists the files.

        Args:
            id: File path or slug (a path with "/" written "--"), or a block handle,
                optionally with a block selector ~name, ~N or ~L42-58,
                e.g. "chapters/intro.tex" or "chapters/intro.tex~kinetics".
            view: "toc" for the recursive section tree or "raw" for verbatim
                source; not with a block selector, e.g. "toc".
            q: Find matching passages inside the file or block named by id; needs
                id and no view, e.g. "activation energy".
            cursor: Accepted for links paging but tex has no links view; leave
                unset, e.g. "20".
            limit: Accepted for links paging but tex has no links view; leave
                unset, e.g. 20.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the neighbourhood instead of the plain page, e.g. "fisheye".

        Returns:
            The index, file overview, recursive table of contents, verbatim source,
            or one block. Block answers show their block handle.

        Example:
            get {"path": "tex/get", "id": "main.tex", "view": "toc"}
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
        """Search LaTeX blocks by words, meaning, or both.

        Args:
            q: The query text; required, e.g. "activation energy".
            mode: hybrid merges words and meaning, lexical is words only, semantic is
                meaning only, verbatim needs the exact phrase.
            scope: One file to search, as slug or path, e.g. "chapters--intro".
            page_size: How many hits at most, e.g. 20.
            tags: Only blocks carrying these tags, e.g. ["workspace"].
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
            Matching block handles with scores, file titles and excerpts.

        Example:
            search {"q": "activation energy", "t": "tex"}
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
        """Create a new LaTeX file.

        Refuses a file that exists; use edit to change one. Give id with mode "create", or name.

        Args:
            id: Path or slug of the file to create; keep .tex in path form,
                e.g. "chapters/discussion.tex".
            mode: Must be "create" when id is given; with name alone it is implied.
            name: Name for the new file when no id is given: lowercase letters, digits
                and hyphens, no directory (the workspace picks it); needs an active
                workspace, e.g. "discussion".
            text: The LaTeX source to write; omitted gives an empty file,
                e.g. "\\section{Discussion}". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Tags to put on the new file, e.g. ["workspace"].
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created file's identity and write acknowledgement.

        Example:
            create {"path": "tex/put", "name": "discussion", "text": "\\\\section{Discussion}"}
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
        """Replace, insert or append literal LaTeX source.

        A block selector in id bounds the edit to that block. mode replace needs one;
        find-replace and insert need find and text.

        Args:
            id: File or block to edit, e.g. "chapters/intro.tex~kinetics".
            mode: find-replace (the default) swaps found source, insert adds beside
                it, append adds a paragraph at the end, replace rewrites one block. "trust" records a trust act (see trust) instead of an edit.
            text: Replacement, inserted or appended source; with find-replace, empty
                text deletes the match, e.g. "Updated paragraph.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            find: Exact literal source to locate, e.g. "\\citep{Smith2020}".
            before: Bytes that must immediately precede the match, e.g. "over ".
            after: Bytes that must immediately follow the match, e.g. " fence".
            where: Required with mode insert: "before" or "after" the match, e.g. "after".
            match: Which matches to use: unique (default; refuses several), first, all
                (not with insert) or nth, e.g. "first".
            nth: With match "nth" only, the 1-based occurrence to use, e.g. 2.
            dry_run: Preview without writing; true or "diff" shows a diff, "full" the
                edited text, e.g. "diff".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The write acknowledgement with the edited line span and current block,
            or the preview when dry_run is set.

        Example:
            create {"path": "tex/edit", "id": "chapters/intro.tex", "mode": "find-replace", "find": "old wording", "text": "new wording"}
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
        """Delete one LaTeX block, or a whole LaTeX file.

        A file delete needs the exact confirmation string the refusal names.

        Args:
            id: A block (with ~selector) to delete, or a file to delete wholly,
                e.g. "chapters/intro.tex~kinetics".
            confirm: Whole-file delete only: exactly "delete-file-<slug>", e.g.
                "delete-file-chapters--intro".
            dry_run: Preview what would be deleted and change nothing; needs no confirm.
            reason: Whole-file delete only (refused with a block selector): why, recorded
                on the retired ref, e.g. "superseded by a rewritten chapter".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            What was deleted, or the preview when dry_run is set.

        Example:
            destroy {"path": "tex/delete", "id": "chapters/intro.tex~kinetics", "dry_run": true}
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
        """Add or remove tags on a LaTeX file.

        Args:
            id: File path or slug to tag, not a block, e.g. "chapters/intro.tex".
            add: Tags to add; give add or remove, e.g. ["STATUS:open"].
            remove: Tags to remove, e.g. ["STATUS:open"].

        Returns:
            How many tags were added and removed.

        Example:
            create {"path": "tex/tag", "id": "chapters/intro.tex", "add": ["STATUS:open"]}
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
        """Link a LaTeX file to another ref, or remove that link.

        Args:
            id: File path or slug to link from, not a block, e.g. "chapters/intro.tex".
            mode: add (the default) makes the link, remove takes it away.
            target: The ref to link to, as kind:id or handle; required, e.g. "memory:me47".
            rel: The link relation, e.g. "related-to".

        Returns:
            How many links were added and removed.

        Example:
            create {"path": "tex/link", "id": "chapters/intro.tex", "target": "memory:me47", "rel": "related-to"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

"""precis.handlers.python.PythonHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "python"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {
    "search": {
        "view": "search accepts view only to refuse it; use mode or get views",
    },
}


class Python(Plugin):
    """Python repositories as a navigable code graph, with gated source writes."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: Literal[
            "toc",
            "outline",
            "source",
            "callgraph",
            "entries",
            "runtrace",
            "callers",
            "importers",
            "imports",
            "provenance",
            "tests",
            "impact",
            "placed",
            "params",
            "bare",
            "context",
            "meta",
            "fisheye",
        ]
        | None = None,
        expected_root: str | None = None,
        snippet: str | None = None,
        entry: str | None = None,
        depth: int | None = None,
        max_results: int | None = None,
        base: str | None = None,
        head: str | None = None,
        cross_repo: bool | None = None,
        argv: list[str] | None = None,
        env: dict[str, str] | None = None,
        timeout: int | None = None,
        max_events: int | None = None,
        expand_stdlib: bool | None = None,
        checkout: str | None = None,
        run: int | str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a Python repository, file, symbol, or code anchor.

        No id lists the configured repos. Canonical addresses are "<alias>/<file.py>"
        and "<alias>/<file.py>/<Class>/<method>", optionally followed by "@<hash>".
        Legacy "<alias>::<qualname>", "<alias>/<file.py>~L12-L20" and anchor
        handles "an<N>" remain accepted; note anchors require a legacy database.
        runtrace executes code and is refused unless the server enables it.

        Args:
            id: A repo alias, file, line range, qualname or anchor handle,
                e.g. "main/src/precis/dispatch.py/Hub/handler_for".
            view: toc and outline (structure), source, callers, importers, imports,
                tests, impact, params, provenance; placed takes a "ws-<slug>::<qualname>"
                id; callgraph, entries and runtrace take a bare alias id; bare, context,
                meta and fisheye need an anchor handle, e.g. "callers".
            expected_root: Absolute checkout path the alias must point at, else the read is
                refused; needs an alias id, e.g. "/work/repo".
            snippet: Saved signature line used to re-find a missing id@hash reference,
                e.g. "def handler_for(self, kind: str) -> Any | None:".
            entry: Required for callgraph and runtrace: module:function or
                module.function, e.g. "precis.cli:main".
            depth: Traversal depth for callgraph, tests or impact, default 3, e.g. 3.
            max_results: Maximum rows for tests or impact, default 25, e.g. 25.
            base: Starting revision for view impact on an alias or file id (required there;
                not allowed on a qualname id), e.g. "HEAD~1".
            head: Ending revision for view impact; defaults to the working tree, e.g. "HEAD".
            cross_repo: Let callgraph or runtrace follow into other configured repos.
            argv: Arguments for the runtrace entry point, e.g. ["--help"].
            env: Environment overrides for runtrace, e.g. {"PYTHONPATH": "src"}.
            timeout: Runtrace time limit in seconds, 1 to 60, default 10, e.g. 10.
            max_events: Maximum runtrace events, 1 to 1,000,000, default 2000, e.g. 2000.
            expand_stdlib: Expand standard-library frames in runtrace instead of folding them.
            checkout: Checkout alias to read an anchor in; only with an anchor handle id,
                e.g. "wt-fix".
            run: With view placed, the run job ref id to inspect, e.g. 42.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood of the symbol instead of its page, e.g. "fisheye+1hop".

        Returns:
            The requested map, source slice, symbol contract, graph edges, test or
            impact report, provenance, trace, anchor state, or fisheye page; reads
            name the checkout and indexed corpus they used.

        Example:
            get {"path": "python/get", "id": "main/src/precis/dispatch.py/Hub/handler_for", "view": "callers"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim", "pattern", "literal"]
        | None = None,
        scope: str | None = None,
        expected_root: str | None = None,
        page_size: int | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Find Python symbols by name, meaning, structure, or string value.

        Args:
            q: Required. In pattern mode, AND-ed predicates such as "async",
                "@property" or a regex on qualname or signature; in literal mode one
                whole string value, e.g. "cache invalidation".
            mode: hybrid (default), lexical or semantic ranking; pattern for structural
                predicates; literal (or verbatim) finds string constants by value.
            scope: One repo alias, "<alias>::<qualname prefix>" or "<alias>/<file.py>",
                e.g. "main/src/precis/dispatch.py".
            expected_root: Absolute checkout path the scope alias must point at; needs
                scope, e.g. "/work/repo".
            page_size: How many symbol hits at most, default 10, e.g. 20.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Ranked symbol addresses with signature, file and score evidence; a
            literal search instead lists each matching string constant's enclosing
            symbol and line.

        Example:
            search {"q": "cache invalidation", "t": "python", "scope": "main"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["create", "anchor"] | None = None,
        text: str | dict[str, str] | None = None,
        note: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a Python file, or mint a code anchor for a source range.

        mode is required. anchor needs a two- or three-line range; region edits belong to edit.

        Args:
            id: File path to create, or file line range to anchor,
                e.g. "main/src/precis/audit.py" or "main/src/precis/dispatch.py~L12-L14".
            mode: Required. create writes a new file (must not already exist); anchor mints
                a handle for the addressed line range.
            text: Python source for create; for anchor, a fallback note when note is
                absent, e.g. "AUDIT = True". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            note: Short text kept with a minted anchor, at most 2000 characters; only
                with mode anchor, e.g. "dispatch entry".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created file acknowledgement with parse and format results, or the
            minted or refreshed anchor handle and its location.

        Example:
            create {"path": "python/put", "id": "main/src/precis/audit.py", "mode": "create", "text": "AUDIT = True"}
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
        allow_rename: bool | None = None,
        dry_run: bool | str | None = None,
        base_sha: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Edit Python source by symbol, file, or guarded line range.

        Writes are parse- and ruff-gated and refused on a read-only server. A qualname edit is
        position-independent. find-replace and insert need find and text; replace and append
        need text.

        Args:
            id: File, line range or qualname to edit; the search for find stays inside it,
                e.g. "main/src/precis/dispatch.py/Hub/handler_for".
            mode: find-replace (default) swaps literal text; insert adds text beside a
                match; replace rewrites the addressed region; append adds to the end of
                a file (file id only). "trust" records a trust act (see trust) instead of an edit.
            text: Replacement or inserted Python source; with find-replace, empty text
                deletes the match, e.g. "    return self.handlers.get(kind)". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            find: Exact literal source to locate, e.g. "deprecated_call(".
            before: Text that must immediately precede the match, e.g. "len(".
            after: Text that must immediately follow the match, e.g. ")".
            where: Required with mode insert: put text "before" or "after" the match,
                e.g. "after".
            match: Which matches to use: unique (default, exactly one), first, all (not for
                insert) or nth, e.g. "all".
            nth: Needed with match "nth", and only then: the 1-based occurrence, e.g. 2.
            allow_rename: Permit the edit to drop or rename qualnames in the region.
            dry_run: Preview gates and diff without writing: true or "diff" for a diff,
                "full" for more, e.g. "diff".
            base_sha: With a line-range id only: the sha from an earlier range read; the write
                relocates the matching lines or refuses if they changed, e.g. "1a2b3c4d".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The post-format write acknowledgement, gate results, edited range and
            content hash, or the preview when dry_run is set.

        Example:
            create {"path": "python/edit", "id": "main/src/precis/dispatch.py/boot", "mode": "find-replace", "find": "deprecated_call(", "text": "new_call(", "match": "all"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        allow_rename: bool | None = None,
        base_sha: str | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Delete a Python symbol or line range, never a whole file.

        The remaining source still goes through parse and ruff gates.

        Args:
            id: Symbol or line range to delete; a bare file id is refused,
                e.g. "main/src/precis/dispatch.py/Hub/deprecated".
            allow_rename: No effect: deletion already drops the addressed qualnames.
            base_sha: With a line-range id only: the sha from an earlier range read;
                relocation and refusal behave as on edit, e.g. "1a2b3c4d".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion acknowledgement with gate and formatting results.

        Example:
            destroy {"path": "python/delete", "id": "main/src/precis/dispatch.py/Hub/deprecated"}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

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
        """Link a Python symbol's anchor to another ref, or remove that link.

        Args:
            id: Canonical symbol address, qualname, or module::member form,
                e.g. "main/src/precis/dispatch.py/Hub/handler_for".
            mode: add makes the link, remove takes it away.
            target: The ref to link to, as kind:id or handle, e.g. "memory:me47".
            rel: The link relation, default "related-to", e.g. "derived-from".

        Returns:
            How many links were added and removed; adding validates the symbol in
            the live index before minting or reusing its anchor.

        Example:
            create {"path": "python/link", "id": "main/src/precis/dispatch.py/Hub/handler_for", "target": "memory:me47", "rel": "derived-from"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

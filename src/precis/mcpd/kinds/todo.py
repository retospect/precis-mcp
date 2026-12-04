"""precis.handlers.todo.TodoHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "todo"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Todo(Plugin):
    """Task items: status, priority, comments, links and the todo tree."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['comments', 'links', 'log', 'raw', 'scratch', 'titles', 'tree']
        view: str | None = None,
        q: str | None = None,
        comment: int | str | None = None,
        comments: int | str | None = None,
        last: int | None = None,
        wait: int | float | str | None = None,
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
        """Read one todo, a batch, or a todo list view.

        With no id this lists recent todos; q reads passages inside one todo.

        Args:
            id: One todo as a handle or number, or up to 50 in a list, e.g. "td122".
            view: Todo reads "comments", "body" (whole details), "scratch", "tree" or
                "release" (all need id); shared reads "links", "dependants", "log", "raw",
                "history", "diff", "retired", "meta", "tags" and "full", e.g. "comments".
            q: Words to find inside one todo's title, details and comments; needs
                one id, e.g. "reviewer feedback".
            comment: One comment number to read whole; alone it implies view "comments", e.g. 3.
            comments: How many newest comments, or a number window "A-B"; with one id
                only, e.g. "3-7".
            last: How many newest comments to read; same as comments with a count, e.g. 5.
            wait: Seconds to wait for one todo to reach a terminal status, at most
                the server's cap, e.g. 900.
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            rel: With view "links", only links of this relation, e.g. "blocked-by".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g. "out".
            since: With view "diff", the earlier content hash to diff from, e.g. "9f4c2a1".
            closed_since: Refused on a todo get (no closure list here); use search's closed_since, e.g. "2026-11-20".
            closed_until: Refused on a todo get (no closure list here); use search's closed_until, e.g. "2026-12-01".
            meta_key: With view "raw" on one todo, show only this meta field whole, e.g. "schedule".
            depth: With view "dependants", how many dependency steps to walk, e.g. 2.
            limit: With view "dependants" or a missing-link read, how many rows at most, e.g. 20.
            cursor: Where a paged dependant or missing-link walk continues, e.g. "<cursor from the answer>".
            reason: With view "links", "missing" lists links whose stated reason is absent, e.g. "missing".
            relation: In a missing-link read, only this relation, e.g. "cites".
            src_kind: In a missing-link read, only links starting at this kind, e.g. "memory".
            dst_kind: In a missing-link read, only links ending at this kind, e.g. "finding".
            include_structural: In a missing-link read, include structural relations normally hidden.
            count: In a missing-link read, return only the number of rows.
            space: In a missing-link read, only refs tagged with this SPACE value, e.g. "repo-dev".
            under: In a missing-link read, only refs in this ref's subtree, e.g. "me568215".
            endpoint: In a missing-link read, which link end kind and space filters apply to:
                "src", "dst" or "either", e.g. "src".
            tag_prefixes: On batch rows, which tag axes to show as chips, comma-separated, e.g. "thread,fix".
            event_id: With view "log" on one todo, the log event to read in full, e.g. 1204.
            payload_offset: With event_id, the character where the event payload read starts, e.g. 4000.
            max_bytes: On a batch read, the byte budget after which the answer pages, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the neighbourhood around one todo instead of its page, e.g. "fisheye+1hop".

        Returns:
            The todo card or requested view, with todo ids shown as td handles.

        Example:
            get {"path": "todo/get", "id": "td122"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=[] accepted=[] skills=['active', 'ask-user', 'asks', 'attention', 'blocked', 'coordinator', 'doable', 'doing', 'done', 'flat', 'index', 'projects', 'rescue', 'reto-queue', 'roots', 'strategic', 'waiting', 'work']
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        tags: list[str] | None = None,
        page_size: int | None = None,
        under: str | int | None = None,
        ids: list[str | int] | None = None,
        scope: str | int | None = None,
        status: str | None = None,
        link: str | None = None,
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
        args_scope: str | int | None = None,
        untriaged_only: bool | None = None,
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
        """Search todo titles or render a queue, tree or status view.

        With a view: index, flat, active, doing and done read q and tags; doable reads
        tags only; reto-queue reads q only; every other view refuses both.

        Args:
            view: Instead of a ranked search: "active", "doing", "done", "index", "flat"
                (flat lists), "doable", "roots", "projects", "strategic", "blocked",
                "waiting", "ask-user", "attention", "work", "asks", "reto-queue",
                "rescue", "coordinator" (queues and trees), "count", or "meta" and "tags"
                (meta-key and tag inventories), e.g. "active".
            q: Words to find; ordinary search ranks title matches, while flat views
                require every whitespace-separated term in the title; not with
                view "doable" or the tree views, e.g. "abstract draft".
            mode: Ranked search only: hybrid, lexical, semantic or verbatim (exact phrase).
            tags: Every tag must be present; prefix one with ! to exclude it; not with
                view "reto-queue" or the tree views, e.g. ["STATUS:open"].
            page_size: How many rows at most on one page, up to 100, e.g. 20.
            under: With view "doable", only leaves below this todo or memory programme root, e.g. "td777364".
            ids: Only these todos may appear in ordinary search or view "count", e.g. ["td123", 456].
            scope: One todo's subtree: narrows ordinary search, count, index or flat;
                with view "doable" it is the subtree root; refused with other views,
                e.g. "td777364".
            status: Only todos with this STATUS value, e.g. "open".
            link: Only todos linked to this ref, as a handle or kind:id, e.g. "gr123".
            page: Which page of results, counting from 1, e.g. 2.
            sort: "prio" or "recency" on a queryless browse; "prio" also works with q, e.g. "prio".
            group_by: With view "count", what to count by: state, meta.<key> or tag:<axis>, e.g. "state".
            agg: With view "count" and group_by, aggregate a meta number as avg, sum, min or max, e.g. "avg:meta.cost".
            since: On a queryless listing or count, only todos created at or after this time, e.g. "2026-11-01".
            until: On a queryless listing or count, only todos created before this time, e.g. "2026-12-01".
            closed_since: On a queryless listing or count, only todos closed after this time, e.g. "2026-11-20".
            closed_until: On a queryless listing or count, only todos closed before this time, e.g. "2026-12-01".
            exclude_ref_ids: Todos to leave out of the results, by number, e.g. [122, 123].
            semantic_exclude_ref_ids: Todos to leave out of the meaning-based search leg, by number, e.g. [122].
            include_ref_ids: Only these todo numbers may appear in the results, e.g. [122, 123].
            chunk_scope: Which text part to search where the kind supports it, e.g. "title".
            include_speculative: Also search text marked speculative, normally left out.
            id_min: Only todos whose number is at least this, e.g. 1000.
            id_max: Only todos whose number is at most this, e.g. 2000.
            project: Not a todo filter; the handler accepts the shared argument but refuses it here, e.g. "precis-v2".
            tag_prefixes: Which tag axes to show as chips on each row, comma-separated, e.g. "thread,fix".
            offset: Where a cohort-style listing continues; not valid on ordinary todo search, e.g. 0.
            comments: How many comments a cohort export includes; not valid on ordinary todo search, e.g. 5.
            args_scope: The nested-args spelling of scope; use scope normally, e.g. "td777364".
            untriaged_only: With view "reto-queue", only rows the triage pass has not handled.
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
            Ranked matches or the requested listing, with todo ids as td handles.

        Example:
            search {"q": "abstract draft", "t": "todo"}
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
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        auto_refresh_days: int | None = None,
        parent_id: int | str | None = None,
        prio: int | None = None,
        meta: dict[str, Any] | None = None,
        body: str | None = None,
        manual: bool | None = None,
        executor: str | None = None,
        job_type: str | None = None,
        params: dict[str, Any] | None = None,
        template: str | None = None,
        gripe_id: int | str | None = None,
        section: str | None = None,
        board: str | None = None,
        lane: str | None = None,
        iterations: int | None = None,
        after: str | None = None,
        context: str | None = None,
        repo: str | None = None,
        slices: str | list[Any] | None = None,
        glue: str | list[Any] | None = None,
        bump: str | None = None,
        pr: int | str | None = None,
        title: str | None = None,
        summary: str | None = None,
        vendor: str | None = None,
        head: str | None = None,
        idem_key: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a todo, mint a plan subtree, or append a comment to one.

        On an existing id only text, tags and untags are accepted; text is a comment.
        Mode "plan" takes template and its own arguments, and refuses text, tags, link, meta, body and prio.

        Args:
            id: Existing todo to comment on; a list of ask todos receives the same answer, e.g. "td122".
            mode: Omit it for a plain todo or comment; "plan" mints a template subtree, e.g. "plan".
            text: The todo title on create, or the comment on an existing todo, e.g. "Review section 3.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Tags to add on create or to change with a comment, e.g. ["STATUS:done"].
            untags: Tags to remove in the same comment call, e.g. ["waiting-for:reto"].
            link: Ref to link a newly created todo to, as a handle or kind:id, e.g. "me731878".
            unlink: Not valid on a todo create or comment; use link with mode "remove", e.g. "me731878".
            rel: Relation for link on create, e.g. "plan-of".
            auto_refresh_days: Days after which the todo is due for a fresh look, e.g. 30.
            parent_id: Parent todo for a new child; a list or batch form is not accepted, e.g. 777364.
            prio: Priority from 1 (hottest) to 10 (coldest), default 5, e.g. 3.
            meta: Extra structured fields on create, such as schedule or workspace, e.g. {"schedule": {"at": "2026-12-10T09:00:00Z"}}.
            body: Optional details body below the title, e.g. "Compare the rate constants in Table 2.".
            manual: On a parented create, suppress the default auto-run tier stamp.
            executor: Executor name stored in meta for dispatching this todo, e.g. "claude".
            job_type: Job type stored in meta for dispatching this todo, e.g. "run_slice".
            params: Executor job parameters stored in meta, e.g. {"branch": "main"}.
            template: With mode "plan", required: "gripe-fix", "gripe-fix-direct", "spec-build",
                "hand-land", "slice-tree", "release-pass", "pr-intake", "pcb-pipeline",
                "route-loop" or "repo-batch", e.g. "gripe-fix".
            gripe_id: With template "gripe-fix" or "gripe-fix-direct", the gripe number, e.g. 123.
            section: With template "spec-build" or "slice-tree", the spec section address, e.g. "me731878".
            board: With template "pcb-pipeline", the board identifier, e.g. "controller".
            lane: Optional, with template "gripe-fix", "gripe-fix-direct" or "spec-build"; pins the build lane, e.g. "build".
            iterations: With template "route-loop", how many iterations to plan, e.g. 3.
            after: With template "route-loop", the dependency or start constraint, e.g. "placement".
            context: With template "route-loop", extra context for the loop, e.g. "use the existing board".
            repo: With template "repo-batch", the repository the slices belong to, e.g. "precis-mcp".
            slices: With template "repo-batch", the existing slice todos to adopt, e.g. ["td122", "td123"].
            glue: With template "repo-batch", the glue work items between slices, e.g. ["integration test"].
            bump: With template "repo-batch", the bump instruction or version target, e.g. "patch".
            pr: With template "pr-intake", the pull request number, e.g. 73.
            title: Outside mode "plan" and without text, becomes the todo title; with template
                "hand-land", the squash subject, e.g. "Fix the gate".
            summary: With template "hand-land", the reviewer's brief, e.g. "Reviewed diff and gate output.".
            vendor: With template "hand-land", the builder lane, e.g. "devin".
            head: With template "hand-land", the pushed commit to pin, e.g. "9f4c2a1".
            idem_key: Caller key whose retry returns the first create or comment instead of duplicating it, e.g. "review-section-3".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The new td id and status, the plan root and tree, or the comment receipt.

        Example:
            create {"path": "todo/put", "text": "Review section 3 of the paper.", "prio": 3}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["replace", "find-replace", "insert", "delete", "gate", "trust"]
        | None = None,
        text: str | dict[str, str] | None = None,
        body: str | None = None,
        meta: dict[str, Any] | None = None,
        dry_run: bool | str | None = None,
        find: str | None = None,
        before: str | None = None,
        after: str | None = None,
        where: str | None = None,
        match: str | None = None,
        nth: int | None = None,
        sha: str | None = None,
        landed_by: str | int | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Rewrite a todo title or details body, or fill a pending gate sha.

        Mode replace is the default; find-replace, insert and delete edit only the details body.

        Args:
            id: One todo, or a list to apply the same edit to each, e.g. "td122".
            mode: "replace" rewrites title/body/meta; "find-replace" replaces matched body text;
                "insert" adds at a match; "delete" removes a matched span; "gate" fills a sha gate. "trust" records a trust act (see trust) instead of an edit.
            text: New title under replace, or replacement/inserted text for a body edit
                (not with mode "delete"), e.g. "Review the kinetics.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            body: Replacement for the whole details body under mode "replace"; "" clears it, e.g. "Compare Table 2.".
            meta: Under replace (alone it needs no text): only llm_tier set to null (parks
                auto-run), params (a dict, or null to clear), ask, and plan node keys
                op, gate, loop, generate, auto_close; any other key is refused,
                e.g. {"llm_tier": None}.
            dry_run: Preview without writing: true gives a diff, "diff" the same, "full" the result, e.g. "full".
            find: Exact literal body text to locate for find-replace, insert or delete, e.g. "old wording".
            before: Bytes that must immediately precede the match, e.g. "## Plan\\n".
            after: Bytes that must immediately follow the match, e.g. "\\n\\n## Notes".
            where: With mode "insert", put text "before" or "after" the match, e.g. "after".
            match: Which matches to use: "unique", "first", "all" or "nth", e.g. "unique".
            nth: With match "nth", which occurrence counting from 1, e.g. 2.
            sha: With mode "gate" (required there), the 7-40 character hex commit to fill into a pending sha gate, e.g. "9f4c2a1".
            landed_by: With mode "gate", the build todo that landed the commit, e.g. "td122".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            An edit receipt, or a diff/preview when dry_run is set.

        Example:
            create {"path": "todo/edit", "id": "td122", "mode": "replace", "text": "Review the kinetics."}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        reason: str | None = None,
        dry_run: bool | None = None,
        comment: int | str | None = None,
        restore: bool | str | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-delete a todo subtree, or hide or restore one comment.

        With comment set, the todo itself is not deleted.

        Args:
            id: The todo to delete or the owner of the comment, e.g. "td122".
            reason: Why the todo is deleted, kept in the audit log; unused when comment is set, e.g. "duplicate of td121".
            dry_run: Say what would be deleted or hidden and write nothing.
            comment: Comment number to hide; with restore, the number to restore, e.g. 2.
            restore: Needs comment: restore that hidden comment instead of hiding it; true, "true", "yes" or "1" count, e.g. "true".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion or comment-hide receipt, naming descendants when they go too.

        Example:
            destroy {"path": "todo/delete", "id": "td122", "reason": "duplicate of td121"}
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
        prio: int | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> str:
        """Add or remove tags, priority, or allowed meta fields on todos.

        STATUS is single-value: adding a new STATUS replaces the old one.

        Args:
            id: One todo or up to 50 in a list, e.g. "td122".
            add: Tags to add, e.g. ["STATUS:doing"].
            remove: Tags to remove; removing a PRIO tag clears priority to the default, e.g. ["STATUS:paused"].
            prio: Priority from 1 (hottest) to 10 (coldest), e.g. 1.
            meta: Meta fields to merge; only schedule, llm_tier (null parks auto-run), llm_select,
                budget_usd, rung, fix, tier, rotation_root and worker_mintable are accepted,
                e.g. {"llm_tier": "sonnet"}.
            reason: Why the change is made, kept with the change, e.g. "owner asked to expedite".

        Returns:
            The tag or state-change receipt for the todo or batch.

        Example:
            create {"path": "todo/tag", "id": "td122", "add": ["STATUS:doing"]}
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
        note: str | None = None,
    ) -> str:
        """Link todos to other refs, remove links, or move a todo in the tree.

        Use rel "blocked-by" for a dependency; rel "parent" reparents instead of storing an edge.

        Args:
            id: One todo, or a list for the same stored edge on each, e.g. "td141".
            mode: "add" creates the edge or move; "remove" deletes it or detaches a parent.
            target: What to link to, as a handle or kind:id; required when adding, e.g. "todo:158".
            rel: The relation, default "related-to", e.g. "blocked-by"; "parent" moves one todo under target (no
                list, meta or reason; remove detaches it to a root).
            meta: Extra fields to store on the edge, not valid on a parent move or batch, e.g. {"certainty": "high"}.
            reason: Why the edge exists, stored on it, e.g. "implementation waits for review".
            note: Alternate spelling of reason; pass only one of note and reason, e.g. "implementation waits for review".

        Returns:
            The link, unlink, reparent or detach receipt.

        Example:
            create {"path": "todo/link", "id": "td141", "target": "todo:158", "rel": "blocked-by"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

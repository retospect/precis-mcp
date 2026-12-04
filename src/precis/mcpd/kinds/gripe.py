"""precis.handlers.gripe.GripeHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "gripe"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Gripe(Plugin):
    """Bug and friction reports: filing, triage status, comments and the fix loop."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['body', 'comments', 'flow', 'full', 'raw', 'summary']
        view: str | None = None,
        q: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        sort: str | None = None,
        comment: int | str | None = None,
        comments: int | str | None = None,
        queue: str | None = None,
        host: str | None = None,
        batch: str | None = None,
        trace: str | None = None,
        closed_since: str | None = None,
        closed_until: str | None = None,
        tag_prefixes: str | None = None,
        block_offset: int | str | None = None,
        offset: int | str | None = None,
        max_bytes: int | str | None = None,
        of_kind: str | None = None,
        rel: str | None = None,
        direction: str | None = None,
        since: str | int | None = None,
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
        event_id: int | str | None = None,
        payload_offset: int | str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one gripe, a batch of gripes, or a cohort list view.

        The cohort lists are id spellings such as "/open"; q finds passages inside one gripe.

        Args:
            id: One gripe as a handle or number, up to 50 in a list, or a list path:
                "/open", "/wontfix", "/done", "/parked", "/held", "/holds", "/queue",
                "/batch", "/stats", "/match" or "/recent", e.g. "gr514477".
            view: Gripe reads include "body", "summary", "comments", "full" and "fix";
                shared reads include "links", "dependants", "log", "raw", "meta",
                "tags", "history", "diff" and "retired", e.g. "comments".
            q: Words to find inside one gripe's body and comments; not a corpus search, e.g. "hyphen".
            page: Which page of a paged list ("/open", "/wontfix", "/parked", "/done",
                "/held" or "/holds"), counting from 1, e.g. 2.
            page_size: Rows per page on a paged cohort listing, up to 100, e.g. 20.
            sort: Order of the "/open" and "/wontfix" listings: "drain", "prio", "oldest",
                "newest", "size", "source" or "status" ("recency" still reads), e.g. "prio".
            comment: One comment number to read whole inside view "comments" or "full", e.g. 3.
            comments: The newest K comments or a window "A-B" inside view "comments" or
                "full"; "rulings" keeps only ruling comments on a batch view "full"
                read, e.g. "3-7".
            queue: With id "/queue" or "/batch", only gripes in this fix-loop queue:
                "unbriefed", "queued", "in-build", "in-review", "fix-round", "landing"
                or "awaiting-deploy", e.g. "in-build".
            host: With id "/queue", only gripes whose builder works on this host, e.g. "alpha".
            batch: With id "/batch" or "/queue", only gripes carrying this wave slug, e.g. "tables-s2".
            trace: With id "/match", the stack trace to rank open gripes against, e.g. "File \"src/app.py\", line 12".
            closed_since: With id "/done", only gripes closed after this time, e.g. "2026-11-20".
            closed_until: With id "/done", only gripes closed before this time, e.g. "2026-12-01".
            tag_prefixes: On batch rows, which tag axes to show as chips, comma-separated, e.g. "thread,fix".
            block_offset: Continues one oversized gripe export block; copy the value
                from the truncation note, e.g. 4096.
            offset: With id "/holds", the exact row the stale-hold walk resumes at, e.g. 40.
            max_bytes: On a batch read, the byte budget after which the answer pages, e.g. 65536.
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            rel: With view "links", only links of this relation, e.g. "supersedes".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g. "out".
            since: With view "diff", the earlier content hash to diff from, e.g. "9f4c2a1".
            meta_key: With view "raw" on one gripe, show only this meta field whole, e.g. "filed_by".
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
            event_id: With view "log" on one gripe, the log event to read in full, e.g. 1204.
            payload_offset: With event_id, the character where the event payload read starts, e.g. 4000.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the neighbourhood around one gripe instead of its page, e.g. "fisheye+1hop".

        Returns:
            The gripe card or requested view, with gripe ids shown as gr handles.

        Example:
            get {"path": "gripe/get", "id": "gr514477"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=[] accepted=[] skills=['count', 'flow', 'ids', 'list', 'tags']
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        page_size: int | None = None,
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
        """Search gripe bodies and comments, or render a cohort listing or export.

        A q search covers the live open-status cohort by default; status "*" searches everything.

        Args:
            view: Listings include "count", "ids", "list", "tags" and "meta" (the meta-key
                inventory); a queryless cohort export takes "full" or "body", e.g. "ids".
            q: Words to find; the body and every comment are searched, e.g. "near-match suggestions".
            mode: The ranked-search matching mode.
            status: One STATUS value; "open" means the whole live cohort, not the literal
                tag, and "*" means every status, e.g. "triaged".
            tags: Every tag must be present; prefix one with ! to exclude it, e.g. ["STATUS:open"].
            link: Only gripes linked to this ref, as a handle or kind:id, e.g. "td122".
            page_size: How many rows at most on one page, up to 100, e.g. 20.
            page: Which page of results, counting from 1, e.g. 2.
            sort: The queue order of a queryless browse: "drain" (the default), "prio",
                "oldest", "newest", "size", "source" or "status"; with q only "prio", e.g. "oldest".
            group_by: With view "count", what to count by: state, meta.<key> or tag:<axis>, e.g. "state".
            agg: With view "count" and group_by, aggregate a meta number as avg, sum, min or max, e.g. "avg:meta.cost".
            since: On a queryless listing or count, only gripes created at or after this time;
                refused on a cohort export, which takes closed_since, e.g. "2026-11-01".
            until: On a queryless listing or count, only gripes created before this time;
                refused on a cohort export, e.g. "2026-12-01".
            closed_since: On a queryless listing or count, only gripes closed after this time, e.g. "2026-11-20".
            closed_until: On a queryless listing or count, only gripes closed before this time, e.g. "2026-12-01".
            exclude_ref_ids: Gripes to leave out of the results, by number, e.g. [42, 43].
            semantic_exclude_ref_ids: Gripes to leave out of the meaning-based search leg, by number, e.g. [42].
            include_ref_ids: Only these gripe numbers may appear in the results, e.g. [42, 43].
            chunk_scope: Has no effect on gripes; omit it, e.g. "body".
            include_speculative: Also search text marked speculative, normally left out.
            id_min: Only gripes whose number is at least this, e.g. 514000.
            id_max: Only gripes whose number is at most this, e.g. 515000.
            project: Only gripes against this project; its default value also reaches
                filings that carry no project tag, e.g. "autocatpath".
            tag_prefixes: Which tag axes to show as chips on each row, comma-separated, e.g. "thread,fix".
            offset: Where a queryless cohort export continues; the page's next line gives it, e.g. 7.
            comments: How many comments a queryless cohort export includes per gripe, e.g. 5.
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
            Ranked matches or the requested listing, with gripe ids as gr handles.

        Example:
            search {"q": "near-match suggestions", "t": "gripe"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["create", "comment"] | None = None,
        text: str | dict[str, str] | None = None,
        body: str | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        prio: int | None = None,
        new: bool | None = None,
        observation: bool | None = None,
        project: str | None = None,
        until: dict[str, Any] | str | None = None,
        stage: str | None = None,
        idem_key: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """File a new gripe, or append a comment to an existing one.

        An id picks the comment branch; a comment can carry tag and link edits. To close a gripe,
        put text starting "resolved:" with a terminal STATUS in tags.

        Args:
            id: Existing gripe to comment on, as a handle or number; omit it to file
                a new gripe, e.g. "gr42".
            mode: Redundant confirmation only — "create" pairs with no id, "comment"
                with an id; never required.
            text: The filing's first line on a create, or the comment text on an
                existing gripe; with id, tags or link alone need no text, e.g. "only triggers when the slug has a hyphen". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            body: Details below the first line on a filing, joined after a blank line;
                alone it is the whole prose, e.g. "Expected: near-match options. Actual: none.".
            title: On a filing, sugar for prepending a first line the text does not
                already lead with, e.g. "paper lookup hides near matches".
            tags: Tags of a new filing, or tag changes landing with a comment, e.g. ["dogfood", "topic:paper"].
            untags: Tags to take off in the same call as a comment; needs id, e.g. ["reto:ask"].
            link: Ref to link the gripe to, on a filing or with a comment, as a
                handle or kind:id, e.g. "gripe:38".
            unlink: Ref whose link the same call removes; needs id, as a handle or kind:id, e.g. "gripe:38".
            rel: Relation for link or unlink, e.g. "superseded-by".
            prio: Priority from 1 (hottest) to 10 (coldest) on a filing; refused on
                a comment — change it with tag instead, e.g. 3.
            new: On a filing, bypass the theme merge so a repeat sighting files its
                own gripe instead of a +1 comment on the keeper.
            observation: On a filing, file the gripe already closed as an observation.
            project: Which project a filing is against, written as its project tag;
                omit it for the default, e.g. "autocatpath".
            until: Needs tags ["STATUS:parked"]: the wake condition, a dict with type
                and value, or a shorthand — a ref handle, a hex sha, an ISO date or
                free text, e.g. "td456".
            stage: On a comment with text, mark it as a pipeline-stage ledger entry and rebuild
                the summary: a lowercase slug of up to 32 letters, digits, ".", "_" or "-", e.g. "triage".
            idem_key: Caller key whose retry returns the first filing or comment
                instead of duplicating it, e.g. "outage-2026-11-13:2".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            On a filing the new gr id and status, or the keeper id when the filing
            merged as a +1 comment; on a comment the comment receipt.

        Example:
            create {"path": "gripe/put", "text": "paper lookup hides near matches", "body": "Expected: NotFound with near-match options. Actual: no options."}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["replace", "fix", "summary", "trust"] | None = None,
        title: str | None = None,
        text: str | None = None,
        body: str | None = None,
        dry_run: bool | str | None = None,
        find: str | None = None,
        where: str | None = None,
        before: str | None = None,
        after: str | None = None,
        match: str | None = None,
        nth: int | str | None = None,
        batch: str | None = None,
        host: str | None = None,
        session: str | None = None,
        tree: str | None = None,
        brief: str | None = None,
        handoff: str | None = None,
        review: str | None = None,
        findings: str | None = None,
        landed: str | None = None,
        summary: str | None = None,
        through: int | str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Rewrite a gripe's title, record fix-loop state, or write its vetted summary.

        The body and the comment timeline are append-only: add context with a put
        comment instead; text, body and the find keys are refused.

        Args:
            id: One gripe, or a list to apply the same title edit to each, e.g. "gr42".
            mode: Omit it (or "replace") to rewrite the title; "fix" records fix-loop state
                from batch to landed; "summary" writes summary; "trust" records a trust act
                (see trust) instead of an edit.
            title: The new title, one line; whitespace is folded, e.g. "paper lookup hides near matches".
            text: Refused on a gripe — the body is append-only; put appends a comment, e.g. "ignored".
            body: Refused on a gripe, same as text, e.g. "ignored".
            dry_run: Say what the title change would do and write nothing, e.g. "true".
            find: Refused with the append-comment idiom named; no body text is replaced, e.g. "old wording".
            where: Refused with the append-comment idiom named, e.g. "after".
            before: Refused with the append-comment idiom named, e.g. "ignored".
            after: Refused with the append-comment idiom named, e.g. "ignored".
            match: Refused with the append-comment idiom named, e.g. "unique".
            nth: Refused with the append-comment idiom named, e.g. 2.
            batch: With mode "fix", the batch the gripe is in (replaces the batch tag), e.g. "tables-s2".
            host: With mode "fix", the fleet host working it; "" clears, e.g. "node-a".
            session: With mode "fix", the builder session as vendor:window, e.g. "claude:claude-tables-s2".
            tree: With mode "fix", the worktree the builder works in; "" clears, e.g. "tables-s2".
            brief: With mode "fix", the brief that assigns the work, e.g. "Fix the empty-title refusal.".
            handoff: With mode "fix", where the builder stopped, e.g. "Done; tests green on the branch.".
            review: With mode "fix", the review verdict: "land" or "fix", e.g. "land".
            findings: With mode "fix" and review, what the review checked, e.g. "diff read, tests run".
            landed: With mode "fix", the landed commit sha; "" clears, e.g. "2a47684fe".
            summary: With mode "summary", the vetted summary text; "" clears it, e.g. "Paper lookup hides near matches.".
            through: With mode "summary", the last comment number it covers, e.g. 4.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of gr12".
            trust: With mode "trust", the act: confidence, reason and expected_sha, e.g. {"confidence": "considered", "reason": "checked"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The title-change receipt, the fix-state or summary receipt, or a dry-run preview.

        Example:
            create {"path": "gripe/edit", "id": "gr42", "title": "paper lookup hides near matches"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        dry_run: bool | None = None,
        reason: str | None = None,
        comment: int | str | None = None,
        restore: bool | str | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-delete a gripe, or hide or restore one comment.

        With comment set the gripe itself is kept; deleting is for duplicates, spam and misfilings.

        Args:
            id: The gripe to delete or the owner of the comment, e.g. "gr42".
            dry_run: Say what would be deleted or hidden and write nothing.
            reason: Why the gripe is deleted, kept in the audit log; not used with comment, e.g. "duplicate of gr38".
            comment: Comment number to hide instead of deleting the gripe, e.g. 3.
            restore: With comment, bring the hidden comment back; true, "true", "yes" or "1" count, e.g. "true".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion receipt — a soft-deleted gripe still reads as a tombstone —
            or the comment-hide or restore receipt.

        Example:
            destroy {"path": "gripe/delete", "id": "gr42", "reason": "duplicate of gr38"}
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
        reason: str | None = None,
        meta: dict[str, Any] | None = None,
        until: dict[str, Any] | str | None = None,
    ) -> str:
        """Add or remove tags, set the priority, or park a gripe with a wake condition.

        A STATUS add displaces the old value; a closing status needs a newest comment starting resolved:.

        Args:
            id: One gripe, or a list to apply the same edit to each in one transaction, e.g. "gr42".
            add: Tags to add; a near-miss STATUS or PRIO spelling reads as canonical
                and says so, e.g. ["STATUS:triaged"].
            remove: Tags to remove; a bare PRIO tag clears the priority column, and a
                STATUS remove without a replacement refuses, e.g. ["reto:ask"].
            prio: Priority from 1 (hottest) to 10 (coldest); wins over a PRIO tag in add, e.g. 3.
            reason: Why the change is made; a hold tag refuses without one naming
                the why, the holder and a review date, e.g. "held by reto, freeze on, review by 2026-12-01".
            meta: Only {"until": <condition>} is accepted — the STATUS:parked wake
                condition, e.g. {"until": {"type": "ref_done", "value": "gr38"}}.
            until: The STATUS:parked wake condition, which parking needs and no other
                add accepts: a dict with type and value, or a shorthand — a ref
                handle, a hex sha, an ISO date or free text, e.g. "2026-12-01".

        Returns:
            The tag-edit receipt, naming any canonicalised spellings.

        Example:
            create {"path": "gripe/tag", "id": "gr42", "add": ["STATUS:triaged"]}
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
    ) -> str:
        """Link a gripe to another thing, or remove that link.

        Links are how supersession and relations become visible; a prose pointer in a comment is not.

        Args:
            id: One gripe, or a list to apply the same link edit to each, e.g. "gr42".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: What to link to, as a handle or kind:id, e.g. "gripe:38".
            rel: The relation; on a remove, only this target-relation pair goes, e.g. "supersedes".
            meta: Extra fields kept with the link, as a JSON object, e.g. {"note": "same root cause"}.
            reason: Why the link is made, kept with it so a later reader can see it, e.g. "duplicate of gr38".

        Returns:
            How many links were added and removed.

        Example:
            create {"path": "gripe/link", "id": "gr42", "target": "gripe:38", "rel": "supersedes"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

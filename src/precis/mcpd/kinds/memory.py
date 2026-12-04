"""precis.handlers.memory.MemoryHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "memory"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Memory(Plugin):
    """Notes with a hook line, tags and links: recall, rulings, sections and processing."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['argument', 'body', 'considerations', 'dependants', 'environment', 'links', 'log', 'meta', 'processing', 'smells', 'toc', 'trust']
        view: str | None = None,
        q: str | None = None,
        since: str | int | None = None,
        offset: int | str | None = None,
        depth: int | str | None = None,
        limit: int | str | None = None,
        event_id: int | str | None = None,
        payload_offset: int | str | None = None,
        hops: int | str | None = None,
        mermaid: bool | str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        direction: str | None = None,
        audit: int | str | None = None,
        page: int | str | None = None,
        page_size: int | str | None = None,
        days: int | str | None = None,
        hours: int | str | None = None,
        max_bytes: int | str | None = None,
        closed_since: str | None = None,
        closed_until: str | None = None,
        meta_key: str | None = None,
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
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one memory, a batch, a section, or a memory graph view.

        q on one id finds passages inside it; slash ids name memory list views.

        Args:
            id: One memory as a handle or number, up to 50 in a list, a section
                selector such as me73~body, or a list path: "/recent", "/sticky",
                "/toc", "/threads" or "/review", e.g. "me73".
            view: Memory reads include "body", "processing", "grounding", "trust",
                "environment", "members", "toc", "argument", "considerations" and
                "smells"; shared reads include "links", "dependants", "log", "raw",
                "history", "diff", "retired", "meta", "tags" and "full". Processing,
                environment and grounding need one id, e.g. "processing".
            q: Words to find inside one memory or section; not a corpus search, e.g. "cooling loop".
            since: With view "diff", the earlier content hash to diff from, e.g. "9f4c2a1".
            offset: The continuation point for view "members", "toc", "log" or
                "considerations", or the character offset of a ~body read, e.g. 20.
            depth: With view "members", "toc" or "dependants", how many part-of or
                dependency steps to walk, e.g. 2.
            limit: With view "log", "considerations" or "dependants", how many rows at most, e.g. 10.
            event_id: With view "log" on one memory, the log event to read in full, e.g. 123.
            payload_offset: With event_id, the character where that event payload read starts, e.g. 4000.
            hops: With view "environment", how many link steps to walk, 1 to 4, default 2, e.g. 2.
            mermaid: With view "environment", append a bounded mermaid sketch; true,
                "true" and "1" count, e.g. "true".
            rel: With view "links", only links of this relation, e.g. "part-of".
            of_kind: With view "links", only links to refs of this kind, e.g. "todo".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g. "out".
            audit: With view "grounding", the prior audit judgment to render instead
                of the latest, e.g. 12.
            page: Which page of the kind TOC, counting from 1, e.g. 2.
            page_size: Rows on a paged members, TOC, log or considerations view;
                for log and considerations it aliases limit, e.g. 20.
            days: With id "/threads", how many days back the roster reaches, e.g. 14.
            hours: With id "/review", the processing-stall floor in hours, e.g. 6.
            max_bytes: On a batch read, the byte budget after which the answer pages, e.g. 65536.
            closed_since: Refused on memory, which has no closing; omit it, e.g. "2026-11-20".
            closed_until: Refused on memory, which has no closing; omit it, e.g. "2026-12-01".
            meta_key: With view "raw" on one memory, show only this meta field whole, e.g. "hook".
            cursor: Where a paged dependant or missing-link walk continues, e.g. "<cursor from the answer>".
            reason: With view "links" or id "/links", "missing" lists links whose
                stated reason is absent, e.g. "missing".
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
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the neighbourhood around one memory instead of its page, e.g. "fisheye+1hop".

        Returns:
            The memory card or requested view, with memory ids shown as me handles.

        Example:
            get {"path": "memory/get", "id": "me73"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=[] accepted=[] skills=['count', 'index', 'plan', 'reads', 'rulings', 'shape', 'smells', 'toc']
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        tags: list[str] | None = None,
        page_size: int | None = None,
        page: int | None = None,
        group_by: str | list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        scope: str | None = None,
        under: str | int | None = None,
        depth: int | str | None = None,
        status: str | None = None,
        sort: str | None = None,
        space: str | None = None,
        min_chars: int | None = None,
        min_reads: int | None = None,
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        detector: str | None = None,
        members: bool | str | None = None,
        include_speculative: bool | None = None,
        link: str | None = None,
        agg: str | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        closed_since: str | datetime | None = None,
        closed_until: str | datetime | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        chunk_scope: str | None = None,
        project: str | None = None,
        tag_prefixes: str | None = None,
        offset: int | str | None = None,
        comments: int | str | None = None,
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
        batch: list[dict[str, Any]] | None = None,
    ) -> str:
        """Search memories, list the recall index, or read memory aggregate views.

        Ordinary search reads title, hook and body; view "index" is the recall shape.

        Args:
            view: "index" for recall bullets, "count" for counts, "toc" for the
                tagged forest, or the aggregate views "reads", "rulings", "smells"
                and "shape", e.g. "index".
            q: Words to look for in memory title, hook and body; omit it on the
                inventory views, e.g. "heat transfer".
            mode: Search matching mode: hybrid, lexical, semantic or verbatim.
            tags: Tag filters every result must satisfy, each a plain tag or AXIS:value, e.g. ["SPACE:repo-dev"].
            page_size: How many results at most on one page, up to 100, e.g. 20.
            page: Which page of a queryless index, reads or TOC listing, counting from 1, e.g. 2.
            group_by: With view "count", what to count by: state, meta.<key> or tag:<axis>, comma-separated, e.g. "tag:section".
            exclude_ref_ids: Memories to leave out of the results, by number, e.g. [73, 74].
            include_ref_ids: Only these memory numbers may appear in the results, e.g. [73, 74].
            scope: "title" or "body" restricts where q matches; a memory handle or
                slug restricts the search to that subtree, e.g. "title".
            under: Only memories in the subtree below this ref, the root included, e.g. "me568215".
            depth: With under or a memory-handle scope, how many part-of steps to include, e.g. 1.
            status: With view "rulings", which ruling status to list; "*" includes
                absorbed and archived rulings, e.g. "*".
            sort: With view "reads", rank by "reads", "size" or "score", e.g. "reads".
            space: With view "reads", only this SPACE value, or "untagged" for no
                active SPACE tag, e.g. "repo-dev".
            min_chars: With view "reads", only memories with at least this many body characters, e.g. 4000.
            min_reads: With view "reads", only memories read at least this many times, e.g. 10.
            id_min: Only memories whose number is at least this, e.g. 741000.
            id_max: Only memories whose number is at most this, e.g. 741999.
            detector: With view "smells", keep rows for only this detector, e.g. "anchor_rot".
            members: With view "smells", add the member handles behind each rollup row, e.g. "true".
            include_speculative: Also search text marked speculative, normally left out.
            link: Only memories linked to this target, as a handle or kind:id, e.g. "pa5".
            agg: With view "count" and group_by, aggregate a meta number as avg, sum, min or max, e.g. "avg:meta.cost".
            since: On a queryless listing or count, only memories created at or after this time, e.g. "2026-11-01".
            until: On a queryless listing or count, only memories created before this time, e.g. "2026-12-01".
            closed_since: Memories have no closing status, so omit it, e.g. "2026-11-20".
            closed_until: Memories have no closing status, so omit it, e.g. "2026-12-01".
            semantic_exclude_ref_ids: Memory numbers to leave out of the meaning-based
                search leg; memory also hides out-of-force rulings itself, e.g. [73].
            chunk_scope: Use scope instead of this on memory, e.g. "title".
            project: Not a memory filter; the shared handler refuses it here, e.g. "precis-v2".
            tag_prefixes: Which tag axes to show as chips on each row, comma-separated, e.g. "thread,fix".
            offset: Shared cohort continuation argument; not valid on ordinary memory search, e.g. 0.
            comments: Shared cohort comment count; not valid on ordinary memory search, e.g. 5.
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
            batch: One to eight labelled searches in a single call, each an object with a unique "key" and a "q" and optionally its own scope, page_size (up to 10), mode, view, tags, under or depth; leave q out of the outer call, e.g. [{"key": "jane", "q": "Jane"}, {"key": "bill", "q": "Bill"}].

        Returns:
            Ranked matches, recall bullets, or the requested aggregate, with ids as me handles; with batch, one result per key.

        Example:
            search {"q": "heat transfer", "t": "memory", "view": "index"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["process"] | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        auto_refresh_days: int | None = None,
        rule: str | None = None,
        warrant: str | None = None,
        meta: dict[str, Any] | None = None,
        dry_run: bool | str | None = None,
        stages: list[str] | None = None,
        action: str | None = None,
        wait_s: float | None = None,
        scratch_for: str | None = None,
        idem_key: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a memory, or schedule processing for one with mode "process".

        A create needs text; an id without mode only attaches a link. With mode "process" give
        only id, stages, action and wait_s.

        Args:
            id: With mode "process", the one memory to process; otherwise an existing
                memory to link from, which needs link and refuses text, title, rule,
                warrant and meta, e.g. "me73".
            mode: Omit it to create; "process" queues or inspects embedding work for id.
            text: The body prose of a new memory, required on create, e.g. "Wang2020 chunk 38 has the cleanest Z-scheme diagram.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: The short claim-shaped header; omitted, the first body line supplies it, e.g. "Wang2020 has the cleanest Z-scheme diagram".
            tags: Tags to put on at create, or to add alongside an existing-memory link;
                STALE and DREAM tags and unregistered section tags are refused, e.g. ["topic:noxrr"].
            untags: Not valid on memory put; use tag with remove instead, e.g. ["confidence-moderate"].
            link: A ref to link the new memory to, or the target to attach from an
                existing id, as a handle or kind:id, e.g. "pc38".
            unlink: Not valid on memory put; use link with mode "remove" instead, e.g. "me74".
            rel: Relation for link; omitted, the create/link edge is "related-to", e.g. "derived-from".
            auto_refresh_days: Days after which the memory is due for a fresh look, e.g. 30.
            rule: On a kind:inference memory, the reasoning-step operator label, e.g. "modus-ponens".
            warrant: On a kind:inference memory, free-text justification for the step, e.g. "Both premises are established above.".
            meta: Memory fields: hook (one line), type (user, feedback, project or reference),
                expires (e.g. "7d") and order (a number); with link, the keys why, evidence,
                model, prompt_version and run_id go on the new edge, e.g. {"hook": "Z-scheme diagram source"}.
            dry_run: Preview a create without writing, with the nearest existing memories;
                not with id; true, "diff" or "full", e.g. "full".
            stages: With mode "process", which processing stages to request, e.g. ["embeddings"].
            action: With mode "process", what to do with matching work: "promote",
                "retry" or "recompute", e.g. "promote".
            wait_s: With mode "process", seconds to wait for the work, 0 to 10, e.g. 5.
            scratch_for: Owning todo for a throwaway scratch memory; stamps SPACE:scratch
                and the matching scratch-for tag, e.g. "td122".
            idem_key: Caller key whose retry returns the first memory instead of minting a copy, e.g. "z-scheme-note:1".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The new me id and write acknowledgment, or the processing job receipt.

        Example:
            create {"path": "memory/put", "text": "Wang2020 chunk 38 has the cleanest Z-scheme diagram.", "title": "Wang2020 has the cleanest Z-scheme diagram"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal[
            "replace", "find-replace", "insert", "append", "delete", "audit", "trust"
        ]
        | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        rule: str | None = None,
        warrant: str | None = None,
        meta: dict[str, Any] | None = None,
        hook: str | None = None,
        find: str | None = None,
        before: str | None = None,
        after: str | None = None,
        where: str | None = None,
        match: str | None = None,
        nth: int | None = None,
        replace_all: bool | str | None = None,
        ops: list[dict[str, Any]] | None = None,
        dry_run: bool | str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Rewrite a memory body or patch its title, hook, rule, warrant or meta.

        The id and links stay; body history remains readable in the log view.

        Args:
            id: One memory, or a list to apply the same edit to each in one transaction, e.g. "me73".
            mode: "replace" rewrites the whole body; "find-replace" (the default) replaces a
                matched span, so text alone without find is refused; "insert" inserts at a
                match; "append" adds at the end; "delete" removes the span find names; "audit"
                re-runs audit detectors on id and takes nothing else but dry_run. "trust" records a trust act (see trust) instead of an edit.
            text: Replacement or inserted body text; required for append, and required
                with find for find-replace unless deleting the span, e.g. "The corrected wording.". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: New short header, alone or riding another edit, e.g. "Wang2020 has the best diagram".
            rule: New reasoning-step operator label for a kind:inference memory, e.g. "and-intro".
            warrant: New free-text justification for a kind:inference memory, e.g. "The two premises are independent measurements.".
            meta: Writable memory fields to patch: hook, type, expires, order, and
                ruling fields on a ruling, e.g. {"hook": "Current resume point"}.
            hook: Flat spelling of meta hook, the one-line index text; do not pass
                both forms, e.g. "Current resume point".
            find: Exact body text to locate for find-replace, insert or delete, e.g. "old wording".
            before: Bytes that must immediately precede the match, e.g. "## Evidence\\n".
            after: Bytes that must immediately follow the match, e.g. "\\n\\n## Notes".
            where: With mode "insert", put text "before" or "after" the match, e.g. "after".
            match: Which occurrences to use: "unique", "first", "all" or "nth", e.g. "unique".
            nth: With match "nth", which occurrence counting from 1, e.g. 2.
            replace_all: On one find-replace operation, alias match "all"; true or
                "true" count, e.g. "true".
            ops: Several anchored edits applied in order in one transaction, none written if one
                fails; each dict uses op, find, text, before, after, where, match or nth, and
                the top-level find, text and anchor arguments are then refused,
                e.g. [{"find": "old", "text": "new"}].
            dry_run: Preview without writing: true gives a diff, or pass "diff" or "full", e.g. "full".
            reason: Why the body edit is made, recorded in the log event, e.g. "misled: the old path was renamed".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            An edit or audit receipt, or a diff/preview when dry_run is set.

        Example:
            create {"path": "memory/edit", "id": "me73", "mode": "find-replace", "find": "old wording", "text": "new wording"}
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
        superseded_by: str | None = None,
        force: bool | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Retire a memory after auditing the prose that still mentions it.

        A dry run shows whether live mentions would block retirement and writes nothing.

        Args:
            id: The memory to retire, as a handle or number, e.g. "me42".
            reason: Why the memory is retired, kept with the tombstone; a live memory handle named
                in it counts as the successor, e.g. "superseded by me77".
            dry_run: Preview the mention audit and dependent effects without retiring.
            superseded_by: Live successor the retired handle redirects to: a record
                handle or an md/python address, e.g. "me77".
            force: Retire although live prose mentions block it without a successor.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The retirement receipt or dry-run preview, naming the successor when known.

        Example:
            destroy {"path": "memory/delete", "id": "me42", "reason": "superseded by me77", "superseded_by": "me77"}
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
        """Add or remove tags on one memory or a batch.

        System-owned STALE and DREAM flags are refused; section tags must be registered.

        Args:
            id: One memory or up to 50 in a list, e.g. "me73".
            add: Tags to add, e.g. ["confidence-certain"].
            remove: Tags to remove in the same atomic call, e.g. ["confidence-moderate"].
            reason: Why the tag change is made, recorded in the audit log, e.g. "evidence is now direct".

        Returns:
            The tag-change receipt for the memory or batch.

        Example:
            create {"path": "memory/tag", "id": "me73", "add": ["confidence-certain"], "remove": ["confidence-moderate"]}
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
        """Add or remove a link from a memory to another ref.

        Without rel, add uses "related-to" and remove drops every outgoing edge to target.

        Args:
            id: One source memory, or a list to link each to the same target, e.g. "me12".
            mode: "add" creates the edge; "remove" deletes it.
            target: The target ref, as a handle or kind:id, required on both add and remove, e.g. "me3".
            rel: The relation, default "related-to"; on remove, omit it to remove every outgoing relation to target, e.g. "part-of".
            meta: Extra fields stored on a newly added edge; only valid for one id, e.g. {"evidence": ["wb123~0"]}.
            reason: Why the edge exists, stored as the edge's reason field; single id only, e.g. "the selection record rejected this source".

        Returns:
            The link or unlink receipt, or a proposal receipt when edge review is required.

        Example:
            create {"path": "memory/link", "id": "me12", "target": "me3", "rel": "part-of"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

"""precis.handlers.job.JobHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "job"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Job(Plugin):
    """Offline units of work claimed and run by worker executors."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['raw']
        view: str | None = None,
        q: str | None = None,
        sha: str | None = None,
        handler: str | None = None,
        host: str | None = None,
        process: str | None = None,
        level: str | None = None,
        since: str | int | None = None,
        limit: str | int | None = None,
        page_size: str | int | None = None,
        job: str | int | None = None,
        file: str | None = None,
        point: str | None = None,
        frames: bool | str | None = None,
        action: str | None = None,
        history: str | None = None,
        max_bytes: int | str | None = None,
        of_kind: str | None = None,
        rel: str | None = None,
        direction: str | None = None,
        closed_since: str | None = None,
        closed_until: str | None = None,
        meta_key: str | None = None,
        depth: int | str | None = None,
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
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a job card, result, transcript, artifacts, worker logs or fleet health view.

        Most slash views are ids such as "/logs" or "/builds"; their filters are refused elsewhere.

        Args:
            id: The job handle or number, a batch list, or a slash view such as "/logs", "/builds", "/throughput", "/leases", "/cadence", "/limits", "/delta", "/settings", "/claim", "/garden", "/garden/proposals", "/secrets" or "/facts", e.g. "jo101".
            view: On one job: "transcript", "result", "run-files", "geometry", or generic "raw", "links" and "log"; common aliases fold onto these, e.g. "result".
            q: With id "/logs", substring-filter log messages; on a concrete job it is find-in-ref, e.g. "claimed=2".
            sha: With id "/builds", the commit whose ancestry each build is checked for, e.g. "9f3a2c1".
            handler: With id "/logs", the worker pass or logger name, e.g. "dispatch".
            host: With id "/logs", only rows written on this host, e.g. "maple".
            process: With id "/logs", exact PRECIS_PROCESS name when a host runs several workers, e.g. "precis-worker-agent".
            level: With id "/logs", minimum or exact log level the view accepts, e.g. "WARNING".
            since: With "/logs", "/garden" or "/garden/merges", the window start as hours, a span or ISO time, e.g. "24h".
            limit: With "/logs", deprecated row-cap alias; with "/garden/proposals", the proposal cap, e.g. 100.
            page_size: With id "/logs", rows per page, default 100 and capped at 200, e.g. 200.
            job: With id "/logs", anchor the window around this claimed job's run, e.g. 101.
            file: With view "run-files", return this one artifact instead of the listing, e.g. "manifest.json".
            point: With view "geometry", return this scan point's stored structure, e.g. "(111):O:4".
            frames: With view "geometry" and point, return the failed relax trajectory instead of the final structure, e.g. true.
            action: With id "/garden/proposals", only proposals of this action, e.g. "merge".
            history: With id "/settings", audit history for this one setting key, e.g. "quest_loop_reconcile".
            max_bytes: On a batch read, the byte bound after which the answer pages, e.g. 65536.
            of_kind: With view "links", only links to refs of this kind, e.g. "todo".
            rel: With view "links", only this relation, e.g. "fixes".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g. "out".
            closed_since: On a closure list view, only closures after this ISO date or time, e.g. "2026-11-20".
            closed_until: On a closure list view, only closures before this ISO date or time, e.g. "2026-12-01".
            meta_key: With view "raw", show only this one meta field in full, e.g. "params".
            depth: With view "dependants", how many dependency steps to walk, e.g. 2.
            cursor: Continue a paged dependants or missing-link read with this token, e.g. "20.ab12cd".
            reason: With view "links" or id "/links", "missing" lists links whose reason is absent, e.g. "missing".
            relation: In the missing-link reasons read, only this relation, e.g. "fixes".
            src_kind: In the missing-link reasons read, only links starting at this kind, e.g. "job".
            dst_kind: In the missing-link reasons read, only links ending at this kind, e.g. "gripe".
            include_structural: In the missing-link reasons read, include structural and system provenance links.
            count: In the missing-link reasons read, return only the number.
            space: In the missing-link reasons read, only refs tagged with this SPACE value, e.g. "repo-dev".
            under: In the missing-link reasons read, only refs in this subtree, root included, e.g. "td42".
            endpoint: In the missing-link reasons read, which end kind and space filters apply to: "src", "dst" or "either", e.g. "src".
            tag_prefixes: On a batch list, comma-separated tag axes to show as chips, e.g. "STATUS".
            event_id: With a single-ref view "log", read this event in full, e.g. 1204.
            payload_offset: With event_id, the character offset into the event payload, e.g. 4000.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the job neighbourhood at this eye-ladder rung instead of the page, e.g. "fisheye".

        Returns:
            The current status card by default, including error and queue lines when present, or the requested
            artifact, log, audit, queue or fleet-health view.

        Example:
            get {"path": "job/get", "id": "jo101"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=[] accepted=[] skills=['count', 'flow', 'meta', 'sim-queue', 'tree']
        view: str | None = None,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        under: str | int | None = None,
        depth: int | str | None = None,
        axis: str | None = None,
        status: str | None = None,
        page_size: int | None = None,
        page: int | None = None,
        group_by: str | list[str] | None = None,
        agg: str | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        job_type: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        sort: str | None = None,
        closed_since: str | datetime | None = None,
        closed_until: str | datetime | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        chunk_scope: str | None = None,
        include_speculative: bool | None = None,
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        project: str | None = None,
        tag_prefixes: str | None = None,
        offset: int | str | None = None,
        comments: int | str | None = None,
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
        """Find jobs by status, type, subject, parent tree, queue state or mint window.

        `under` scopes structurally through parent trees and subject links; `sim-queue` requires a quest.

        Args:
            view: "tree" renders the under-scope hierarchy, "count" aggregates, "parked" lists waiting_time jobs, "sim-queue" explains active simulation jobs, and "flow" the mint/terminal trend, e.g. "count".
            q: Plain words matched against job titles and summaries; with a job_type/date listing it is title-lexical, e.g. "fix landed".
            mode: Retrieval mode: hybrid, lexical-only, semantic-only, or exact verbatim text.
            under: Root ref whose descendants and linked subjects supply the job set; refused together with q, tags, link, mode or sort, e.g. "qu7".
            depth: With under, parent-tree depth from 1 to the handler's maximum, e.g. 3.
            axis: Not a job filter; passing it is refused because it belongs to taxon-scoped search, e.g. "barrier".
            status: Only jobs with this STATUS value, or "*" for every state, e.g. "failed".
            page_size: How many rows or count groups on one page, up to 100, e.g. 20.
            page: Which page, counting from 1, e.g. 2.
            group_by: With view "count", count by state, meta.job_type, meta.executor or tag/meta axes, comma-separated, e.g. "meta.job_type,state".
            agg: With view "count" and group_by, aggregate a meta number as avg, sum, min or max, e.g. "avg:meta.wall_s".
            since: Only jobs created after this ISO time, span such as "6h" or bare hours, e.g. "24".
            until: Only jobs created before this ISO time, span or bare hours, e.g. "2026-12-01".
            exclude_ref_ids: Jobs to leave out, by number, e.g. [12, 13].
            include_ref_ids: Only these jobs may appear, by number, e.g. [12, 13].
            job_type: Only jobs of this type; then only q, tags, link, sort, mode, status, since, until and the id and page bounds also apply, e.g. "graph_garden".
            tags: Require these tags, each plain or AXIS:value, e.g. ["STATUS:running"].
            link: Only jobs linked to this exact subject ref, as a handle or kind:id, e.g. "gripe:42".
            sort: "recent" or "recency" orders the filtered set newest-created first; "oldest" and "newest" are refused, e.g. "recent".
            closed_since: Only jobs closed after this date or time in a closure listing, e.g. "2026-11-20".
            closed_until: Only jobs closed before this date or time in a closure listing, e.g. "2026-12-01".
            semantic_exclude_ref_ids: Refs to leave out of the meaning-based part of the search, by number, e.g. [12, 13].
            chunk_scope: Which text scope a ranked search reads, such as title or body, e.g. "title".
            include_speculative: Also search text marked speculative.
            id_min: Only jobs whose number is at least this, e.g. 1000.
            id_max: Only jobs whose number is at most this, e.g. 2000.
            project: Not a job filter; passing it is refused because only gripe has a project axis, e.g. "mcpd".
            tag_prefixes: Comma-separated tag axes to show as chips on rows, e.g. "STATUS".
            offset: Not a job paging control; passing it is refused outside gripe exports, e.g. 0.
            comments: Not a job field; passing it is refused outside gripe exports, e.g. 5.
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
            Job rows with status, type, age and parent context; count facets include newest and oldest members,
            while sim-queue rows name recorded blockers.

        Example:
            search {"t": "job", "status": "failed", "since": "24h"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["retry", "retarget", "setting", "wake", "extend", "garden-reject"]
        | None = None,
        text: str | dict[str, str] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        job_type: str | None = None,
        executor: str | None = None,
        params: dict[str, Any] | None = None,
        idem_key: str | None = None,
        requires: dict[str, int] | None = None,
        parent_id: int | str | None = None,
        model: str | None = None,
        select: dict[str, Any] | None = None,
        placement: str | None = None,
        prio: int | None = None,
        origin: str | None = None,
        key: str | None = None,
        value: Any | None = None,
        reason: str | None = None,
        unset: bool | str | None = None,
        force: bool | str | None = None,
        seconds: int | str | None = None,
        under: str | int | None = None,
        review_id: int | str | None = None,
        motivating_ref: str | None = None,
        confirmed_by_user: bool | str | None = None,
        user_said: str | None = None,
        revert: bool | str | None = None,
        auto_refresh_days: int | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Submit an offline job, or run one audited retry, retarget, wake, extend or settings mode.

        A new job requires parent_id and job_type; control modes mint no job and reject unrelated create fields.

        Args:
            id: Omit to create; pass a job for retry, retarget, wake or single-job extend; "/settings" writes an audited agent flag, e.g. "jo101".
            mode: "retry" re-dispatches a terminal job, "retarget" moves a queued node pin, "setting" writes a claim/census override, "wake" requeues waiting_time, "extend" adds wall time, "garden-reject" rejects one proposal.
            text: With mode "retarget", the required reason the job moves; on a create the job title is composed and this is not used, e.g. "the preferred node is down". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Extra tags on a newly created job; control modes reject them, e.g. ["SPACE:repo-dev"].
            untags: Not accepted on job put; use tag on the existing job, e.g. ["STATUS:queued"].
            link: Subject ref linked atomically to the new job, as a handle or kind:id; fix_gripe requires it, e.g. "gripe:42".
            unlink: Not accepted on job put; use link mode "remove", e.g. "gripe:41".
            rel: Relation for the create-time subject link; fix_gripe uses "fixes", e.g. "fixes".
            job_type: Registered type of work to run, required on create; with extend+under it narrows the group, e.g. "fix_gripe".
            executor: Executor override on create when the job type supports several, e.g. "claude_inproc".
            params: Job-type parameters on create; with mode "retarget", exactly {"target_node": "<host>"}, e.g. {"target_node": "maple"}.
            idem_key: Makes a duplicate submit return the active first job; defaults to link when omitted, e.g. "fix-gripe-42".
            requires: Counted resource slots the worker must reserve while running, e.g. {"gpu": 1}.
            parent_id: Required parent todo or build subject id for a new job, e.g. 12345.
            model: With mode "retry" on an LLM parent, replacement tier such as opus, sonnet or haiku, e.g. "sonnet".
            select: With mode "retry", replacement structured llm_select knobs for the parent, e.g. {"placement": "cloud", "effort": "high"}.
            placement: With mode "retry", one-knob placement override, winning over select's placement, e.g. "cloud".
            prio: Creation claim priority from 1 (hottest) to 10; control modes reject it, e.g. 3.
            origin: Creation scheduling class: agent, recurring or background ("human" is refused for agent calls); a job-parented child inherits its parent's, e.g. "background".
            key: With mode "setting", a claim.* or census.resident.* key; with id "/settings", an agent-settable boolean flag, e.g. "claim.max_running.fix_gripe".
            value: Value for that setting or flag; booleans are required for id "/settings", e.g. 2.
            reason: Required audit reason for setting, wake, extend, garden-reject or id "/settings", e.g. "temporarily cap the lane".
            unset: With mode "setting", clear the override instead of writing value, e.g. true.
            force: With mode "wake", override a protected quota or pause wait, e.g. true.
            seconds: With mode "extend", positive seconds added to stored wall budget and deadline, e.g. 3600.
            under: With mode "extend", root ref whose non-terminal jobs are extended as a group, e.g. "qu7".
            review_id: With mode "garden-reject", the pending proposal review number, e.g. 1204.
            motivating_ref: With id "/settings", the ref motivating the user's confirmed flag change, e.g. "gr42".
            confirmed_by_user: With id "/settings", must be true after explicit in-session user confirmation, e.g. true.
            user_said: With id "/settings", the user's confirming words, e.g. "yes, turn the loop off".
            revert: With id "/settings", revert the key's audited previous value instead of using value, e.g. true.
            auto_refresh_days: Accepted by the generic create shape but not used by job submission, e.g. 30.
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created job id and initial queue state, the existing id for an idempotent retry, or the audited
            control-mode acknowledgement.

        Example:
            create {"path": "job/put", "job_type": "fix_gripe", "parent_id": 12345, "link": "gripe:42", "rel": "fixes"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        reason: str | None = None,
        dry_run: bool | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Retire a terminal job record.

        A non-terminal job is refused; cancel it first. A pcb run-record archive is never deleted.

        Args:
            id: The terminal job to retire, e.g. "jo101".
            reason: Why it is retired, kept with the change, e.g. "obsolete duplicate submission".
            dry_run: Run the refusal checks and list the dependants without deleting.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The retirement acknowledgement and a summary of dependants whose links were severed.

        Example:
            destroy {"path": "job/delete", "id": "jo101", "reason": "obsolete duplicate submission", "dry_run": true}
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
    ) -> str:
        """Tag a job, request cancellation, bubble failure, or change claim priority.

        Agents may only add STATUS:cancel_requested (a queued job is cancelled at once) or STATUS:failed; other STATUS changes are refused.

        Args:
            id: The job or batch of jobs to change, e.g. "jo101".
            add: Tags to add; STATUS:cancel_requested asks the worker to stop, STATUS:failed bubbles child-failed to the parent, e.g. ["STATUS:cancel_requested"].
            remove: Tags to remove, e.g. ["triage"].
            prio: Claim-order priority from 1 (hottest) to 10; refused on a terminal job, e.g. 3.
            reason: Why the tag change is made, kept with the change, e.g. "superseded by a narrower job".

        Returns:
            The tag or priority change acknowledgement.

        Example:
            create {"path": "job/tag", "id": "jo101", "add": ["STATUS:cancel_requested"]}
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
        """Link a job to its subject or another ref, or remove that edge.

        Job links do not accept edge meta or reason on this kind; both are refused.

        Args:
            id: The job at one end of the edge, e.g. "jo101".
            mode: "add" creates the link (the default); "remove" deletes it.
            target: The other ref, as a handle or kind:id, e.g. "gripe:42".
            rel: The relation, such as "fixes" or "related-to", e.g. "fixes".
            meta: Not accepted on a job link, e.g. {"note": "manual evidence"}.
            reason: Not accepted on a job link, e.g. "manual evidence".

        Returns:
            Confirmation of the edge added or removed.

        Example:
            create {"path": "job/link", "id": "jo101", "target": "gripe:42", "rel": "fixes"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

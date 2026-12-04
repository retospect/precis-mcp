"""The ``agentlog`` kind: records of agent runs, sessions, traces and calls.

Delegates to the agentlog handler through the host (``call.verb``); nothing here
reads the store.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "agentlog"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Agentlog(Plugin):
    """Agent run logs."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=[]
        view: str | None = None,
        q: str | None = None,
        limit: str | int | None = None,
        since: str | int | None = None,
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
        max_bytes: int | str | None = None,
        searched_kind: str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one agent-run event, or list recent events, traces, sessions and calls.

        The list ids take their filters in a query string; since is hours or a span such as "7d".

        Args:
            id: The agentlog: integer id or handle, e.g. "ag42". "/recent" or no id lists the 20 newest events. "/traces?since=90d&kind=memory" lists search traces (kind: a kind searched), "/calls?verb=get&kind=paper&view=toc&source=plan_tick&agentlog=42&errors=1&since=168" mines tool calls, "/sessions?verb=get&session=<prefix>&since=168" rolls calls up by session, "/scope?role=&rule=&verb=&kind=&since=" lists slice-scope refusals. This kind takes no id list on get.
            view: The read variant: "calls" for one run's tool-call ledger, or a base variant "links", "dependants", "log", "raw", "history", "diff", "retired", "meta", "tags" or "full", e.g. "calls".
            q: On a concrete id, text to find inside the agentlog event, e.g. "timeout"; with extent, expands matching neighbours.
            limit: How many rows at most, cap 200; only with view "calls" on one run or a /traces, /calls, /sessions or /scope id, refused elsewhere, e.g. 50.
            since: On "/traces" only, the age window, default 90d; with view "diff", the content hash to compare from. Other list ids take since in their query string, e.g. "90d".
            of_kind: With view "links", only links whose other end is this kind, e.g. "concept".
            rel: With view "links", only this relation slug, e.g. "touched"; in the missing-reason queue, a fallback relation filter.
            direction: With view "links" or the missing-reason queue, "out", "in" or "both", e.g. "out".
            closed_since: Refused on a single event; this kind has no closure list views, so omit it, e.g. "2026-11-20".
            closed_until: Refused on a single event; this kind has no closure list views, so omit it, e.g. "2026-12-01".
            meta_key: With view "raw" on one agentlog, show only this meta field in full, e.g. "status".
            depth: With view "dependants", how many link steps to walk, e.g. 2.
            cursor: Where the last dependants or missing-reason page ended, as its next line gives it, e.g. "<cursor from the answer>".
            reason: Only the value "missing" is accepted, and only with view "links" or id "/links", e.g. "missing".
            relation: In the missing-reason queue, only this relation slug, e.g. "part-of".
            src_kind: In the missing-reason queue, only links starting at this kind, e.g. "memory".
            dst_kind: In the missing-reason queue, only links ending at this kind, e.g. "finding".
            include_structural: In the missing-reason queue, include structural and system-provenance links too.
            count: In the missing-reason queue, return only the number of rows.
            space: In the missing-reason queue, only refs carrying this SPACE value, without the prefix, e.g. "repo-dev".
            under: In the missing-reason queue, only refs in the subtree below this ref, root included, e.g. "dr42995".
            endpoint: In the missing-reason queue, the end kind and space filters apply to: "src", "dst" or "either", e.g. "src".
            tag_prefixes: Only a batch read uses it, and this kind takes no id list on get; omit it, e.g. "thread,fix".
            event_id: With view "log" on one agentlog, the one log event to read in full, e.g. 1204.
            payload_offset: With event_id, the character where the stored event text is read from, e.g. 4000.
            max_bytes: Only a batch read uses it, and this kind takes no id list on get; omit it, e.g. 65536.
            searched_kind: On "/traces" only, list only the traces of searches over this kind, e.g. "memory".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: The neighbourhood read instead of the page: "kwd", "summary", "verbatim", "fisheye", "fisheye+1hop" or "fisheye+2hop", optionally with "+recall", e.g. "fisheye+1hop".

        Returns:
            The event read or requested run-machinery listing, with ag handles for events.

        Example:
            get {"path": "agentlog/get", "id": "ag42"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=[] accepted=[] skills=[]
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
        """Search agentlog events by text, tags or a linked ref.

        Args:
            view: "ids" or "list" for a compact hit listing, "count" for aggregate counts, "meta" for meta keys, "tags" for tag counts, "flow" for opened/closed buckets, "keywords" for keyword rows, or "plan" for the route without ranking, e.g. "ids".
            q: Words to match, e.g. "timeout". Without it, give tags or link to list; a time window alone is refused.
            mode: Agentlogs are not embedded, so term matching finds them and "semantic" adds nothing.
            status: Run state lives in meta.status rather than a STATUS tag; omit it here, e.g. "error" matches nothing useful.
            tags: Only agentlog events carrying every one of these tags, each a plain tag or AXIS:value, e.g. ["session:abc"].
            link: Only agentlog events linked to this target, either side of the edge, as a handle or kind:id, e.g. "dr42995".
            page_size: How many results at most on one page, default 10, e.g. 20.
            page: Which page of results, counting from 1, e.g. 2.
            sort: With q, "relevance" or "recency" takes the source-search route, e.g. "relevance". Other values are refused, and so are link and group_by with it.
            group_by: With view "count", what to count by: "state", "meta.<key>" or "tag:<axis>", comma-separated or a list, e.g. "state".
            agg: With view "count" and group_by, a per-group aggregate over a meta key: avg, sum, min or max, e.g. "avg:meta.cost".
            since: Only refs created at or after this ISO date or span such as 30m; use it with q, view "count" or view "flow", e.g. "2026-11-01".
            until: Only refs created before this ISO date or span; use it with q, view "count" or view "flow", e.g. "2026-12-01".
            closed_since: Closure window; agentlogs have no closing lifecycle, so omit it, e.g. "2026-11-20".
            closed_until: Closure window; agentlogs have no closing lifecycle, so omit it, e.g. "2026-12-01".
            exclude_ref_ids: Numeric ref ids to leave out of the result set, e.g. [12, 13].
            semantic_exclude_ref_ids: Numeric ref ids to leave out of the meaning-based retrieval leg only, e.g. [12, 13].
            include_ref_ids: Only these numeric ref ids may appear in the result set, e.g. [12, 13].
            chunk_scope: No effect on this kind; omit it, e.g. "title".
            include_speculative: No effect on this kind; omit it.
            id_min: Only refs whose numeric id is at least this, e.g. 1000.
            id_max: Only refs whose numeric id is at most this, e.g. 2000.
            project: Refused on this kind; omit it, e.g. "backend" is gripe-only.
            tag_prefixes: Tag axes to show as chips on each row, comma-separated, e.g. "thread,fix".
            offset: Refused on this kind; omit it, e.g. 0 belongs to gripe exports.
            comments: Refused on this kind; omit it, e.g. 5 belongs to gripe exports.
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
            A hit table of agentlog events with ag handles, or the compact/count/meta/tag view requested.

        Example:
            search {"q": "timeout", "t": "agentlog"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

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
        """Soft-delete one agentlog event, keeping its tombstone for audit.

        Use dry_run first to see what depends on it; the retired event stays readable with view "retired".

        Args:
            id: The agentlog event to delete, as an integer id or handle, e.g. "ag42".
            reason: Why it is deleted, recorded with the deletion, e.g. "duplicate of ag42".
            dry_run: Show the delete and dependants without writing.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion acknowledgement and a dependants summary; with dry_run, the preview.

        Example:
            destroy {"path": "agentlog/delete", "id": "ag42", "dry_run": true}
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
        """Add or remove tags on an agentlog event.

        At least one of add or remove is required.

        Args:
            id: The agentlog event to change, as an integer id or handle, e.g. "ag42". This kind takes no id list on tag.
            add: Tags to add, e.g. ["reviewed"].
            remove: Tags to remove, e.g. ["noise"].
            reason: Why the change is made, recorded with the retag, e.g. "run triage".

        Returns:
            Which tags were added, removed, absent or displaced.

        Example:
            create {"path": "agentlog/tag", "id": "ag42", "add": ["reviewed"]}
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
        """Link an agentlog event to another thing, or remove that link.

        Edge metadata is not accepted on this kind; omit meta and reason.

        Args:
            id: The agentlog event at the source end, as an integer id or handle, e.g. "ag42". This kind takes no id list on link.
            mode: "add" makes the link and is the default; "remove" takes it away.
            target: The thing to link to, as a handle or kind:id, e.g. "dr42995".
            rel: The relation slug, default "related-to"; on remove, only that relation is removed, or every link to the target without it, e.g. "touched".
            meta: Refused on this kind; omit it, e.g. {"note": "checked"} is not accepted.
            reason: Refused on this kind; omit it, e.g. "evidence checked" is not accepted.

        Returns:
            A linked or unlinked acknowledgement naming the endpoints and relation.

        Example:
            create {"path": "agentlog/link", "id": "ag42", "target": "dr42995", "rel": "touched"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

"""The ``alert`` kind: failure alerts and the log triage surface around them.

Delegates to the alert handler through the host (``call.verb``); nothing here
reads the store.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "alert"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Alert(Plugin):
    """Failure alerts and log triage."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=[]
        view: str | None = None,
        q: str | None = None,
        host: str | None = None,
        process: str | None = None,
        log_pass: str | None = None,
        minutes: int | str | None = None,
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
        """Read one failure alert, or a health, rules or open-alert list.

        A failure id is "<source>/<fingerprint>"; view "context" ties the alert to its matching worker-log window.

        Args:
            id: The alert: integer id or handle, e.g. "al42". "/recent" or no id lists the 20 newest alerts; "/open" lists unresolved alerts; "/rules" reads the failure rules; "/health" the health rollup. An id list reads several in one batch (50 at most; 300 with view "list" or "ids").
            view: The read variant: "detail" or "full" for the triage card, "context" for detail plus matching worker logs, or a base variant "links", "dependants", "log", "raw", "history", "diff", "retired", "meta" or "tags"; with an id list also "list", "ids" or "titles", e.g. "context".
            q: On a concrete id, text to find inside the alert, e.g. "capital"; with extent, expands matching neighbours.
            host: With view "context", the exact host filter override; omit it to use the alert meta or fingerprint, e.g. "mini".
            process: With view "context", the exact worker-process filter override; omit it to use the alert meta or fingerprint, e.g. "precis-embed".
            log_pass: With view "context", the worker-log pass override; omit it to use the failure rule or source guess, e.g. "embed".
            minutes: With view "context", the margin on each side of the alert window in minutes, default 10 and capped at 1440, e.g. 60.
            of_kind: With view "links", only links whose other end is this kind, e.g. "concept".
            rel: With view "links", only this relation slug, e.g. "related-to"; in the missing-reason queue, a fallback relation filter.
            direction: With view "links" or the missing-reason queue, "out", "in" or "both", e.g. "out".
            since: With view "diff", the content hash to compare from, e.g. "a1b2c3".
            closed_since: For a paged closure list view, which this kind does not have; omit it, e.g. "2026-11-20".
            closed_until: For a paged closure list view, which this kind does not have; omit it, e.g. "2026-12-01".
            meta_key: With view "raw" on one alert, show only this meta field in full, e.g. "status".
            depth: With view "dependants", how many link steps to walk, e.g. 2.
            limit: With view "dependants" or the missing-reason queue, how many rows at most, e.g. 20.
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
            tag_prefixes: With an id list, the tag axes to show as chips on each row, comma-separated, e.g. "thread,fix".
            event_id: With view "log" on one alert, the one log event to read in full, e.g. 1204.
            payload_offset: With event_id, the character where the stored event text is read from, e.g. 4000.
            max_bytes: With an id list, the most bytes to read in one page; the rest follows from the next line, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: The neighbourhood read instead of the page: "kwd", "summary", "verbatim", "fisheye", "fisheye+1hop" or "fisheye+2hop", optionally with "+recall", e.g. "fisheye+1hop".

        Returns:
            The alert read or requested listing; worker-log lines carry time, host, process and content.

        Example:
            get {"path": "alert/get", "id": "/health"}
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
        """Search alerts by text, tags or a linked ref.

        Args:
            view: "ids" or "list" for a compact hit listing, "count" for aggregate counts, "meta" for meta keys, "tags" for tag counts, "flow" for opened/closed buckets, "keywords" for keyword rows, or "plan" for the route without ranking, e.g. "ids".
            q: Words to match, e.g. "disk full". Omit it for a queryless listing filtered by tags, status or link; a time window alone is not a listing.
            mode: "hybrid" mixes term and meaning match, "lexical" is term match, "semantic" is meaning match and "verbatim" is exact text.
            status: Alert state to select: "open", "resolved" or "closed" (an alias of resolved); "*" means every state, e.g. "open".
            tags: Only alerts carrying every one of these tags, each a plain tag or AXIS:value, e.g. ["source:worker"].
            link: Only alerts linked to this target, either side of the edge, as a handle or kind:id, e.g. "dr42995".
            page_size: How many results at most on one page, up to 100, e.g. 20.
            page: Which page of results, counting from 1, e.g. 2.
            sort: With q, "relevance" or "recency" takes the source-search route, e.g. "relevance". Other values are refused on this kind.
            group_by: With view "count", what to count by: "state", "meta.<key>" or "tag:<axis>", comma-separated or a list, e.g. "state".
            agg: With view "count" and group_by, a per-group aggregate over a meta key: avg, sum, min or max, e.g. "avg:meta.cost".
            since: Only refs created at or after this ISO date or span such as 30m; use it with q, view "count" or view "flow", e.g. "2026-11-01".
            until: Only refs created before this ISO date or span; use it with q, view "count" or view "flow", e.g. "2026-12-01".
            closed_since: On a queryless listing or view "count", only refs whose newest terminal state tag was set after this time, e.g. "2026-11-20".
            closed_until: On a queryless listing or view "count", only refs whose newest terminal state tag was set before this time, e.g. "2026-12-01".
            exclude_ref_ids: Numeric ref ids to leave out of the result set, e.g. [12, 13].
            semantic_exclude_ref_ids: Numeric ref ids to leave out of the meaning-based retrieval leg only, e.g. [12, 13].
            include_ref_ids: Only these numeric ref ids may appear in the result set, e.g. [12, 13].
            chunk_scope: No effect on this kind; omit it, e.g. "title".
            include_speculative: No effect on this kind; omit it.
            id_min: Only refs whose numeric id is at least this, e.g. 1000.
            id_max: Only refs whose numeric id is at most this, e.g. 2000.
            project: Refused on this kind; omit it, e.g. "backend" is gripe-only.
            tag_prefixes: Tag axes to show as chips on each row, comma-separated, e.g. "thread,fix".
            offset: Accepted by the shared search surface but not a continuation cursor on this kind; use page instead, e.g. 0.
            comments: Accepted by the shared search surface but has no alert rendering; omit it, e.g. 5.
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
            A hit table of alerts with al handles, or the compact/count/meta/tag view requested.

        Example:
            search {"q": "disk full", "t": "alert"}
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
        """Soft-delete one alert, keeping its tombstone for audit.

        Use dry_run first to see what depends on it; deletion has no MCP undo.

        Args:
            id: The alert to delete, as an integer id or handle, e.g. "al42".
            reason: Why it is deleted, recorded with the deletion, e.g. "duplicate of al42".
            dry_run: Show the delete and dependants without writing.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion acknowledgement and a dependants summary; with dry_run, the preview.

        Example:
            destroy {"path": "alert/delete", "id": "al42", "dry_run": true}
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
        """Resolve, acknowledge or tag an alert.

        Resolving does not clear the cause: the producer re-raises a still-failing condition as a new alert.

        Args:
            id: The alert to change, as an integer id or handle, e.g. "al42". An id list applies the same change to several in one transaction.
            add: Tags to add. "alert-state:resolved" closes the alert; "ack:6h" (ack:<N>m|h|d, 1 minute to 90 days, one per call, open alerts only) silences it while it stays open, e.g. ["alert-state:resolved"].
            remove: Tags to remove; "ack" clears an ack, e.g. ["ack"]. Not together with an "ack:" add.
            reason: Why the change is made, recorded with the retag, e.g. "triage cleanup".

        Returns:
            Which tags were added, removed, absent or displaced, per affected ref; for an ack, when it ends.

        Example:
            create {"path": "alert/tag", "id": "al42", "add": ["ack:6h"]}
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
        """Link an alert to another thing, or remove that link.

        Edge metadata is not accepted on this kind; omit meta and reason.

        Args:
            id: The alert at the source end, as an integer id or handle, e.g. "al42". An id list links several sources to the same target in one transaction.
            mode: "add" makes the link and is the default; "remove" takes it away.
            target: The thing to link to, as a handle or kind:id, e.g. "dr42995".
            rel: The relation slug, default "related-to"; on remove, only that relation is removed, e.g. "related-to".
            meta: Refused on this kind; omit it, e.g. {"note": "checked"} is not accepted.
            reason: Refused on this kind; omit it, e.g. "evidence checked" is not accepted.

        Returns:
            A linked or unlinked acknowledgement naming the endpoints and relation.

        Example:
            create {"path": "alert/link", "id": "al42", "target": "dr42995", "rel": "related-to"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

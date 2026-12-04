"""precis.handlers.fleet.FleetHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "fleet"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Fleet(Plugin):
    """Agent fleet."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=[]
        view: str | None = None,
        q: str | None = None,
        project: str | None = None,
        host: str | None = None,
        state: str | None = None,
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
        """Read the agent fleet — one live row per agent tree plus one per host.

        No id and no view renders the coordinator fisheye (EXCEPTIONS / READY / SHIPPING /
        WAITING / AGENTS / QUOTA); only project, host and state filter it. With an id,
        the other arguments apply to that one row. Not embedded, not searchable, no batch.

        Args:
            id: One row: its key "vendor:host:project:tree", numeric id or handle, e.g. "fl123".
            view: One of "links", "dependants", "log", "raw", "history", "diff", "meta", "tags", "full" or "retired"; needs an id, e.g. "raw".
            q: With an id, text to find inside that row, e.g. "exception".
            project: In the fisheye, only agents of this project, e.g. "precis-mcp".
            host: In the fisheye, only this host's rows, e.g. "alpha".
            state: In the fisheye, only agents in this state; "all" includes the dead and long-quiet ones hidden by default, e.g. "all".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            rel: With view "links", only links of this relation, e.g. "related-to".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g. "out".
            since: With view "diff", the content hash to compare from, e.g. "3f9a2c1b4e7d".
            closed_since: No use on fleet; fleet has no closure list view and any value is refused, e.g. "2026-11-20".
            closed_until: No use on fleet; fleet has no closure list view and any value is refused, e.g. "2026-12-01".
            meta_key: With view "raw", show only this one field of the row's meta, whole, e.g. "purpose".
            depth: With view "dependants", how many steps to walk, e.g. 2.
            limit: With view "dependants", how many rows at most, e.g. 20.
            cursor: With view "dependants", where the last page ended, as the answer gives it, e.g. "<cursor from the answer>".
            reason: With view "links", "missing" lists links lacking a reason; any other value is refused, e.g. "missing".
            relation: With reason "missing", only links of this relation, e.g. "part-of".
            src_kind: With reason "missing", only links that start at a ref of this kind, e.g. "memory".
            dst_kind: With reason "missing", only links that end at a ref of this kind, e.g. "finding".
            include_structural: With reason "missing", also show structural and system provenance links.
            count: With reason "missing", give only the number, without the rows.
            space: With reason "missing", only refs tagged with this SPACE value, e.g. "repo-dev".
            under: With reason "missing", only refs in the subtree below this ref, e.g. "me568215".
            endpoint: With reason "missing", which end the kind and space filters apply to: "src", "dst" or "either", e.g. "src".
            tag_prefixes: No use on fleet; it only shapes batch reads, which fleet refuses, e.g. "thread,fix".
            event_id: With view "log", the id of one log event to read in full, e.g. 1204.
            payload_offset: With view "log" and event_id, the character to read the event's stored text from, e.g. 4000.
            max_bytes: No use on fleet; it only bounds batch reads, which fleet refuses, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: How far around the row to read: a rung of the fisheye ladder, optionally with the suffix +recall, e.g. "fisheye".

        Returns:
            The fisheye digest — EXCEPTIONS / READY / SHIPPING / WAITING /
            AGENTS / QUOTA sections — or one row's detail, with fleet row ids.

        Example:
            get {"path": "fleet/get", "state": "all"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["report"] | None = None,
        host: str | None = None,
        report: dict[str, Any] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Push one host's collector report into the fleet — the only write that creates rows.

        put takes only mode "report" and no id; rows are created by collector
        reports, never by hand. Coordinator fields go through edit.

        Args:
            id: Not accepted on this verb — a report takes no id; row ids look like "fl123", e.g. "fl123".
            mode: Must be "report".
            host: The host the report describes; optional when the report names it, and the two must match, e.g. "node-a".
            report: The collector report, the JSON output of the host's fleet-report run, e.g. {"agents": [], "host": "node-a"}.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation of the ingested report; agent and host rows refresh.

        Example:
            create {"path": "fleet/put", "mode": "report", "host": "node-a", "report": {"agents": []}}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["replace", "trust"] | None = None,
        assigned: str | None = None,
        slice: str | None = None,
        note: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Set coordinator-owned fields on an agent row: assigned, slice, note.

        Only agent rows take these; reporter-owned fields refresh with every
        report and are refused here. An empty string clears a field; give at least one.

        Args:
            id: The agent row to edit (host rows are refused): its key, fleet id or handle; a list repeats the edit on each in one transaction, e.g. "fl123".
            mode: Must be "replace". "trust" records a trust act (see trust) instead of an edit.
            assigned: What the row is assigned to, coordinator-owned; an empty string clears it, e.g. "gr12345".
            slice: Which slice of the work the row owns, coordinator-owned; an empty string clears it, e.g. "slice-2".
            note: A coordinator remark stored on the row, e.g. "blocked on review".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Which fields were updated, on which row.

        Example:
            create {"path": "fleet/edit", "id": "fl123", "mode": "replace", "assigned": "gr12345"}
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
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-retire a fleet row, normally a dead one.

        Args:
            id: The row to delete: its numeric fleet id or handle, not its key, e.g. "fl123".
            reason: Why, kept in the row's event log, e.g. "tree renamed".
            dry_run: Say what would be deleted and what depends on it; change nothing.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation of the deletion.

        Example:
            destroy {"path": "fleet/delete", "id": "fl123"}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

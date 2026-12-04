"""The ``plan`` kind: a thread's hierarchical reasoning outline.

Delegates to ``precis.handlers.plan.PlanHandler`` through the host
(``call.verb``); nothing here reads the store.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "plan"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Plan(Plugin):
    """Reasoning outlines: ordered todo nodes, uncertainty markers, work cursor."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: Literal["toc", "links"] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """List plans, render a whole marked outline, or read one node window.

        Node handles are `pe<N>`; relative forms such as `pe89^`, `pe89+1` and
        `pe89-2..3` read around that node.

        Args:
            id: The plan slug or ref, one node handle, or a relative node window, e.g. "nanotrans-plan" or "pe89".
            view: "toc" is the same whole-tree render as the default; "links" is the plan's link graph.
            limit: With view "links", how many rows at most, e.g. 20.
            cursor: With view "links", continue at the cursor the previous page printed, e.g. "out:812".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood around one node; use a node id, not the whole plan, e.g. "fisheye+1hop".

        Returns:
            The plan list, one line per node with status, belief and cursor markers, verbatim node text, or the links table.

        Example:
            get {"path": "plan/get", "id": "nanotrans-plan"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        project: str | int | None = None,
        chunk_kind: str | None = None,
        at: dict[str, Any] | None = None,
        status: str | None = None,
        belief: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a plan under its project todo, or add a node to an existing plan.

        `project` means create (id and project are required). Without it, `text`, `chunk_kind`
        or `at` means add to an existing plan; adding needs non-empty `text`.

        Args:
            id: Required. The new or existing plan slug, e.g. "nanotrans-plan".
            text: The node text; on creation it also seeds the first node, e.g. "survey the prior art". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: The title of a newly created plan, e.g. "Nanotrans build".
            project: The owning project todo id; required to create a plan, e.g. 412.
            chunk_kind: The node chunk kind, defaulting to paragraph, e.g. "paragraph".
            at: Where the new node goes: {"first": true}, {"last": true}, {"into": "pe89"}, {"before": "pe89"} or {"after": "pe89"}, e.g. {"after": "pe89"}.
            status: Initial todo state of the node: "open", "wip" or "done", e.g. "open".
            belief: Initial uncertainty marker: "?" or "⚠", e.g. "?".
            meta: Extra plan or node metadata as a JSON object, e.g. {"owner": "agent"}.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created plan's root node and project binding, or the handles of the added nodes.

        Example:
            create {"path": "plan/put", "id": "nanotrans-plan", "title": "Nanotrans build", "project": 412, "text": "survey the prior art", "status": "open"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        text: str | dict[str, str] | None = None,
        move: dict[str, Any] | None = None,
        status: str | None = None,
        belief: str | None = None,
        cursor: str | None = None,
        base_sha: str | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Rewrite, move or mark one plan node, or move the plan's work cursor.

        Give one operation per call, applied in this order: cursor, move, status/belief, text.
        Node operations target one `pe<N>` node; cursor is plan-level, `id` may be the slug or any node in it.

        Args:
            id: The node handle for node edits, or the plan slug/node for cursor, e.g. "pe90".
            text: Replacement node text; it must be non-empty, e.g. "draft the intro (2 paragraphs)". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            move: Move the node before/after an anchor or into a parent; first/last choose root position, e.g. {"after": "pe91"}.
            status: Set the node state to "open", "wip" or "done"; an empty string clears the marker, e.g. "wip".
            belief: Set the uncertainty marker to "?" or "⚠"; an empty string clears it, e.g. "⚠".
            cursor: Set the plan's you-are-here pointer to a live node handle; an empty string clears it, e.g. "pe90".
            base_sha: The content hash this text edit was made against; a stale hash is refused, e.g. "3f9a2c1b4e7d".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The edited, moved or marked node handle, or the new cursor target.

        Example:
            create {"path": "plan/edit", "id": "pe90", "status": "wip"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: str | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-retire one plan node; a plan slug is not a delete target.

        Args:
            id: The node handle to retire, e.g. "pe90".
            mode: For a node with children, "promote" lifts the children or "cascade" retires them too, e.g. "promote".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The retired node handle; the node remains recoverable as a soft delete.

        Example:
            destroy {"path": "plan/delete", "id": "pe90", "mode": "promote"}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: Literal["add", "remove"] | None = None,
        target: str | None = None,
        rel: str | None = None,
    ) -> str:
        """Place a plan in a folder or edit an explicit related-to edge.

        rel is required: only "parent" and "related-to" are accepted.

        Args:
            id: The plan slug, e.g. "nanotrans-plan".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: The folder or other ref to link to, as a handle or kind:id, e.g. "folder:7".
            rel: Required. "parent" places the plan in a folder (target "folder:7"); "related-to" adds or removes a mention edge to any ref, e.g. "parent".

        Returns:
            How many links were added or removed.

        Example:
            create {"path": "plan/link", "id": "nanotrans-plan", "target": "folder:7", "rel": "parent"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

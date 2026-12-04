"""The ``make`` kind: assembly and synthesis order trees.

Delegates to ``precis.handlers.make.MakeHandler`` through the host
(``call.verb``); nothing here reads the store.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "make"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Make(Plugin):
    """Assembly procedures: ordered steps, conditions, links to design blocks."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: Literal["links"] | None = None,
        limit: Any | None = None,
        cursor: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """List make trees, render one ordered procedure, or read one step.

        Step handles are `mk<N>`. The whole tree shows status, condition
        metadata, and the design blocks aligned to each step.

        Args:
            id: The make-tree slug or one step handle, e.g. "crane-assembly" or "mk42".
            view: "links" is the tree's link graph; omit it for the step tree.
            limit: With view "links", how many rows at most, e.g. 20.
            cursor: With view "links", continue at the cursor the previous page printed, e.g. "out:812".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood around one ref or step; a rung of the fisheye ladder, e.g. "fisheye".

        Returns:
            The make-tree list, the ordered step tree, one step's text and conditions, or the links table.

        Example:
            get {"path": "make/get", "id": "crane-assembly"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        text: str | dict[str, str] | None = None,
        title: str | None = None,
        at: dict[str, Any] | None = None,
        status: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a make tree, or add a step to an existing tree.

        A new slug creates the tree; `text` on the same call seeds its first
        step. For an existing tree, non-empty `text` is required. `id` is required.

        Args:
            id: The make-tree slug, new or existing, e.g. "crane-assembly".
            text: The step text, e.g. "press bearing into bore". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            title: The title of a newly created tree (default: the slug); ignored for an existing tree, e.g. "crane assembly order".
            at: Where the step goes: {"first": true}, {"last": true}, {"into": "mk40"}, {"before": "mk42"} or {"after": "mk42"}, e.g. {"after": "mk42"}.
            status: Initial step state: "open", "wip" or "done"; applies only to a step, e.g. "open".
            meta: Step conditions such as fixture, torque, reagent or temperature, as a JSON object, e.g. {"fixture": "arbor press"}.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created tree's root handle, or the handles of the added steps.

        Example:
            create {"path": "make/put", "id": "crane-assembly", "title": "crane assembly order", "text": "press bearing into bore", "meta": {"fixture": "arbor press"}}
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
        base_sha: str | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Rewrite, move or mark one assembly step.

        Give one of text, move or status; if several are given, move wins, then status.

        Args:
            id: The step handle to edit; a tree slug is refused, e.g. "mk42".
            text: Replacement step text; it must be non-empty, e.g. "press bearing into bore with arbor press". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            move: Where the step goes, as for put's at: first, last, into, before or after, e.g. {"after": "mk43"}.
            status: Set the step state to "open", "wip" or "done"; an empty string clears it back to open, e.g. "wip".
            base_sha: With text, the content hash the edit was made against; a stale hash is refused, e.g. "3f9a2c1b4e7d".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The edited, moved or marked step handle.

        Example:
            create {"path": "make/edit", "id": "mk42", "status": "wip"}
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
        """Soft-retire one step, or a whole make tree by slug.

        Args:
            id: The step handle `mk<N>` or the tree slug, e.g. "mk42".
            mode: Required for a step with children: "promote" lifts them or "cascade" retires them too, e.g. "promote".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The retired step handle or tree slug; the delete is soft and recoverable.

        Example:
            destroy {"path": "make/delete", "id": "mk42", "mode": "promote"}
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
        """Place a make tree in a folder, unfile it, or drop a related-to edge.

        Design-to-step `made-by` alignment is written from the design side,
        not by this action.

        Args:
            id: The make-tree slug, e.g. "crane-assembly".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: The folder, or with mode "remove" and rel "related-to" the linked ref, as a handle or kind:id; mode "remove" with rel "parent" unfiles the tree, e.g. "folder:7".
            rel: Required: "parent" for folder placement, or "related-to" with mode "remove"; anything else is refused, e.g. "parent".

        Returns:
            The placement acknowledgement or how many links were removed.

        Example:
            create {"path": "make/link", "id": "crane-assembly", "target": "folder:7", "rel": "parent"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

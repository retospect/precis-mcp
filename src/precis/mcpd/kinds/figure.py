"""The ``figure`` kind: an interactive SVG canvas.

Delegates to ``precis.handlers.figure.FigureHandler`` through the host
(``call.verb``); nothing here reads the store.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "figure"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Figure(Plugin):
    """SVG canvases: source, shared vocabulary, private notes, element bindings."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        view: Literal["links", "log", "raw", "lints"] | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        meta_key: str | None = None,
        of_kind: str | None = None,
        offset: int | None = None,
        rel: str | None = None,
        source: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """List figures, render one canvas and its documents, or read one node.

        Node handles are `fn<N>`; a node read pages by `offset` when it is too
        large. Inspection views apply to the owning slug, never to one node, and need an id.
        An argument for a view other than the one given is refused.

        Args:
            id: The figure slug or `fg<N>` ref handle, or one `fn<N>` node handle, e.g. "mascot" or "fn42".
            view: "links", "log", "raw" or "lints"; omit it for the canvas render.
            cursor: With view "links", continue at the cursor the previous page printed, e.g. "out:812".
            limit: With view "links" or "log", how many rows at most; "log" defaults to 50, e.g. 20.
            meta_key: With view "raw", show only this whole field of the ref's meta, e.g. "viewbox".
            of_kind: With view "links", only links to refs of this kind, e.g. "memory".
            offset: With view "lints" or a node handle, the zero-based character offset to continue from, e.g. 4000.
            rel: With view "links", only links of this relation, e.g. "depicts".
            source: With view "log", only events from this source, e.g. "mcp".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood around the ref instead of its page, e.g. "fisheye".

        Returns:
            The figure list, lint preview plus SVG source and document sections, one node page, or the selected inspection view.

        Example:
            get {"path": "figure/get", "id": "mascot"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        title: str | None = None,
        project: str | int | None = None,
        viewbox: Any | None = None,
        text: str | dict[str, str] | None = None,
        vocab: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create an empty or seeded SVG canvas under a new slug.

        Args:
            id: The new figure slug; required, and it must not already exist, e.g. "mascot".
            title: The figure's short title, one line; default is the slug, e.g. "Mascot".
            project: An existing project todo to link the figure to, e.g. 412.
            viewbox: Canvas frame as "x y width height" or four numbers, width and height positive; an invalid one falls back to the default frame, e.g. "0 0 256 256".
            text: The initial SVG source, refused if invalid; when it declares its own viewBox, that frame wins, e.g. "<svg viewBox=\"0 0 256 256\"><circle id=\"eye\" cx=\"128\" cy=\"128\" r=\"40\"/></svg>". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            vocab: Initial shared vocabulary, the human-facing meaning of shapes and colours, e.g. "green circles are foos".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The new figure handle, its canvas dimensions, and any project link.

        Example:
            create {"path": "figure/put", "id": "mascot", "title": "Mascot", "viewbox": "0 0 256 256"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        text: str | dict[str, str] | None = None,
        vocab: str | None = None,
        notes: str | None = None,
        viewbox: Any | None = None,
        base_sha: str | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Replace a figure's SVG, vocabulary, notes, or canvas frame.

        One call edits one axis; if several are given only the first of viewbox, vocab,
        notes, text is applied. `id` may be the slug or any node handle in the
        figure; the write still applies to the owning figure.

        Args:
            id: The figure slug, ref handle, or a node handle inside it, e.g. "mascot".
            text: Complete replacement SVG source, e.g. "<svg viewBox=\"0 0 256 256\"><circle id=\"eye\" cx=\"128\" cy=\"128\" r=\"40\"/></svg>". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            vocab: Complete replacement shared vocabulary; it must be non-empty, e.g. "green circles are foos".
            notes: Complete replacement implementation notes, the model's private design log; must be non-empty, e.g. "left eye uses id=eye-left".
            viewbox: Replacement canvas frame as "x y width height" or four numbers, e.g. "0 0 512 384".
            base_sha: With text, vocab or notes, the content hash the edit was made against; a stale hash is refused, e.g. "3f9a2c1b4e7d".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Which document or frame was updated, plus the lint count after an SVG replacement.

        Example:
            create {"path": "figure/edit", "id": "mascot", "viewbox": "0 0 512 384"}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-retire a whole figure; individual nodes are not delete targets.

        Args:
            id: The figure slug or ref handle, e.g. "mascot".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The retired figure slug; it remains recoverable as a soft delete.

        Example:
            destroy {"path": "figure/delete", "id": "mascot"}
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
        element: str | None = None,
    ) -> str:
        """Bind an SVG element to its depicted chunk, or place/embed the figure.

        `element` selects element binding. Without it, `rel` is required and selects folder
        placement or embedding into a draft figure chunk.

        Args:
            id: The figure slug or ref handle, e.g. "mascot".
            mode: "add" makes the link (the default); "remove" unbinds elements or placement, but a figure-in embedding is add-only.
            target: For a binding, the chunk handle the element depicts (required to add; with "remove" it narrows which binding goes); for placement or embedding, the folder or draft figure chunk, e.g. "dc42".
            rel: "parent" for folder placement or "figure-in" to embed in a draft figure chunk; omit it for element binding, e.g. "parent".
            element: The stable SVG element id to bind or unbind, e.g. "left-eye".

        Returns:
            The binding, embedding or placement acknowledgement; removal reports how many edges went away.

        Example:
            create {"path": "figure/link", "id": "mascot", "element": "left-eye", "target": "dc42"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

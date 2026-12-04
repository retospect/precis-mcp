"""The ``mermaid`` kind: mermaid diagrams drawn with the model.

Delegates to ``precis.handlers.mermaid.MermaidHandler`` through the host
(``call.verb``); nothing here reads the store.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "mermaid"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Mermaid(Plugin):
    """Mermaid diagrams: source, shared vocabulary, notes, node bindings."""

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
        """List mermaids, render one diagram and documents, or read one node.

        Node handles are `mn<N>`; a node read pages by `offset` when it is too
        large. Inspection views apply to the owning slug, never to one node, and need an id.
        An argument for a view other than the one given is refused.

        Args:
            id: The mermaid slug or `mm<N>` ref handle, or one `mn<N>` node handle, e.g. "precis-flow" or "mn42".
            view: "links", "log", "raw" or "lints"; omit it for the diagram render.
            cursor: With view "links", continue at the cursor the previous page printed, e.g. "out:812".
            limit: With view "links" or "log", how many rows at most; "log" defaults to 50, e.g. 20.
            meta_key: With view "raw", show only this whole field of the ref's meta, e.g. "render".
            of_kind: With view "links", only links to refs of this kind, e.g. "draft".
            offset: With view "lints" or a node handle, the zero-based character offset to continue from, e.g. 4000.
            rel: With view "links", only links of this relation, e.g. "depicts".
            source: With view "log", only events from this source, e.g. "mcp".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood around the ref instead of its page, e.g. "fisheye".

        Returns:
            The mermaid list, lint preview plus source and document sections, one node page, or the selected inspection view.

        Example:
            get {"path": "mermaid/get", "id": "precis-flow"}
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
        """Create an empty or seeded mermaid diagram under a new slug.

        Mermaid auto-layout has no canvas frame: `viewbox` is accepted by the
        shared call shape but ignored here.

        Args:
            id: The new mermaid slug; required, and it must not already exist, e.g. "precis-flow".
            title: The diagram's short title, one line; default is the slug, e.g. "Precis request flow".
            project: An existing project todo to link the diagram to, e.g. 412.
            viewbox: Ignored because mermaid has no fixed canvas; omit it, e.g. "0 0 256 256".
            text: The initial mermaid source, refused if invalid; omit it for a starter flowchart, e.g. "flowchart LR; ingest-->store; store-->answer". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            vocab: Initial shared vocabulary, the human-facing meaning of the diagram, e.g. "green nodes are trusted services".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The new mermaid handle and any project link.

        Example:
            create {"path": "mermaid/put", "id": "precis-flow", "title": "Precis request flow", "text": "flowchart LR; ingest-->store; store-->answer"}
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
        """Replace a mermaid's source, shared vocabulary, or implementation notes.

        One call edits one axis; if several are given only the first of vocab, notes,
        text is applied. `id` may be the slug or any node handle in the
        diagram; the write still applies to the owning diagram.

        Args:
            id: The mermaid slug, ref handle, or a node handle inside it, e.g. "precis-flow".
            text: Complete replacement mermaid source, e.g. "flowchart LR; ingest-->store; store-->answer". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            vocab: Complete replacement shared vocabulary; it must be non-empty, e.g. "green nodes are trusted services".
            notes: Complete replacement implementation notes, the model's private design log; must be non-empty, e.g. "node store represents persistence".
            viewbox: Mermaid has no viewBox; any value here is refused, so omit it, e.g. "0 0 256 256".
            base_sha: The content hash the edit was made against; a stale hash is refused, e.g. "3f9a2c1b4e7d".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Which document was updated, plus the lint count after a source replacement.

        Example:
            create {"path": "mermaid/edit", "id": "precis-flow", "vocab": "green nodes are trusted services"}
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
        """Soft-retire a whole mermaid diagram; individual nodes are not targets.

        Args:
            id: The mermaid slug or ref handle, e.g. "precis-flow".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The retired mermaid slug; it remains recoverable as a soft delete.

        Example:
            destroy {"path": "mermaid/delete", "id": "precis-flow"}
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
        """Bind a diagram node to its depicted chunk, or place/attach the mermaid.

        `element` selects node binding. Without it, `rel` is required and selects folder
        placement or attachment to a draft chunk.

        Args:
            id: The mermaid slug or ref handle, e.g. "precis-flow".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: For a binding, the chunk handle the node depicts (required to add; with "remove" it narrows which binding goes); for placement or attachment, the folder or draft chunk, e.g. "dc42".
            rel: "parent" for folder placement or "mermaid-of" to attach to a draft chunk; omit it for node binding, e.g. "mermaid-of".
            element: The stable mermaid node id to bind or unbind, e.g. "store".

        Returns:
            The binding, attachment or placement acknowledgement; removal reports how many edges went away.

        Example:
            create {"path": "mermaid/link", "id": "precis-flow", "element": "store", "target": "dc42"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

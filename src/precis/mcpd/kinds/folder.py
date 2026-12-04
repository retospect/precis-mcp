"""precis.handlers.folder.FolderHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "folder"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Folder(Plugin):
    """Folders: single-parent containers for authored artifacts such as drafts and structures."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['tree', 'links', 'log', 'raw'] accepted=['links', 'log', 'raw', 'tree'] skills=['tree']
        view: str | None = None,
        q: str | None = None,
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
        """Read one folder, the whole folder index, or a graph view of it.

        With no id the answer is every live folder nested; an id selects one folder.

        Args:
            id: One folder as a number, folder:<id> or fo<N> handle (a list is refused); "/recent"
                and "/tree" list folders, "/links" lists links with missing reasons, e.g. "fo12".
            view: "tree" renders the folder's whole subtree (needs id); "links", "dependants",
                "log", "raw", "history", "diff", "meta", "tags", "retired" and "full" read one
                folder, e.g. "tree".
            q: Find this text in one folder's stored text; requires a single id, e.g. "mounting
                plate".
            of_kind: With view "links", only links to refs of this kind, e.g. "draft".
            rel: With view "links", only links of this relation, e.g. "related-to".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g.
                "out".
            since: With view "diff", the content hash to compare from, e.g. "9f4c2a".
            closed_since: Not meaningful for folder, which has no closure state; omit, e.g.
                "2026-11-20".
            closed_until: Not meaningful for folder, which has no closure state; omit, e.g.
                "2026-12-01".
            meta_key: With view "raw", show only this one meta field, whole, e.g. "workspace".
            depth: With view "dependants", how many link steps to walk, e.g. 2.
            limit: With view "dependants" or the missing-reason queue, the maximum rows, e.g.
                20.
            cursor: Continue a dependants or missing-reason page at the cursor its previous
                answer printed, e.g. "eyJvZmZzZXQiOjIwfQ".
            reason: With view "links" or id "/links", "missing" lists links whose reason is
                missing, e.g. "missing".
            relation: In the missing-reason link queue, only this relation, e.g. "part-of".
            src_kind: In the missing-reason link queue, only links from this kind, e.g. "draft".
            dst_kind: In the missing-reason link queue, only links to this kind, e.g.
                "structure".
            include_structural: In the missing-reason link queue, also include structural and
                system provenance links.
            count: In the missing-reason link queue, give only the number of matching links.
            space: In the missing-reason link queue, only refs carrying this SPACE value, e.g.
                "repo-dev".
            under: In the missing-reason link queue, only refs in the subtree below this ref,
                e.g. "me568215".
            endpoint: Which end of a link kind and space filters apply to: "src", "dst" or
                "either", e.g. "src".
            tag_prefixes: Accepted by the shared read surface as comma-separated tag axes;
                folder reads have no batch rows for it to affect, e.g. "thread,fix".
            event_id: With view "log" and one id, read this one event in full, e.g. 1204.
            payload_offset: With event_id, the character offset where the event payload read
                starts, e.g. 4000.
            max_bytes: The byte budget for a batch read; folder does not accept id lists, so it
                has no batch read, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the graph neighbourhood instead of the plain page; a fisheye rung, e.g.
                "fisheye+1hop".

        Returns:
            The folder path and contents, the folder index, or the requested view.
            Folder handles are fo<N>.

        Example:
            get {"path": "folder/get", "id": 12, "view": "tree"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        # views: spec=['tree', 'links', 'log', 'raw'] accepted=['links', 'log', 'raw', 'tree'] skills=[]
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
        """Search folders by name, or list them with tag and time filters.

        Folder search reads folder names; q, tags or link is required unless another
        listing filter applies.

        Args:
            view: "count" gives filtered totals, "ids" bare handles, "list" one-line rows; omit
                it for ranked hits, e.g. "list".
            q: Text to find in folder names, e.g. "Hardware".
            mode: Search mode: hybrid, lexical, semantic or verbatim.
            status: Only folders with this STATUS tag value, e.g. "open".
            tags: Only folders carrying these tags, each plain or AXIS:value, e.g.
                ["SPACE:repo-dev"].
            link: Only folders linked to this ref, as a handle or kind:id, e.g.
                "draft:hydrant-note".
            page_size: How many results at most on one page, up to 100, e.g. 20.
            page: Which page of the results, counting from 1, e.g. 2.
            sort: Always refused for folder; omit, e.g. "recency".
            group_by: With view "count", what to count by: state, meta.<key> or tag:<axis>,
                comma-separated, e.g. "state".
            agg: With view "count" and group_by, average, sum, minimum or maximum of a meta key,
                e.g. "avg:meta.cost".
            since: On a queryless listing or count, only folders created after this date or
                span, e.g. "30d".
            until: On a queryless listing or count, only folders created before this date or
                span, e.g. "2026-12-01".
            closed_since: On a queryless listing or count, only folders closed after this date
                or span, e.g. "30d".
            closed_until: On a queryless listing or count, only folders closed before this date
                or span, e.g. "2026-12-01".
            exclude_ref_ids: Refs to leave out of the results, by number, e.g. [12, 13].
            semantic_exclude_ref_ids: Refs to leave out of the semantic candidate leg, by
                number, e.g. [12, 13].
            include_ref_ids: Only these refs may appear in the results, by number, e.g. [12,
                13].
            chunk_scope: Which text scope a body-chunk kind searches; folder search is
                title-only, so it has no effect, e.g. "title".
            include_speculative: Include speculative text in body-chunk searches; folder search
                is title-only, so it has no effect.
            id_min: Only refs whose number is at least this, e.g. 1000.
            id_max: Only refs whose number is at most this, e.g. 2000.
            project: Not accepted: only gripe carries a project axis, e.g. "precis".
            tag_prefixes: Tag axes to show as row chips, comma-separated, e.g. "thread,fix".
            offset: Continuation for queryless gripe exports; folder search refuses it, e.g. 0.
            comments: Comment count for queryless gripe exports; folder search refuses it, e.g.
                5.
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
            Ranked folder rows or the requested compact/count view, with fo<N> handles.

        Example:
            search {"q": "Hardware", "t": "folder"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: str | None = None,
        text: str | dict[str, str] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        auto_refresh_days: int | None = None,
        idem_key: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a folder named by text.

        put only creates: rename with edit, and nest the new folder with
        link(rel="parent").

        Args:
            id: Must be omitted; folder ids are assigned on creation and an id here is refused,
                e.g. "12".
            mode: Must be omitted; the legacy mutating put modes are refused, e.g. "replace".
            text: The folder name, e.g. "Hardware". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            tags: Tags to put on the new folder, each plain or AXIS:value, e.g.
                ["SPACE:repo-dev"].
            untags: Must be omitted; a create has no existing tags to remove, e.g.
                ["STATUS:open"].
            link: A ref to link the new folder to at creation, as a handle or kind:id, e.g.
                "draft:hydrant-note".
            unlink: Must be omitted; a create has no existing links to remove, e.g.
                "draft:hydrant-note".
            rel: The relation for link; needs link, e.g. "related-to".
            auto_refresh_days: After how many days the folder is due for a fresh look, e.g. 30.
            idem_key: A caller key whose retry returns the first folder instead of creating a
                duplicate, e.g. "hardware-folder:1".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            A creation acknowledgement naming the new folder's fo<N> handle, with
            follow-up calls.

        Example:
            create {"path": "folder/put", "text": "Hardware"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        text: str | dict[str, str] | None = None,
        dry_run: bool | str | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Rename a folder without moving its contents.

        text is required; children keep pointing at the folder id, not at its name.

        Args:
            id: The folder as a number, folder:<id> or fo<N> handle; a list gives each the same
                new name, e.g. "fo12".
            text: The new folder name, e.g. "Hardware prototypes". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            dry_run: Preview the rename and write nothing, e.g. true.
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The old and new names, or the dry-run preview.

        Example:
            create {"path": "folder/edit", "id": 12, "text": "Hardware prototypes"}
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
        """Soft-delete an empty folder.

        The delete refuses while live contents remain; move or unfile them first.

        Args:
            id: The folder as a number, folder:<id> or fo<N> handle, e.g. "fo12".
            reason: Why the folder is deleted, kept with the tombstone, e.g. "superseded by
                project workspace".
            dry_run: Preview the delete and its dependants without writing.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion acknowledgement, or the dry-run dependants preview.

        Example:
            destroy {"path": "folder/delete", "id": 12, "dry_run": true}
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
        """Add or remove tags on a folder.

        At least one of add or remove is required; folder takes one id per call.

        Args:
            id: The folder as a number, folder:<id> or fo<N> handle, e.g. "fo12".
            add: Tags to add, e.g. ["SPACE:repo-dev"].
            remove: Tags to remove, e.g. ["SPACE:old"].
            reason: Why the tags change, kept in the folder's event log, e.g. "folder review".

        Returns:
            How many tags were added and removed.

        Example:
            create {"path": "folder/tag", "id": 12, "add": ["SPACE:repo-dev"]}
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
        """Link a folder to another entity, or nest it in a parent folder.

        rel="parent" writes single-parent folder placement, not a normal edge;
        mode="remove" unfiles it.

        Args:
            id: The child/source folder as a number, folder:<id> or fo<N> handle, e.g. "fo13".
            mode: "add" creates the link or placement (the default); "remove" deletes it.
            target: The target as a handle or kind:id; with rel "parent", the parent folder,
                e.g. "folder:12".
            rel: The relation; use "parent" to nest the folder, otherwise a normal relation such
                as "related-to", e.g. "parent".
            meta: Edge metadata is not accepted for an ordinary folder link and placement
                ignores it, e.g. {"note": "checked"}.
            reason: Edge reasons are not accepted for an ordinary folder link and placement
                ignores them, e.g. "classification review".

        Returns:
            Confirmation of the added or removed link or placement.

        Example:
            create {"path": "folder/link", "id": 13, "target": "folder:12", "rel": "parent"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

"""precis.handlers.taxon.TaxonHandler"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "taxon"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Taxon(Plugin):
    """Taxon."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['children', 'facets', 'links', 'meta', 'path']
        view: str | None = None,
        q: str | None = None,
        sort: str | None = None,
        cross: list[str] | None = None,
        under: str | int | None = None,
        since: str | int | None = None,
        days: str | int | None = None,
        of_kind: str | None = None,
        rel: str | None = None,
        direction: str | None = None,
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
        endpoint: str | None = None,
        tag_prefixes: str | None = None,
        event_id: int | str | None = None,
        payload_offset: int | str | None = None,
        max_bytes: int | str | None = None,
        ring: dict[str, Any] | None = None,
        context: int | None = None,
        extent: str | None = None,
    ) -> str:
        """Read one taxon node, a taxonomy queue, or a graph view of it.

        A node id is numeric, a tn handle, or a slash path such as measurand/temperature.

        Args:
            id: The node: numeric id, tn handle, or slash path; a list reads several nodes.
                Omit it for the newest nodes, or give "/unrooted" (reach no start node),
                "/unmapped" (legacy nodes without a dimension) or "/coverage", e.g.
                "measurand/temperature".
            view: "path" chains to root nodes, "facets" counts instances by axis, "children"
                lists direct children, "meta" tabulates node fields, or a generic
                links/log/raw/history/diff/retired/tags/full view, e.g. "path".
            q: Text to find inside one node; requires id, e.g. "activation energy".
            sort: With view "facets", the ordering: "split" (default), "recent", "evidence",
                "name" or "gap", e.g. "gap".
            cross: With view "facets" and sort "gap", the two axes to cross, e.g. ["method",
                "object"].
            under: With view "meta", walk descendants below this node, excluding the node
                itself, e.g. "measurand".
            since: With view "diff", the content hash to compare from, e.g. "9f4c2a".
            days: With id "/coverage", the review window in days, e.g. 30.
            of_kind: With view "links", only links to refs of this kind, e.g. "finding".
            rel: With view "links", only this relation, e.g. "specialises".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g.
                "out".
            closed_since: Refused on a taxon get (no closure list); use search's closed_since,
                e.g. "2026-11-20".
            closed_until: Refused on a taxon get (no closure list); use search's closed_until,
                e.g. "2026-12-01".
            meta_key: With view "raw", show only this one meta field, whole, e.g. "definition".
            depth: With view "dependants", how many link steps to walk, e.g. 2.
            limit: With view "dependants" or the missing-reason queue, the most rows to
                return, e.g. 20.
            cursor: Continue a dependants or missing-reason read at the cursor its previous
                answer printed, e.g. "eyJvZmZzZXQiOjIwfQ".
            reason: With view "links" or id "/links", "missing" lists links whose reason is
                missing, e.g. "missing".
            relation: In the missing-reason link queue, only this relation, e.g. "part-of".
            src_kind: In the missing-reason link queue, only links from this kind, e.g.
                "memory".
            dst_kind: In the missing-reason link queue, only links to this kind, e.g. "finding".
            include_structural: In the missing-reason queue, also show structural relations and
                system provenance links, normally hidden.
            count: In the missing-reason queue, give only the number of rows.
            space: In the missing-reason queue, only refs carrying this SPACE value, e.g. "repo-dev".
            endpoint: Which end of a link kind and space filters apply to: "src", "dst" or
                "either", e.g. "src".
            tag_prefixes: Tag axes to show as row chips, comma-separated, e.g. "thread,fix".
            event_id: With view "log", read this one event in full, e.g. 1204.
            payload_offset: With event_id, the character offset where the event payload read
                starts, e.g. 4000.
            max_bytes: The byte budget after which a batch read pages its answer, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the graph neighbourhood instead of the plain page; a fisheye rung, e.g.
                "fisheye+1hop".

        Returns:
            The node card with definition, status, dimension, parents and children; or the requested view. Handles are tn<N>.

        Example:
            get {"path": "taxon/get", "id": "measurand/temperature", "view": "path"}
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
        under: str | int | list[str] | None = None,
        axis: str | None = None,
        depth: int | None = None,
        page_size: int | None = None,
        page: int | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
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
        """Search taxon nodes by name, definition and alias text.

        under, axis and depth are the taxonomy subtree controls; axis and depth need under.

        Args:
            view: Result shape: "count" for facet counts, "meta" for meta keys, "tags" for tag
                counts, "ids" or "list" for compact rows, e.g. "list".
            q: Words matched against the node name and definition, lexically and by meaning,
                e.g. "calorimetry".
            mode: Matching leg to use; hybrid is the default.
            under: One taxonomy node whose descendants are listed or used to bound q; never a
                list here, e.g. "measurand/temperature".
            axis: With under, follow only specialises edges carrying this axis label, e.g.
                "method".
            depth: With under, descend at most this many hops; omit for unbounded, e.g. 2.
            page_size: How many results on one page, at most 100, e.g. 20.
            page: Which page of results, counting from 1, e.g. 2.
            status: Only nodes with this STATUS tag value, e.g. "open".
            tags: Only nodes carrying these tags, each a plain tag or AXIS:value, e.g.
                ["SPACE:repo-dev"].
            link: Only nodes linked to this ref, as a handle or kind:id, e.g. "me47".
            sort: Refused on taxon: it has no browse sort, e.g. "recency".
            group_by: With view "count", facet dimension: state, meta.<key> or tag:<axis>,
                comma-separated or a list, e.g. "state".
            agg: With view "count" and group_by, an aggregate over a meta key, e.g.
                "avg:meta.cost".
            since: On a queryless listing or count, only nodes created after this date or span,
                e.g. "30d".
            until: On a queryless listing or count, only nodes created before this date or span,
                e.g. "2026-12-01".
            closed_since: On a queryless listing or count, only nodes closed after this time,
                e.g. "2026-11-20".
            closed_until: On a queryless listing or count, only nodes closed before this time,
                e.g. "2026-12-01".
            exclude_ref_ids: Numeric ref ids to leave out, e.g. [12, 13].
            semantic_exclude_ref_ids: Numeric ref ids to leave out of the meaning-based search
                leg only, e.g. [12, 13].
            include_ref_ids: Only these numeric ref ids may appear, e.g. [12, 13].
            chunk_scope: Which indexed text may match: "title" for card/title text or "body" for
                body chunks, e.g. "title".
            include_speculative: Also search text marked speculative; taxon cards are not body-
                chunk prose, so this usually changes nothing.
            id_min: Only nodes whose numeric id is at least this, e.g. 1000.
            id_max: Only nodes whose numeric id is at most this, e.g. 2000.
            project: Not accepted on taxon; only gripe has a project axis, e.g. "precis".
            tag_prefixes: Tag axes to show as row chips, comma-separated, e.g. "thread,fix".
            offset: Not accepted on taxon; this continuation belongs to queryless gripe exports,
                e.g. 0.
            comments: Not accepted on taxon; this selector belongs to queryless gripe exports,
                e.g. 5.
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
            Ranked matching nodes, or descendants ordered by depth then name. Exact name or alias matches lead page one.

        Example:
            search {"q": "calorimetry", "t": "taxon", "under": "measurand", "depth": 2}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: str | None = None,
        title: str | None = None,
        body: str | None = None,
        text: str | dict[str, str] | None = None,
        dedup: bool | None = None,
        auto_refresh_days: int | None = None,
        meta: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        idem_key: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a taxon node, or merge it into an existing duplicate.

        Write text as "<name> — <definition>"; likely duplicates are refused unless dedup is false.

        Args:
            id: Rejected: put only creates a node, so omit this, e.g. "tn12".
            mode: Rejected: put only creates a node, so omit this, e.g. "replace".
            title: The node name when supplying name and definition separately, e.g. "faradaic
                efficiency".
            body: The definition paired with title, e.g. "the fraction of charge that goes to
                the product".
            text: The node as "<name> — <definition>", e.g. "faradaic efficiency — the fraction
                of charge that goes to the product". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            dedup: Set false to mint despite a duplicate or near-sibling refusal; omit for the
                check.
            auto_refresh_days: Days after which the node is due for review, e.g. 30.
            meta: Node keys such as dimension_kind (si, currency, count, dimensionless, scale,
                categorical; si needs si_vector), canonical_unit, aliases, includes, excludes or
                pointer; unknown keys are refused, e.g. {"aliases": ["FE"]}.
            tags: Tags to place on the new node, e.g. ["SPACE:repo-dev"].
            untags: Rejected on creation: there are no old tags to remove, e.g. ["STATUS:open"].
            link: Parent node for a create-time specialises edge, as an id or kind:id, e.g.
                "taxon:12".
            unlink: Rejected on creation: there is no old link to remove, e.g. "taxon:12".
            rel: Relation for the create-time link, normally "specialises", e.g. "specialises".
            idem_key: Caller key that makes a retried create return the first node instead of a
                copy, e.g. "taxonomy-fe-2026-12".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The new node confirmation and its tn<N> id, or an existing-node refusal naming the candidate.

        Example:
            create {"path": "taxon/put", "text": "faradaic efficiency — the fraction of charge that goes to the product", "meta": {"dimension_kind": "dimensionless", "aliases": ["FE"]}, "link": "taxon:12", "rel": "specialises"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: str | None = None,
        meta: dict[str, Any] | None = None,
        text: str | dict[str, str] | None = None,
        dedup: bool | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Edit a taxon node's definition, parentage, structure, merge target or metadata.

        Pass meta, not text; name, status, dimension kind and contract are not editable here.

        Args:
            id: The node to edit: numeric id, tn handle or slash path, e.g. "tn12".
            mode: Only the default find-replace spelling is accepted; normally omit it, e.g.
                "find-replace".
            meta: Keys to patch: definition, aliases, includes, excludes, sign_convention,
                difference, pointer, and canonical_unit or display_unit while no measure
                uses the node; any other key is refused, e.g. {"excludes": ["yield (see tn7)"]}.
            text: Rejected: taxon edit patches meta rather than body text, e.g. "a replacement
                definition". Or {"$ref": "<handle>"} to write the text of that ref or chunk.
            dedup: Set false to override the duplicate and sibling checks caused by a changed
                definition or aliases.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation with the node handle and the meta keys changed.

        Example:
            create {"path": "taxon/edit", "id": "tn12", "meta": {"definition": "the fraction of charge that goes to the desired product", "excludes": ["current efficiency (see tn7)"]}}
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
        """Retire a taxon node after checking what depends on it.

        The row is retained as a tombstone; use dry_run first when dependants matter.

        Args:
            id: The node to delete, by numeric id or tn handle, e.g. "tn12".
            reason: Why the node is deleted, retained in its audit event, e.g. "duplicate of
                tn7".
            dry_run: Preview the deletion and dependants without writing.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Deletion confirmation for the node, or the dry-run preview.

        Example:
            destroy {"path": "taxon/delete", "id": "tn12", "reason": "duplicate of tn7", "dry_run": true}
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
        """Add or remove tags on a taxon node.

        At least one of add or remove is required.

        Args:
            id: The node or nodes to tag: numeric id, tn handle, or a list of them, e.g. "tn12".
            add: Tags to add, each a plain tag or AXIS:value, e.g. ["SPACE:repo-dev"].
            remove: Tags to remove, e.g. ["STATUS:open"].
            reason: Why the tag change is made, kept with the change, e.g. "vocabulary cleanup".

        Returns:
            Confirmation of the tag changes; batch calls report the batch outcome.

        Example:
            create {"path": "taxon/tag", "id": "tn12", "add": ["SPACE:repo-dev"]}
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
        """Link a taxon node to another entity, usually its broader parent.

        For a hierarchy edge link the narrower node to the broader target; meta.axis labels that edge.

        Args:
            id: The child/source node, by numeric id or tn handle, e.g. "tn40".
            mode: "add" creates the edge (the default); "remove" deletes it.
            target: The parent/target node as kind:id or a taxon path, e.g.
                "taxon:measurand/temperature".
            rel: The relation, normally "specialises" for child to parent, e.g. "specialises".
            meta: Edge metadata when adding; axis must be a non-empty string, e.g. {"axis":
                "composition"}.
            reason: Why the edge is added or removed, stored as edge metadata, e.g.
                "classification review".

        Returns:
            Confirmation of the added or removed edge.

        Example:
            create {"path": "taxon/link", "id": "tn40", "target": "taxon:12", "rel": "specialises", "meta": {"axis": "composition"}}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

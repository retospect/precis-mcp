"""precis.handlers.alias.AliasHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "alias"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Alias(Plugin):
    """Alias (bidirectional map)."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=['full', 'raw'] skills=[]
        view: str | None = None,
        q: str | None = None,
        scope: str | None = None,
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
        """Look up alias pairs from either side, or read one pair by its handle.

        A plain string is an exact lookup, not a substring search; no id lists the
        newest live pairs.

        Args:
            id: Either side of the pair, an as<N> handle or numeric id, "/recent" or "/stale"; a
                list repeats the lookup per element, e.g. "sciadv-aeg5791".
            view: "raw" or "full" reads one pair; with an as<N> id the generic
                links/log/history/diff/retired/meta/tags views also apply, e.g. "raw".
            q: Not used by the exact side lookup; use the search action for substrings, e.g.
                "crossref".
            scope: With a side lookup, only pairs in exactly this scope match, e.g. "url".
            of_kind: With view "links" on one pair, only links to refs of this kind, e.g.
                "gripe".
            rel: With view "links" on one pair, only links of this relation, e.g. "related-to".
            direction: With view "links", which edges to show: "out", "in" or "both", e.g.
                "out".
            since: With view "diff" on one pair, the content hash to compare from, e.g.
                "9f4c2a".
            closed_since: Only for a paged closure list; alias has no paged list view that
                accepts it, e.g. "2026-11-20".
            closed_until: Only for a paged closure list; alias has no paged list view that
                accepts it, e.g. "2026-12-01".
            meta_key: Accepted by the shared surface but not used: alias view "raw" is its
                own pair rendering, e.g. "alias".
            depth: With view "dependants" on one pair, how many link steps to walk, e.g. 2.
            limit: With view "dependants" or the missing-reason queue, the maximum rows, e.g.
                20.
            cursor: Continue a dependants or missing-reason page at the cursor its previous
                answer printed, e.g. "eyJvZmZzZXQiOjIwfQ".
            reason: With view "links" on one pair, "missing" lists its links whose reason is
                missing; id "/links" is not an alias list view, e.g. "missing".
            relation: In the missing-reason link queue, only this relation, e.g. "part-of".
            src_kind: In the missing-reason link queue, only links from this kind, e.g. "paper".
            dst_kind: In the missing-reason link queue, only links to this kind, e.g. "alias".
            include_structural: In the missing-reason link queue, also include structural and
                system provenance links.
            count: In the missing-reason link queue, give only the number of matching links.
            space: In the missing-reason link queue, only refs carrying this SPACE value, e.g.
                "repo-dev".
            under: In the missing-reason link queue, only refs in the subtree below this ref,
                e.g. "me568215".
            endpoint: Which end of a link kind and space filters apply to: "src", "dst" or
                "either", e.g. "src".
            tag_prefixes: Accepted by the shared read surface as comma-separated tag axes; alias
                reads have no batch rows for it to affect, e.g. "thread,fix".
            event_id: With view "log" and one pair, read this one event in full, e.g. 1204.
            payload_offset: With event_id, the character offset where the event payload read
                starts, e.g. 4000.
            max_bytes: The byte budget for a batch read; alias concatenates list reads itself
                and does not use it, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the graph neighbourhood instead of the plain page; a fisheye rung, e.g.
                "fisheye+1hop".

        Returns:
            One pair in detail, a table of lookup/newest/stale matches, or the requested
            view. Handles are as<N>.

        Example:
            get {"path": "alias/get", "id": "sciadv-aeg5791"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        page_size: int | None = None,
        page: int | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Search live aliases by substring over both sides and the note.

        An empty or match-all query lists the newest live pairs; expired pairs are
        hidden.

        Args:
            q: Case-insensitive substring to find in either side or the note, e.g. "crossref".
            page_size: How many matches at most on one page, e.g. 20.
            page: Which page of the results, counting from 1, e.g. 2.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            A table of matching live pairs with as<N> handles, sides, relation, scope,
            expiry and gripe.

        Example:
            search {"q": "crossref", "t": "alias"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        mode: str | None = None,
        a: str | None = None,
        b: str | None = None,
        rel: str | None = None,
        scope: str | None = None,
        expires: str | None = None,
        gripe: str | int | None = None,
        note: str | None = None,
        tags: list[str] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create a typed bidirectional alias pair.

        a and b are required. A live pair with the same sides, relation and scope is not
        duplicated; its existing as<N> handle comes back.

        Args:
            id: Must be omitted; aliases are addressed by their two sides on create and an id
                here is refused, e.g. "as12".
            mode: Must be omitted; legacy mutating put modes are refused, e.g. "replace".
            a: One side of the pair, at most 2000 characters and not an as<N> handle, e.g.
                "sciadv-aeg5791".
            b: The other side, different from a, at most 2000 characters and not an as<N>
                handle, e.g. "https://api.crossref.org/works/10.1126/sciadv.aeg5791".
            rel: The relation, default same-as: same-as, see-also, short-for, expands-to,
                renamed-to, renamed-from, maps-to or mapped-from; an inverse name stores
                the sides swapped, e.g. "short-for".
            scope: Optional namespace that makes the lookup selective, at most 64 characters,
                e.g. "url".
            expires: When the pair expires: a duration such as 30m, 12h, 7d or 2w, or a future ISO
                time ending in Z; omitted means never, e.g. "7d".
            gripe: An existing gripe this provisional mapping belongs to, as gr<N> or N, e.g.
                "gr537001".
            note: A note kept with the pair, cut to 500 characters, e.g. "paper ingest dropped
                the DOI".
            tags: Tags to put on the new alias row, each plain or AXIS:value, e.g.
                ["SPACE:repo-dev"].
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created or already-existing as<N> handle and the stored mapping
            direction.

        Example:
            create {"path": "alias/put", "a": "sciadv-aeg5791", "b": "https://api.crossref.org/works/10.1126/sciadv.aeg5791", "rel": "short-for"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        rel: str | None = None,
        scope: str | None = None,
        expires: str | None = None,
        gripe: str | int | None = None,
        note: str | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Patch an alias pair's relation, scope, expiry, gripe or note.

        Give at least one field to change. The two sides are immutable; to change one,
        delete the pair and create the corrected pair.

        Args:
            id: The alias as an as<N> handle or numeric id; a list repeats the same patch per
                pair, e.g. "as12".
            rel: Replacement relation; inverse names swap the stored sides, e.g. "same-as".
            scope: Replacement scope, cut to 64 characters; an empty string clears it, e.g. "url".
            expires: Replacement expiry as a duration or ISO UTC time; "never" or an empty
                string clears it, e.g. "30d".
            gripe: Replacement gripe as gr<N> or N; an empty string clears it, e.g. "gr537001".
            note: Replacement note; an empty string clears it, e.g. "temporary Crossref
                workaround".
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation naming the as<N> handle and the fields changed.

        Example:
            create {"path": "alias/edit", "id": "as12", "expires": "never", "gripe": ""}
        """
        return forward(call, "edit", KIND, locals(), RENAMES.get("edit"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        reason: str | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-delete an alias pair.

        The pair disappears from lookup and search but remains recoverable as a
        tombstone.

        Args:
            id: The alias as an as<N> handle or numeric id, e.g. "as12".
            reason: Why the pair is retired, kept with the tombstone, e.g. "upstream mapping
                fixed".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion acknowledgement for the as<N> pair.

        Example:
            destroy {"path": "alias/delete", "id": "as12", "reason": "upstream mapping fixed"}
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
        """Add or remove tags on an alias pair.

        At least one of add or remove is required; alias takes one id per call.

        Args:
            id: The alias as an as<N> handle or numeric id, e.g. "as12".
            add: Tags to add, e.g. ["reviewed"].
            remove: Tags to remove, e.g. ["temporary"].
            reason: Why the tags change, kept in the pair's event log, e.g. "alias cleanup".

        Returns:
            How many tags were added and removed.

        Example:
            create {"path": "alias/tag", "id": "as12", "add": ["reviewed"]}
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
        """Link an alias pair to another entity, or remove that link.

        Use this for a typed edge between refs; the alias pair itself is only
        string-to-string.

        Args:
            id: The source alias as an as<N> handle or numeric id, e.g. "as12".
            mode: "add" creates the link (the default); "remove" deletes it.
            target: The target as a handle or kind:id, e.g. "gripe:537001".
            rel: The link relation, e.g. "related-to".
            meta: Edge metadata is not accepted on alias links, e.g. {"note": "checked"}.
            reason: Edge reasons are not accepted on alias links, e.g. "mapping evidence".

        Returns:
            Confirmation of the added or removed link.

        Example:
            create {"path": "alias/link", "id": "as12", "target": "gripe:537001", "rel": "related-to"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

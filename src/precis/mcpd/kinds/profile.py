"""precis.handlers.profile.ProfileHandler"""

from __future__ import annotations

from typing import Any

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "profile"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Profile(Plugin):
    """Branding profile."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=['full', 'raw'] skills=[]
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
        """Read one branding profile, list the acting user's profiles, or whoami.

        No id lists your profiles (all of them for a call with no user identity);
        id "me" is the reserved whoami read, not a profile lookup.

        Args:
            id: The profile as its numeric id, pf<N> handle or name, or "me" for the
                whoami read of the session's user, credential and permission scope,
                e.g. "ul-bernal".
            view: "raw" or "full" reads one profile; with a concrete id the generic
                links/log/history/diff/retired/meta/tags views also apply; a bare
                listing get and id "me" take no view, e.g. "raw".
            q: Find matching passages inside one profile; a profile stores no body
                text, so this rarely matches, e.g. "sponsor".
            of_kind: With view "links" on one profile, only links to refs of this kind,
                e.g. "memory".
            rel: With view "links" on one profile, only links of this relation, e.g.
                "related-to".
            direction: With view "links", which edges to show: "out", "in" or "both",
                e.g. "out".
            since: With view "diff" on one profile, the content hash to compare from;
                with view "log" or "history", only events after this date or span, e.g.
                "2026-11-01".
            closed_since: Only for a paged closure list; profile has no paged list view
                that accepts it, e.g. "2026-11-20".
            closed_until: Only for a paged closure list; profile has no paged list view
                that accepts it, e.g. "2026-12-01".
            meta_key: Accepted by the shared surface but not used: profile view "raw"
                is its own rendering that already appends the whole meta, e.g.
                "profile".
            depth: With view "dependants" on one profile, how many link steps to walk,
                e.g. 2.
            limit: With view "dependants" or the missing-reason queue, the maximum
                rows, e.g. 20.
            cursor: Continue a dependants or missing-reason page at the cursor its
                previous answer printed, e.g. "eyJvZmZzZXQiOjIwfQ".
            reason: In the missing-reason link queue, the reason state to filter by,
                e.g. "missing".
            relation: In the missing-reason link queue, only this relation, e.g.
                "part-of".
            src_kind: In the missing-reason link queue, only links from this kind, e.g.
                "memory".
            dst_kind: In the missing-reason link queue, only links to this kind, e.g.
                "finding".
            include_structural: In the missing-reason link queue, also include
                structural and system provenance links.
            count: In the missing-reason link queue, give only the number of matching
                links.
            space: In the missing-reason link queue, only refs carrying this SPACE
                value, e.g. "repo-dev".
            under: In the missing-reason link queue, only refs in the subtree below
                this ref, e.g. "me568215".
            endpoint: Which end of a link the kind and space filters apply to: "src",
                "dst" or "either", e.g. "src".
            tag_prefixes: Accepted by the shared read surface as comma-separated tag
                axes; profile reads have no batch rows for it to affect, e.g.
                "thread,fix".
            event_id: With view "log" and one profile, read this one event in full,
                e.g. 1204.
            payload_offset: With event_id, the character offset where the event payload
                read starts, e.g. 4000.
            max_bytes: The byte budget for the answer before it pages, e.g. 65536.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            context: With id and q, how many lines around each match to show (default 3), e.g. 5.
            extent: Read the graph neighbourhood instead of the plain page; a fisheye
                rung, e.g. "fisheye+1hop".

        Returns:
            One profile's palette, fonts, logos and owner; a table of profiles with
            pf<N> handles; or the whoami readout. Profiles are owner-only: another
            user's profile reads as not found.

        Example:
            get {"path": "profile/get", "id": "ul-bernal"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: str | None = None,
        name: str | None = None,
        palette: dict[str, Any] | None = None,
        fonts: dict[str, Any] | None = None,
        logos: list[dict[str, Any]] | None = None,
        sponsor_line: str | None = None,
        owner: str | None = None,
        default: bool | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Create an owner-scoped poster/deck branding profile.

        The palette must fill exactly the nine roles and pass the poster validators
        (contrast floor included); owner is required when the call carries no user
        identity and must be an existing web account.

        Args:
            id: Must be omitted; put only creates, e.g. "pf7".
            mode: Must be omitted; legacy mutating put modes are refused, e.g.
                "replace".
            name: The profile's name, default "default", e.g. "ul-bernal".
            palette: Role to "#RRGGBB" for exactly the nine roles accent, heading,
                band, bodytint, citation, measured, computed, bandtext, bodytext;
                bandtext against band/heading and bodytext against bodytint must meet
                the contrast floor, e.g. {"accent": "#005335", "heading": "#005335",
                "band": "#003726", "bodytint": "#EFF2EF", "citation": "#373A36",
                "measured": "#005335", "computed": "#007DBA", "bandtext": "#FFFFFF",
                "bodytext": "#000000"}.
            fonts: The allowed font per slot; body is "lmodern" or "helvet", e.g.
                {"body": "helvet"}.
            logos: The ordered logo strip: a list of dicts each naming a figure ref, with
                optional group ("institution", the default, or "sponsor") and alt text;
                a bare list of figure ids also works, e.g.
                [{"figure": "ul-logo", "alt": "University of Limerick"}, {"figure":
                "erc-logo", "group": "sponsor", "alt": "ERC"}].
            sponsor_line: The funding line printed on the poster, e.g. "Funded by the
                ERC under grant 101045".
            owner: The owning web login; defaults to the acting user's, and an
                identified caller may only name themselves, e.g. "reto".
            default: Make this the owner's fallback profile for exports that name
                none.
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The created pf<N> handle, name and owner, with next-step pointers.

        Example:
            create {"path": "profile/put", "name": "ul-bernal", "owner": "reto", "palette": {"accent": "#005335", "heading": "#005335", "band": "#003726", "bodytint": "#EFF2EF", "citation": "#373A36", "measured": "#005335", "computed": "#007DBA", "bandtext": "#FFFFFF", "bodytext": "#000000"}, "fonts": {"body": "helvet"}, "default": true}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(CREATE, kinds=[KIND])
    def edit(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        name: str | None = None,
        palette: dict[str, Any] | None = None,
        fonts: dict[str, Any] | None = None,
        logos: list[dict[str, Any]] | None = None,
        sponsor_line: str | None = None,
        owner: str | None = None,
        default: bool | None = None,
        mode: str | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Patch a branding profile's fields, re-validating the result.

        palette and fonts merge per key; every other field replaces. A list of ids
        repeats the same patch per profile.

        Args:
            id: The profile as its numeric id, pf<N> handle or name; a list repeats
                the same edit per profile, e.g. "pf7".
            name: Replacement name, e.g. "ul-bernal-2027".
            palette: Role colors to merge over the stored palette; the merged result
                is validated as a whole, e.g. {"accent": "#003726"}.
            fonts: Font slots to merge over the stored fonts, e.g. {"body": "lmodern"}.
            logos: Replacement logo strip: a list of dicts each naming a figure ref,
                with optional group and alt, e.g. [{"figure": "ul-logo", "alt":
                "University of Limerick"}].
            sponsor_line: Replacement sponsor line, e.g. "Funded by the ERC under
                grant 101045".
            owner: Reassign the owning web login; an identified caller may only name
                themselves, e.g. "reto".
            default: Set or clear the owner's-fallback flag.
            mode: "trust" records a trust act (see trust) instead of an edit, e.g. "trust".
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            Confirmation naming the edited profile id and name.

        Example:
            create {"path": "profile/edit", "id": "pf7", "palette": {"accent": "#003726"}}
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
        """Soft-retire a branding profile.

        Owner-checked like every profile write: another user's profile reads as not
        found.

        Args:
            id: The profile as its numeric id, pf<N> handle or name, e.g. "pf7".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            The deletion acknowledgement naming the profile id.

        Example:
            destroy {"path": "profile/delete", "id": "pf7"}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

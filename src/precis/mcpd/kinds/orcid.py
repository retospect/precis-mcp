"""precis.handlers.orcid.OrcidHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, Plugin, action, searches

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "orcid"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Orcid(Plugin):
    """Durable ORCID author identity nodes resolved from the ORCID public API."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['links'] accepted=[] skills=[]
        view: Literal["links"] | None = None,
        q: str | None = None,
        mode: str | None = None,
        refresh: bool | None = None,
        enqueue: int | str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        limit: int | str | None = None,
        cursor: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Resolve an ORCID iD into a durable author dossier, or read the stored node.

        The first resolve pulls the public API; later reads return the stored record.
        A node older than about 30 days renders with a may-be-stale hint — refreshing is your call.

        Args:
            id: The ORCID iD in any form (bare, "orcid:"-prefixed or URL) or a stored handle such as "oi12", e.g. "0000-0002-1825-0097".
            view: "links" lists the node's edge graph, including its authored papers; needs id of an already resolved author and never fetches. Any other view is refused.
            q: Alone (without id), search author cards for these words instead, e.g. "spintronics PI".
            mode: "refresh" re-pulls the record from the API; no other mode is accepted, e.g. "refresh".
            refresh: Re-pull the record from the API instead of reading the stored node.
            enqueue: How many of the author's missing works that have a DOI or arXiv id to mint as fetch stubs; "all" for every one, e.g. 10.
            tags: Tags to put on the author node this call returns, e.g. ["topic:spintronics"].
            untags: Tags to take off the author node this call returns, e.g. ["topic:old"].
            rel: With view "links", only links of this relation, e.g. "authored".
            of_kind: With view "links", only links to refs of this kind, e.g. "paper".
            limit: With view "links", how many link rows at most, e.g. 20.
            cursor: With view "links", the cursor from the previous page, e.g. "out:123".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the node's graph neighbourhood instead of its card, e.g. "fisheye".

        Returns:
            The author card (name, biography, keywords, employments) with its handle and the works
            diff: how many works are linked papers already in the corpus and how many are missing.
            A first resolve, a refresh or an enqueue links the papers already held; stubs for
            missing ones are minted only up to the enqueue count. A bare call lists stored authors.

        Example:
            get {"path": "orcid/get", "id": "0000-0002-1825-0097"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        page_size: int | None = None,
        under: str | int | list[str] | None = None,
        depth: int | None = None,
        axis: str | None = None,
        folder: str | int | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Search the embedded author cards of resolved ORCID nodes by meaning and words.

        Args:
            q: Words or a phrase describing the author or their field, e.g. "spintronics PI".
            mode: Match by meaning and words ("hybrid"), only meaning ("semantic"), keyword words ("lexical"), or the exact phrase ("verbatim").
            page_size: How many authors at most, default 10, e.g. 20.
            under: Only refs below this ref on the part-of tree, or instances of this taxon (a list: of every one); without q, newest first, e.g. "tn12".
            depth: With under, how many levels down to go; 1 is direct members, e.g. 1.
            axis: With a taxon under, the axis its instance-of links take, e.g. "object".
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Matching authors, each with handle, slug, name and score. An author never resolved
            before has no card here — resolve their iD with get first.

        Example:
            search {"q": "spintronics PI", "t": "orcid"}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> str:
        """Add or remove tags on one ORCID author node.

        Args:
            id: The node's ORCID iD, slug or handle, e.g. "oi12".
            add: Tags to add, e.g. ["topic:spintronics"].
            remove: Tags to remove, e.g. ["topic:old"].

        Returns:
            How many tags were added and removed, naming the author acted on.

        Example:
            create {"path": "orcid/tag", "id": "oi12", "add": ["topic:spintronics"]}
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
    ) -> str:
        """Link one ORCID author node to another ref, or remove that link.

        Authorship is a document-level edge: link the author to the paper they wrote
        with rel "authored"; the inverse "authored-by" is automatic.

        Args:
            id: The node's ORCID iD, slug or handle, e.g. "oi12".
            mode: "add" makes the link (the default); "remove" takes it away.
            target: The other ref as a handle or kind:id, e.g. "pa5".
            rel: The relation to record; omit for "related-to", e.g. "authored".

        Returns:
            How many links were added and removed, naming the author acted on.

        Example:
            create {"path": "orcid/link", "id": "oi12", "target": "pa5", "rel": "authored"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

"""precis.handlers.oracle.OracleHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, action, searches

from precis.data.oracle import OracleFiles
from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "oracle"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Oracle(OracleFiles):
    """Curated wisdom-tradition collections consulted by random or numbered entry draw."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=[]
        view: Literal["index"] | None = None,
        lens: str | list[str] | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Consult an oracle tradition: one random entry, a numbered entry, or the catalog.

        The random draw is the point: the entry is a prompt to react to, never a conclusion.
        Traditions are curated and read-only; there is no write verb.

        Args:
            id: The tradition's slug or record handle such as "or7", e.g. "stoic". Add "~N" for the entry at position N (counted from 1), e.g. "stoic~3", or "/index" for the catalog, e.g. "stoic/index".
            view: "index" lists the tradition's numbered entry catalog instead of drawing one entry (needs id).
            lens: One lens name or a list of them ("sci", "lead", "art", "people"): draws one random entry, half of the time from the matching persona traditions. Overrides id and view, e.g. ["sci"].
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the tradition's graph neighbourhood instead of an entry, e.g. "fisheye".

        Returns:
            One entry's text with its tradition title and a "slug~N" address to read it again.
            A bare call lists the available traditions with their handles; the index view renders
            the numbered catalog.

        Example:
            get {"path": "oracle/get", "id": "stoic"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        scope: str | None = None,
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
        """Search the text of oracle entries across traditions.

        Args:
            q: Words or a phrase to find in entry bodies, e.g. "obstacle becomes the way".
            mode: Match by meaning and words ("hybrid"), only meaning ("semantic"), keyword words ("lexical"), or the exact phrase ("verbatim").
            scope: Narrow the search to one tradition's entries, as its slug or handle, e.g. "stoic".
            page_size: How many entries at most, default 10, e.g. 20.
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
            Matching entries, each with its tradition, entry title, score, excerpt and an
            address to read it whole.

        Example:
            search {"q": "obstacle becomes the way", "t": "oracle"}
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
        """Add or remove tags on one oracle tradition.

        Only open tags are accepted; a closed-axis tag such as STATUS:open is refused on this kind.

        Args:
            id: The tradition's slug or record handle, e.g. "or7".
            add: Tags to add, e.g. ["topic:orientation"].
            remove: Tags to remove, e.g. ["topic:old"].

        Returns:
            How many tags were added and removed, naming the tradition acted on.

        Example:
            create {"path": "oracle/tag", "id": "or7", "add": ["topic:orientation"]}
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
        """Link one oracle tradition to another ref, or remove that link.

        Args:
            id: The tradition's slug or record handle, e.g. "or7".
            mode: "add" makes the link (the default); "remove" takes it away.
            target: The other ref as a handle or kind:id, e.g. "memory:42".
            rel: The relation to record; omit for "related-to", e.g. "cites".

        Returns:
            How many links were added and removed, naming the tradition acted on.

        Example:
            create {"path": "oracle/link", "id": "or7", "target": "memory:42"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

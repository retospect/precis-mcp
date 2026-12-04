"""precis.handlers.chem.ChemHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, GET, action
from precis_static.chem import Chem as StaticChem

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "chem"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Chem(StaticChem):
    """Resolve one chemical name, formula, CAS number or abbreviation to structure."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: Literal["body", "links"] | None = None,
        q: str | None = None,
        mode: str | None = None,
        cursor: str | None = None,
        limit: Any = None,
        rel: str | None = None,
        of_kind: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        ttl_days: int | None = None,
        refresh: bool | None = None,
        no_fetch: bool | None = None,
        literal: bool | None = None,
        context: Any = None,
        meta_key: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Resolve one chemical identifier to canonical SMILES and InChIKey, or read a cached lookup.

        Ambiguity is refused with candidate structures; use this before writing SMILES from memory.
        With both id and q, id must be a cached lookup and q only searches it; no other argument then,
        apart from tags, untags and context.

        Args:
            id: One chemical name, exact molecular formula, CAS number or lab abbreviation; also a cached chem ref or handle, e.g. "aspirin".
            view: "body" reads the whole cached answer without fetching; "links" reads the cached ref's edge graph.
            q: With a cached id, text to find inside that answer, e.g. "smiles"; refused if id is not cached. Not with view.
            mode: "refresh" looks the identifier up again instead of using the 30-day cache, e.g. "refresh".
            cursor: With view "links", where the last page ended, e.g. "<cursor from the answer>".
            limit: With view "links", how many links at most, e.g. 20.
            rel: With view "links", only links of this relation, e.g. "cites".
            of_kind: With view "links", only links to refs of this kind, e.g. "paper".
            tags: Tags to add to the cached ref, each plain or AXIS:value, e.g. ["SPACE:design"].
            untags: Tags to remove from the cached ref, e.g. ["STATUS:draft"].
            ttl_days: Cache freshness in days for a fresh lookup instead of the default 30, e.g. 7.
            refresh: Look the identifier up again instead of reading the stored copy; same as mode "refresh".
            no_fetch: Read only what is stored; never call the external identifier services.
            literal: Look id up as an identifier even if it also reads as a cached ref id or handle. Not with q.
            context: With id and q, lines around each match, default 3, at most 25, e.g. 5.
            meta_key: Accepted by the shared cache reader but chem does not serve view "raw", so it never changes this answer, e.g. "smiles".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Read the cached ref's graph neighbourhood instead of its page, e.g. "fisheye".

        Returns:
            A resolved canonical SMILES, InChIKey, name, source and resolver-tier trace; an ambiguous
            or unknown identifier returns a cached refusal naming candidates or sources tried.

        Example:
            get {"path": "chem/get", "id": "aspirin"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def tag(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> str:
        """Add or remove tags on a cached chemical lookup.

        Args:
            id: The cached lookup slug, id or handle, e.g. "aspirin".
            add: Tags to add, each plain or AXIS:value, e.g. ["bookmark"].
            remove: Tags to remove, e.g. ["STATUS:draft"].

        Returns:
            An acknowledgement naming the cached lookup and the counts of tags added or removed.

        Example:
            create {"path": "chem/tag", "id": "aspirin", "add": ["bookmark"]}
        """
        return forward(call, "tag", KIND, locals(), RENAMES.get("tag"))

    @action(CREATE, kinds=[KIND])
    def link(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        mode: Literal["add", "remove"] | None = None,
        target: str | None = None,
        rel: str | None = None,
    ) -> str:
        """Add or remove a graph link from a cached chemical lookup.

        Args:
            id: The cached lookup slug, id or handle, e.g. "aspirin".
            mode: "add" makes the link (the default), "remove" takes it away.
            target: The ref to link to, as a handle or kind:id; required, e.g. "paper:aspirin-synthesis".
            rel: The link relation slug, e.g. "cites".

        Returns:
            An acknowledgement naming the cached lookup, the edge count changed, and any link proposals.

        Example:
            create {"path": "chem/link", "id": "aspirin", "target": "paper:aspirin-synthesis", "rel": "cites"}
        """
        return forward(call, "link", KIND, locals(), RENAMES.get("link"))

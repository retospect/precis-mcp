"""precis.handlers.patent.PatentHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "patent"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Patent(Plugin):
    """Patent records fetched from EPO OPS: bibliographic data, abstract, description and claims."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: Literal[
            "biblio", "abstract", "description", "claims", "toc", "bibtex", "links"
        ]
        | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read or fetch one patent, or list the patents already held.

        An unseen DOCDB id is fetched and stored on first use; a held patent is read locally.

        Args:
            id: Lowercase DOCDB id; add ~5 or ~5..12 to read those passages. "/recent" (also no id) and "/published" list held patents, e.g. "ep1234567b1".
            view: What to show: bibliographic data, abstract, description, claims, structural map, BibTeX or links.
            limit: With view "links", how many links at most, e.g. 20.
            cursor: With view "links", where the last page ended, e.g. "<cursor from the answer>".
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood of the patent instead of its page, e.g. "fisheye".

        Returns:
            The patent overview or requested view, with the patent handle and chunk handles shown.

        Example:
            get {"path": "patent/get", "id": "ep1234567b1", "view": "claims"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @searches(kinds=[KIND])
    def search(
        self,
        call: Any,
        *,
        q: str | None = None,
        mode: Literal["hybrid", "lexical", "semantic", "verbatim"] | None = None,
        tags: list[str] | None = None,
        scope: str | None = None,
        page_size: int | None = None,
        reach: str | None = None,
        folder: str | int | None = None,
        canon: bool | None = None,
        angle: float | None = None,
        like: str | None = None,
        n: int | None = None,
        key: str | None = None,
        bucket: Literal["hour", "day", "week", "month"] | None = None,
    ) -> str:
        """Search held patents and the remote patent index.

        Remote results not yet held are marked separately; reach "remote" shows only unfetched patents.

        Args:
            q: Topic or exact text to find; text containing "=" or and/or/not is sent as raw CQL, e.g. "photocatalytic NOx reduction".
            mode: Passage matching: "hybrid" (default) mixes term and meaning, "lexical" is terms, "semantic" is meaning, "verbatim" is exact text.
            tags: Only patents carrying every tag, e.g. ["cpc:b01j27/24"]; cpc, ipc, applicant, country, kind and family tags also narrow the remote query and can replace q. Closed axes other than SRC and CACHE are refused.
            scope: Restrict the search to one held patent, by handle or DOCDB id, e.g. "pt40".
            page_size: Maximum hits returned (default 10), e.g. 20.
            reach: Which sources to search: "both", "local" or "remote", e.g. "remote".
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Merged local and remote patent hits with DOCDB ids, local patent handles and chunk handles.

        Example:
            search {"q": "photocatalytic NOx reduction", "t": "patent", "page_size": 20}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

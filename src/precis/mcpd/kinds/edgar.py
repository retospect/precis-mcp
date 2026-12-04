"""precis.handlers.edgar.EdgarHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action, searches

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "edgar"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Edgar(Plugin):
    """SEC EDGAR filings: fetch-as-ingest reading, company filing lists and section diffs."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: Literal["biblio", "body", "toc", "diff"] | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read or fetch one SEC filing, or list a company's recent filings.

        An unseen accession is fetched and stored on first use; ticker and CIK ids list filings without ingesting them.

        Args:
            id: Accession (dashed or 18 digits) or held filing handle, optionally with "~5" or "~5..12" for blocks;
                "ticker:<symbol>" or "cik:<number>" lists a company's filings; "/recent" or no id lists held
                filings, e.g. "0000320193-23-000106".
            view: "biblio", "body", "toc", or "diff" against the prior same-form filing, which must already be
                held. Without it you get an overview.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood of the filing instead of its page, e.g. "fisheye".

        Returns:
            The filing overview or requested view, or the company filing list; accession and chunk handles are shown.

        Example:
            get {"path": "edgar/get", "id": "0000320193-23-000106", "view": "toc"}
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
        """Search held SEC filings and EDGAR full text.

        Local and remote hits are merged by accession; reach "remote" leaves out filings already held.

        Args:
            q: Topic or exact text to find, e.g. "climate risk disclosure".
            mode: How held passages match; omit it for the default hybrid search. Remote hits ignore it.
            tags: Only filings carrying these tags; form, CIK and ticker tags also narrow the remote query, e.g. ["form:10-k"].
                With no q, one of those tags is needed for a remote search.
            scope: Search inside one held filing, by accession or handle; remote hits are skipped, e.g. "0000320193-23-000106".
            page_size: Maximum hits returned, default 10, e.g. 20.
            reach: Which sources to search: "both", "local" or "remote", e.g. "remote".
            folder: Only refs in this folder or below it, by folder id or name, e.g. 12.
            canon: Widen the terms to their taxon name and aliases, and rank that taxon's instances higher.
            angle: Spray diverse hits at this cosine from like or q, e.g. 0.5.
            like: Seed the spray from this ref or chunk, e.g. "me12".
            n: With angle or like, how many spray hits, e.g. 8.
            key: With view "meta", the one meta key whose values to list, e.g. "params".
            bucket: With view "flow", the time bucket; "day" is the default.

        Returns:
            Merged local and remote filing hits with accessions, local filing handles and chunk handles.

        Example:
            search {"q": "climate risk disclosure", "t": "edgar", "page_size": 20}
        """
        return forward(call, "search", KIND, locals(), RENAMES.get("search"))

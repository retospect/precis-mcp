"""precis.handlers.provenance.ProvenanceHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "provenance"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Provenance(Plugin):
    """Provenance / health check."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=['default', 'blockers', 'json', 'verify', 'exists'] accepted=[] skills=['blockers', 'exists', 'json', 'verify']
        view: Literal["default", "blockers", "json", "verify", "exists"] | None = None,
        q: str | None = None,
        transitive: bool | None = None,
        suggest_candidates: bool | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Check DOIs for retractions, concerns, corrections, existence and metadata mismatches.

        id and q are interchangeable input. verify requires a JSON list of entries
        with doi plus optional title, authors and year; bare DOIs cannot use it.

        Args:
            id: One DOI in bare, doi: or URL form, or a comma/whitespace-separated
                batch, e.g. "10.1038/nature05095".
            view: default gives the full triaged report; blockers only retracted or
                review entries; json the structured payload; exists compact existence;
                verify adds metadata comparison for structured input.
            q: Alternative input spelling, also used for a batch or JSON structured
                bibliography, e.g. "10.1038/nature05095, 10.5678/foo".
            transitive: Also checks each paper's references one citation hop deep;
                a clean paper citing a retracted source moves into review.
            suggest_candidates: On an unverified DOI in structured input, adds
                advisory Crossref candidates without substituting the supplied DOI.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Refused: this kind has no ref to look around; omit it, e.g. "fisheye".

        Returns:
            A severity-triaged report or structured results. Entries keep their
            1-based input_index, malformed and unverified DOIs are shown rather than
            failing the batch, and ingested notice papers are named by pa handle.

        Example:
            get {"path": "provenance/get", "id": "10.1038/nature05095"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

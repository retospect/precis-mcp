"""precis_bio.protein.ProteinHandler"""

from __future__ import annotations

from typing import Any, Literal

from mcp_dispatch import CREATE, DESTROY, GET, Plugin, action

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "protein"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Protein(Plugin):
    """Predicted protein structures folded off the request path and read with confidences."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        view: Literal["cif", "mmcif", "structure", "fold", "summary"] | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Read a protein fold summary, its raw mmCIF, or project it into a 3D structure.

        Without id it lists proteins. A protein with no fold yet reports its status; poll again.

        Args:
            id: The protein slug; omit it to list proteins, e.g. "insulin-a".
            view: "cif" or "mmcif" is the raw mmCIF text; "structure" makes (or reuses) a
                structure ref named "<slug>-fold" for the 3D viewer; "fold" or "summary"
                is the default confidence summary. Only once the fold has landed.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: The neighbourhood of the protein instead of its page, e.g. "fisheye".

        Returns:
            The protein list or fold summary with mean pLDDT, pTM, seeds and sequence;
            view "structure" names the structure ref.

        Example:
            get {"path": "protein/get", "id": "insulin-a"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

    @action(CREATE, kinds=[KIND])
    def put(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        sequence: str | None = None,
        engine: str | None = None,
        title: str | None = None,
        requested_by: int | str | None = None,
        seeds: list[int] | None = None,
        reason: str | None = None,
        trust: dict[str, Any] | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Fold one amino-acid sequence with a protein-structure prediction engine.

        Needs id and sequence. Re-putting a slug with the same sequence, engine and seeds
        is a cache hit with no recompute. Folding runs inline for "stub", else as a queued job.

        Args:
            id: The protein slug to create or refold; required, e.g. "insulin-a".
            sequence: Required. One-letter codes of the 20 standard amino acids plus X,
                e.g. "GIVEQCCTSICSLYQLENYCN".
            engine: "stub" (default, in-process test engine) or "alphafold3" (needs the
                compute node; refused when none is configured), e.g. "alphafold3".
            title: Display title, default the slug, e.g. "Insulin A chain".
            requested_by: Numeric id of a todo to block on the queued fold job (ignored
                for an inline fold; a non-numeric value is ignored), e.g. 123.
            seeds: Integer model seeds, default [1]; part of the cache key, e.g. [1, 2].
            reason: Why the change is made, kept with the change so a later reader can see it, e.g. "duplicate of me12".
            trust: The trust payload: origin on a write, or with mode "trust" the act (confidence, reason, expected_sha), e.g. {"origin": "generated"}.
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            A cache-hit fold summary, or an acknowledgement that folding ran inline or was queued,
            naming the protein ref and job state.

        Example:
            create {"path": "protein/put", "id": "insulin-a", "sequence": "GIVEQCCTSICSLYQLENYCN", "engine": "alphafold3"}
        """
        return forward(call, "put", KIND, locals(), RENAMES.get("put"))

    @action(DESTROY, kinds=[KIND])
    def delete(
        self,
        call: Any,
        *,
        id: str | int | None = None,
        writer: dict[str, str] | None = None,
    ) -> str:
        """Soft-retire a predicted protein.

        Args:
            id: The protein slug, e.g. "insulin-a".
            writer: Who wrote it: a model id and/or a person, e.g. {"model": "claude-opus-5-5"}.

        Returns:
            An acknowledgement naming the retired protein; the row remains recoverable at the storage layer.

        Example:
            destroy {"path": "protein/delete", "id": "insulin-a"}
        """
        return forward(call, "delete", KIND, locals(), RENAMES.get("delete"))

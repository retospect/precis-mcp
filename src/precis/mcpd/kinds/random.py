"""precis.handlers.random.RandomHandler"""

from __future__ import annotations

from typing import Any

from mcp_dispatch import GET, action
from precis_static.random import Random as StaticRandom

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "random"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Random(StaticRandom):
    """Random."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Pick one embedded corpus block at random and return its handle.

        This is the corpus serendipity pick. Random identifier minting is the
        separate inherited slug action, not this get action.

        Args:
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Refused: this kind has no ref to look around; omit it, e.g. "fisheye".

        Returns:
            The canonical handle of one undeleted embedded block, a short preview,
            and a follow-up get call. Raises when no embedded corpus block exists.

        Example:
            get {"path": "random/get"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

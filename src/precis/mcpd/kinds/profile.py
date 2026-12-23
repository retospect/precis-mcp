"""precis.handlers.profile.ProfileHandler"""

from __future__ import annotations

from typing import Any

from mcp_dispatch import GET, Plugin, action

from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "profile"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Profile(Plugin):
    """Identify the caller of this session."""

    @action(GET, kinds=[KIND])
    def get(self, call: Any, *, id: str) -> str:
        """Show the current user, client and scope.

        Args:
            id: The current caller, e.g. "me".

        Returns:
            The session identity and how writes will be attributed.

        Example:
            get {"path": "profile/get", "id": "me"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))

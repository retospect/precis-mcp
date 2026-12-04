"""Tool boundary for agent turns originating in a chat bridge."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from precis.acting_user import BRIDGE_READ_KINDS_ENV
from precis.acting_user import ENV_VAR as ACTING_USER_ENV

READ_VERBS = frozenset({"get", "search"})
MCP_TOOLS = tuple(f"mcp__precis__{verb}" for verb in sorted(READ_VERBS))
PERMISSION_MODE = "dontAsk"
# Empty --tools removes the entire built-in library, including tools added in
# future CLI versions. Strict MCP config is supplied by the agent transport.
CLI_ARGS = (
    "--disable-slash-commands",
    "--setting-sources",
    "",
    "--tools",
    "",
    "--allowedTools",
    ",".join(MCP_TOOLS),
)
SETTINGS = {
    "disableAllHooks": True,
    "autoMemoryEnabled": False,
    "disableBundledSkills": True,
}


def mapped_author(
    accounts: Mapping[str, str], *, team_id: str, user_id: str, is_bot: bool
) -> str | None:
    """Resolve a platform-authenticated author using an operator-owned map."""
    if is_bot or not team_id or not user_id:
        return None
    return accounts.get(f"{team_id}:{user_id}") or None


def write_read_config(
    source: Path,
    target: Path,
    *,
    acting_user: str,
    allowed_kinds: frozenset[str],
    disabled_kinds: str,
    conv_slug: str,
    call_source: str,
) -> None:
    """Stage only the local precis server and pin its policy in its own env."""
    server: dict[str, Any] = json.loads(source.read_text(encoding="utf-8"))[
        "mcpServers"
    ]["precis"]
    if server.get("type", "stdio") != "stdio" or not server.get("command"):
        raise ValueError("Bridge MCP configuration requires a local precis command.")
    if server.get("args") != ["serve"]:
        raise ValueError("Bridge MCP command must use the precis serve entry point.")
    env = dict(server.get("env", {}))
    env.update(
        {
            ACTING_USER_ENV: acting_user,
            BRIDGE_READ_KINDS_ENV: ",".join(sorted(allowed_kinds)),
            "PRECIS_KINDS_DISABLED": disabled_kinds,
            "PRECIS_CONV_READ_SCOPE": conv_slug,
            "PRECIS_CURRENT_SOURCE": call_source,
            "PRECIS_MCP_PROFILE": "dispatch",
        }
    )
    target.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "precis": {
                        "command": server["command"],
                        "args": ["serve", "--transport", "stdio", "--read-only"],
                        "env": env,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

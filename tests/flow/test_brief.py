"""What every session is told, whatever its role."""

from __future__ import annotations

from precis.flow import brief, rules
from precis.flow.coding import TEMPLATES


def test_every_brief_says_which_tools_the_session_lacks() -> None:
    # A repository's conventions may ask for an MCP tool; on the pilot host a
    # session that took that as binding answered BLOCK.
    chain = rules.start(1, "coding", "0" * 40, "2026-12-20T00:00:00+00:00")
    todo = brief.Todo(1, "Do the thing.")
    for step in TEMPLATES["coding"].values():
        text = brief.brief(step, chain, todo, "Start from the base.")
        assert brief.SESSION in text
        assert text.index(brief.SESSION) < text.index("== Todo td1")
    assert "no MCP tools" in brief.SESSION
    assert "never a reason to answer BLOCK" in brief.SESSION

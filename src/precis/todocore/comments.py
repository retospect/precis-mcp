"""Comment pieces in document order, including the old marker matching rules."""

from __future__ import annotations

import re

from mcp_dispatch_pg import Content, Record


def pieces(
    content: Content, root: int, kind: str, *, retired: bool = False
) -> list[Record]:
    """All comment pieces under a thing, ordered by position then id."""
    found: list[Record] = []
    offset = 0
    while True:
        rows = content.find(
            types=kind, under=root, retired=retired, limit=1000, offset=offset
        )
        assert isinstance(rows, list)
        found.extend(rows)
        if len(rows) < 1000:
            return sorted(found, key=lambda row: (row.pos or 0, row.id))
        offset += len(rows)


def like(text: str, pattern: str) -> bool:
    """PostgreSQL LIKE: percent, underscore and backslash escaping, case sensitive."""
    parts = []
    escaped = False
    for char in pattern:
        if escaped:
            parts.append(re.escape(char))
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            parts.append(
                ".*" if char == "%" else "." if char == "_" else re.escape(char)
            )
    if escaped:
        raise ValueError("LIKE pattern must not end with escape character")
    return re.fullmatch("".join(parts), text, flags=re.DOTALL) is not None

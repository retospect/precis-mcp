"""Claim-time ancestors and source holds on the caller's Content connection.

These plain SQL ancestor reads crossed retired records. Follow raw parent ids
here too, rather than Content.tree's live-record barrier. Source selection,
including the lowest source id before judging its hold, matches todorows.tree.
related-to has no direction on core: a source linked from either end counts,
where the old SQL followed only the outgoing edge (the listed related-to
difference). Content.links orients each edge from the queried record.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from typing import Any

from mcp_dispatch_pg import Content, Record

from precis.todocore import links, plan, read, status, tags


def ancestors(content: Content, ids: Iterable[int]) -> dict[int, list[Record]]:
    """Self and all readable ancestors, including retired records; cycle safe."""
    asked = list(dict.fromkeys(ids))
    rows: dict[int, Record] = {}
    pending = set(asked)
    seen: set[int] = set()
    while pending:
        seen |= pending
        found = read.records(content, pending)
        rows.update(found)
        pending = {r.parent for r in found.values() if r.parent is not None} - seen
    result: dict[int, list[Record]] = {}
    for id in asked:
        chain: list[Record] = []
        visited: set[int] = set()
        current: int | None = id
        while current in rows and current not in visited:
            visited.add(current)
            row = rows[current]
            chain.append(row)
            current = row.parent
        result[id] = chain
    return result


def blocked_origins(
    content: Content, ids: Iterable[int], *, terminal: Collection[str]
) -> list[tuple[int]]:
    """Origins with a live nonterminal blocker on self or an ancestor."""
    chains = ancestors(content, ids)
    blocked = {
        edge.src
        for edge, _ in links.blockers(
            content,
            {r.id for chain in chains.values() for r in chain},
            outside=terminal,
        )
    }
    return sorted(
        (id,) for id, chain in chains.items() if any(r.id in blocked for r in chain)
    )


def source_gripes(
    content: Content,
    ids: Iterable[int],
    *,
    terminal: Collection[str],
    gripe_core: bool = True,
) -> list[tuple[Any, ...]]:
    """First live related gripe and nonterminal blocker per origin, in id order."""
    chains = ancestors(content, ids)
    edges = content.links(
        sorted({r.id for chain in chains.values() for r in chain}), types="related-to"
    )
    sources = read.live(
        content, [e.dst for e in edges if e.dst is not None], types=["gripe"]
    )
    if sources and not gripe_core:
        raise RuntimeError(
            "source_gripe_holds: source gripes require the gripe core gate"
        )
    blocked = links.blockers(content, sources, outside=terminal)
    result = []
    for id, chain in sorted(chains.items()):
        ancestors_of = {r.id for r in chain}
        related = {e.dst for e in edges if e.src in ancestors_of and e.dst in sources}
        matches = [
            (edge.src, row.id, row.type, status.status_or_open(row))
            for edge, row in blocked
            if edge.src in related and row is not None
        ]
        if matches:
            result.append((id, *min(matches)))
    return result


def source_todos(
    content: Content,
    ids: Iterable[int],
    *,
    build_tag: str,
    hold_tags: Collection[str],
    terminal_statuses: Collection[str],
    source_todo_key: str,
    split_part_key: str,
    terminal: Collection[str],
) -> list[tuple[Any, ...]]:
    """Source status, tags and first blocker per origin, including retired sources."""
    chains = ancestors(content, ids)
    roots = {
        r.id: r
        for chain in chains.values()
        for r in chain
        if plan.is_root(r) and status.status_or_open(r) not in terminal_statuses
    }
    edges = content.links(sorted(roots), types="related-to") if roots else []
    source_ids = {
        id: int(raw)
        for id, row in roots.items()
        if (raw := read.text(row, source_todo_key)) is not None
        and re.fullmatch(r"[0-9]{1,15}", raw)
        and any(e.src == id and e.dst == int(raw) for e in edges)
    }
    sources = {
        id: row
        for id, row in read.records(content, source_ids.values()).items()
        if row.type == "todo"
    }
    blocked = links.blockers(content, sources, live=False)
    result = []
    for id, chain in sorted(chains.items()):
        candidates = [
            source_ids[r.id] for r in chain if source_ids.get(r.id) in sources
        ]
        if not candidates:
            continue
        source = sources[min(candidates)]
        split = split_part_key in read.meta(source)
        matches = [
            row
            for edge, row in blocked
            if edge.src == source.id
            and row is not None
            and (
                (
                    split
                    and (
                        row.retired_at is not None
                        or status.status_or_open(row) != "done"
                    )
                )
                or (
                    not split
                    and row.retired_at is None
                    and status.status_or_open(row) not in terminal
                )
            )
        ]
        blocker = min(matches, key=lambda r: r.id) if matches else None
        names = tags.open_names(source)
        held = sorted(set(names) & set(hold_tags))
        result.append(
            (
                id,
                source.id,
                source.retired_at is not None,
                status.status(source),
                build_tag in names,
                held[0] if held else None,
                blocker.id if blocker else None,
                blocker.type if blocker else None,
                status.status_or_open(blocker) if blocker else None,
            )
        )
    return result

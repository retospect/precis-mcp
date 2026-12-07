"""Blockers and dependents of known records, read in batches through Content.

``blockers`` replaces ``tree.open_blocker_targets``,
``sources_with_open_blockers``, ``live_blocker_count``, ``live_gripe_blockers``,
``blocked_by_targets``, ``approval_blocker_ids``, ``nonterminal_blocker_marker``,
``nonterminal_ask_blocker_marker``, ``first_ask_blocker_created_since``,
``nonterminal_ask_blockers_with_class``, ``nonterminal_ask_blocker_ids`` and
``live_ci_digest_blockers``. ``blocker_asks`` supplies ``blockers_with_ask_and_status``
and ``blockers_with_ask_status_and_pending_land``, using ``ask_flags`` and
``pending_land``; the latter also supplies ``blockers_with_status_and_pending_land``.
``undone_sources`` replaces
``sources_with_undone_blockers``. ``dependents`` answers ``blocked_by_sources``
and ``open_dependents_counts``; ``sibling_dependents`` answers
``nonterminal_sibling_dependents``. These are all ``precis.todorows.tree`` readers.
``status.open_blocker_sql`` is a predicate fragment, not a reader.

Ask for the old relation name: Content orients even inverse registry names.
In both directions Link.src is the queried id and Link.dst the other end.
Retired ends are readable (and filtered here only when requested); missing
ends are hidden, and replacements followed, by Content.links itself. Edges
the copy omitted cannot be recovered. One links call and one get serve any
number of ids. A reviewer's hold reads its source todo and that todo's
children. The sibling walk takes one links call per level, without a depth
cap, because the old recursive query had none.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Sequence
from datetime import datetime
from typing import Any

from mcp_dispatch_pg import Content, Link, Record

from precis.todocore import read, status, tags

BLOCKED_BY = "blocked-by"


def _children(content: Content, parent: int) -> Iterator[Record]:
    """Live todo children of one record, paged."""
    offset = 0
    while True:
        rows = content.find(types="todo", parent=parent, limit=1000, offset=offset)
        assert isinstance(rows, list)
        yield from rows
        if len(rows) < 1000:
            return
        offset += 1000


def ask_flags(row: Record) -> tuple[bool, bool]:
    """Metadata has an ask key (even null), and an OPEN ask-user[:…] tag."""
    return "ask" in read.meta(row), any(
        name == "ask-user" or name.startswith("ask-user:")
        for name in tags.open_names(row)
    )


def blockers(
    content: Content,
    ids: Iterable[int],
    *,
    incoming: bool = False,
    live: bool = True,
    outside: Collection[str] = (),
    types: Sequence[str] | None = None,
    ask: bool = False,
    since: datetime | None = None,
) -> list[tuple[Link, Record | None]]:
    """Oriented edge and other record, in queried-id then other-id order.

    With live=False an unreadable other record is retained as None. Named
    external ends have no old ref id and are excluded. Status defaults to
    open. No source liveness or kind filter is imposed.
    """
    asked = list(dict.fromkeys(ids))
    if not asked:
        return []
    edges = content.links(asked, types=BLOCKED_BY, incoming=incoming)
    rows = read.records(content, [e.dst for e in edges if e.dst is not None])
    out = []
    for edge in edges:
        if edge.dst is None:
            continue
        row = rows.get(edge.dst)
        if live and (row is None or row.retired_at is not None):
            continue
        if row is None:
            if outside or types is not None or ask or since is not None:
                continue
        elif (
            status.status_or_open(row) in outside
            or (types is not None and row.type not in types)
            or (ask and not any(ask_flags(row)))
            or (since is not None and row.created_at < since)
        ):
            continue
        out.append((edge, row))
    return sorted(out, key=lambda pair: (pair[0].src, pair[0].dst or 0, pair[0].id))


def dependents(
    content: Content,
    ids: Iterable[int],
    *,
    live: bool = True,
    outside: Collection[str] = (),
) -> list[tuple[Link, Record | None]]:
    """Incoming blocked-by neighbors; Link.src is the blocker, dst the dependent."""
    return blockers(content, ids, incoming=True, live=live, outside=outside)


def undone_sources(content: Content, ids: Iterable[int]) -> set[int]:
    """Sources without a live, done predecessor; omitted copy edges are unknowable."""
    return {
        edge.src
        for edge, row in blockers(content, ids, live=False)
        if row is None or row.retired_at is not None or status.status(row) != "done"
    }


def _or(*values: bool | None) -> bool | None:
    """PostgreSQL's three-valued OR, including nullable pending-land expressions."""
    return True if True in values else None if None in values else False


_SOURCE = re.compile(r"\s*td([0-9]+)\s*")


def _source(row: Record) -> int | None:
    """The todo id in ``generate.from`` (``td<n>``), or None."""
    generate = read.value(row, "generate")
    found = generate.get("from") if isinstance(generate, dict) else None
    match = _SOURCE.fullmatch(found) if isinstance(found, str) else None
    # The old SQL compared text: td007 names no todo.
    return int(match[1]) if match and str(int(match[1])) == match[1] else None


def _pending(row: Record) -> bool:
    return isinstance(read.value(row, "pending_land"), dict)


def _asks(row: Record) -> bool:
    return "ask" in read.meta(row)


def _held_sources(content: Content, sources: Iterable[int]) -> set[int]:
    """Sources that hold a reviewer: the live todo itself is pending with no
    live non-ask todo child, or a live non-ask todo child is pending."""
    held = set()
    found = read.live(content, sources, types=["todo"])
    for source in dict.fromkeys(sources):
        children = list(_children(content, source))
        nonask = [c for c in children if not _asks(c)]
        own = source in found and _pending(found[source]) and not nonask
        if own or any(_pending(c) for c in nonask):
            held.add(source)
    return held


def pending_land(content: Content, rows: Iterable[Record]) -> dict[int, bool | None]:
    """The SQL land-held expression, three-valued as PostgreSQL gives it.

    ``pending_land`` an object; or ``preland_defer_failed`` set on a done
    record; or a reviewer whose ``generate.from`` todo holds it (see
    ``_held_sources``). Ask-key presence, not its shape, excludes a child.
    """
    asked = list(rows)
    sources = {row.id: s for row in asked if (s := _source(row)) is not None}
    held = _held_sources(content, sources.values()) if sources else set()
    result: dict[int, bool | None] = {}
    for row in asked:
        meta = read.meta(row)
        generate = read.value(row, "generate")
        role = generate.get("role") if isinstance(generate, dict) else None
        reviewer = None if role is None else role == "reviewer"
        # NULL AND false is false; NULL AND true is NULL.
        source_held = sources.get(row.id) in held
        result[row.id] = _or(
            _pending(row) if "pending_land" in meta else None,
            read.text(row, "preland_defer_failed") is not None
            and status.status(row) == "done",
            reviewer if source_held else False,
        )
    return result


def blocker_asks(
    content: Content, ids: Iterable[int], *, land: bool = False
) -> list[tuple[Any, ...]]:
    """Old plan-loader rows: source, target, created, ask flags, STATUS, optional hold.

    Keep the two loaders and their production comparison on one tuple adapter.
    STATUS and the optional pending-land value retain SQL NULL as None.
    """
    rows = [(edge, row) for edge, row in blockers(content, ids) if row is not None]
    held = pending_land(content, [row for _, row in rows]) if land else {}
    return [
        (
            edge.src,
            row.id,
            row.created_at,
            *ask_flags(row),
            status.status(row),
            *((held[row.id],) if land else ()),
        )
        for edge, row in rows
    ]


def sibling_dependents(
    content: Content, ids: Iterable[int], *, outside: Collection[str] = ()
) -> dict[int, list[Record]]:
    """Per queried id, live nonterminal todo dependents sharing its nullable parent.

    The walk follows incoming blocked-by edges level by level, through other
    kinds, terminal and retired records alike, until no new record turns up;
    only the result is filtered. One links call per level for all ids.
    """
    asked = list(dict.fromkeys(ids))
    if not asked:
        return {}
    dependents_of: dict[int, set[int]] = defaultdict(set)
    seen: set[int] = set()
    frontier = set(asked)
    while frontier:
        seen |= frontier
        edges = content.links(sorted(frontier), types=BLOCKED_BY, incoming=True)
        for edge in edges:
            if edge.dst is not None:
                dependents_of[edge.src].add(edge.dst)
        frontier = {e.dst for e in edges if e.dst is not None} - seen
    reaches: dict[int, set[int]] = {}
    for id in asked:
        reached: set[int] = set()
        stack = list(dependents_of[id])
        while stack:
            current = stack.pop()
            if current not in reached:
                reached.add(current)
                stack.extend(dependents_of[current])
        reaches[id] = reached
    rows = read.records(content, set(asked).union(*reaches.values()))
    return {
        id: [
            row
            for rid, row in sorted(rows.items())
            if rid in reached
            and row.type == "todo"
            and row.retired_at is None
            and row.parent == (rows[id].parent if id in rows else None)
            and status.status_or_open(row) not in outside
        ]
        for id, reached in reaches.items()
    }

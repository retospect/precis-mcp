"""Weekly-report gripe tables read from core through Content, not the old refs.

A gripe's status is one ``STATUS:`` tagging on core, and its set time is the
closure clock; ``origin-class:`` and ``goal:`` are plain tag names. Counts
follow the old queries: retired gripes are out, a gripe is filed in the window
by its creation time and closed by a live terminal status set in the window.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any

from mcp_dispatch_pg import Content, Record

from precis import jobapi

CLOSED = ("done", "wontfix")
_AXES = ("origin-class:", "goal:")
_PAGE = 1000


def live_gripes(content: Content) -> list[Record]:
    """Every live gripe, paged past Content's single-call cap."""
    rows: dict[int, Record] = {}
    offset = 0
    while True:
        page = content.find(types="gripe", view="keywords", limit=_PAGE, offset=offset)
        assert isinstance(page, list)
        fresh = {r.id: r for r in page if r.retired_at is None}
        rows.update(fresh)
        if len(page) < _PAGE:
            return sorted(rows.values(), key=lambda r: (r.created_at, r.id))
        offset += _PAGE


def _statuses(content: Content, ids: list[int]) -> dict[int, tuple[str, datetime]]:
    """``{id: (STATUS value, when set)}`` for gripes carrying a live status."""
    out: dict[int, tuple[str, datetime]] = {}
    for start in range(0, len(ids), _PAGE):
        for t in content.tags(ids[start : start + _PAGE], namespaces="STATUS"):
            out[t.record] = (t.name.removeprefix("STATUS:"), t.set_at)
    return out


def _axis_tags(content: Content, ids: list[int]) -> dict[int, list[str]]:
    found: dict[int, list[str]] = {}
    for start in range(0, len(ids), _PAGE):
        for t in content.tags(ids[start : start + _PAGE]):
            if t.name.startswith(_AXES):
                found.setdefault(t.record, []).append(t.name)
    return found


def tables(
    conn: Any, lo: datetime, hi: datetime, now: datetime | None = None
) -> dict[str, list[dict[str, Any]]]:
    """The three gripe tables of the weekly report for ``[lo, hi)``."""
    from precis.content import bind

    now = now or datetime.now(UTC)
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    gripes = live_gripes(content)
    ids = [g.id for g in gripes]
    status = _statuses(content, ids)
    axes = _axis_tags(content, ids)

    def filed(g: Record) -> bool:
        return lo <= g.created_at < hi

    def closed(g: Record) -> bool:
        state = status.get(g.id)
        return state is not None and state[0] in CLOSED and lo <= state[1] < hi

    out: dict[str, list[dict[str, Any]]] = {
        "Gripes filed and closed": [
            {"event": "filed", "count": sum(filed(g) for g in gripes)},
            {"event": "closed", "count": sum(closed(g) for g in gripes)},
        ]
    }
    by_axis: Counter[tuple[str, str, str]] = Counter()
    for g in gripes:
        for event, hit in (("filed", filed(g)), ("closed", closed(g))):
            if hit:
                for name in set(axes.get(g.id, ())):
                    axis, _, value = name.partition(":")
                    by_axis[(event, axis, value)] += 1
    out["Gripes by origin and goal"] = [
        {"event": e, "axis": a, "value": v, "count": n}
        for (e, a, v), n in sorted(by_axis.items())
    ]
    out["Open gripes"] = [
        {
            "gripe": g.id,
            "created_UTC": g.created_at,
            "age_days": int((now - g.created_at).total_seconds() // 86400),
        }
        for g in gripes
        if status.get(g.id, ("open",))[0] not in CLOSED
    ]
    return out

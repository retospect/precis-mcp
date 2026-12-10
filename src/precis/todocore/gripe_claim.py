"""Gripe triage's candidates, its claim and the claimed gripes' reports on core.

Replaces ``todorows.queues.open_gripes_for_claim`` (``open_candidates``),
``gripes_missing_dispatch_inputs`` (``backfill_candidates``),
``todorows.data.stamp_expired_claims`` (``claim``), the lease drain of
``todorows.locks.claimed_meta`` with ``replace_meta`` (``release``) and
``todorows.body.gripe_reports_with_asks`` (``reports``).

The claim is the todo kind's lease: an expiring ``claimed-by:`` tag, here
``claimed-by:gripe-triage``. It is taken in the caller's transaction under
``Content.lock`` without waiting, and the holder's tag is read again under the
lock, so of two workers one takes a gripe and the other skips it: either the
lock is held, or the committed tag is read. The namespace is not single-valued
on core, and must not be: a backfill claim on a ``fixing`` gripe sits beside
the fixer's own ``claimed-by:`` lease. A tag leaves the record's content hash
alone, so a claim queues no derive work; it expires by itself when the worker
dies. Only the triage holder's lease excludes a gripe, as only the old
``pipeline.claimed_at`` stamp did; a fixer's lease never did.

A gripe claimed when the copy was taken carries ``pipeline.claimed_at`` in its
copied ``factory.pipeline`` state. Nothing here reads it: the frozen stamp is
history, the expiring tag is the only lease. The miss count beside it,
``pipeline.triage_misses``, still caps the candidates.

The old ``OPEN``/``FLAG`` namespaces are one on core, so report tags are given
as ``OPEN:<name>``. An ask is found through the gripe's ``blocked-by`` link or
its ``ask_of``; core cannot filter todos on undeclared data keys, so the
``ask_of`` arm scans the live todos created since the oldest gripe in the
batch. A body's time is when its text was last written (``body_written``), not
the record's last edit, which a title change also moves.

Release locks before it reads: a lease's expiry is compared and the tag
removed under the same record lock, so a release never removes a lease
another worker took after this one expired.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from mcp_dispatch_pg import Content, Record

from precis.todocore import comments, read, status, tags

#: The triage lease, in the claim namespace the todo kind uses.
HOLDER = f"{tags.CLAIM_NAMESPACE}:gripe-triage"

#: The dedup pass gets two hours to write ``dup_parents`` before triage.
DEDUP_GRACE = timedelta(hours=2)
#: A ``flood``-tagged gripe waits out its filer's hour.
FLOOD_WINDOW = timedelta(hours=1)

_PAGE = 1000


def _pages(content: Content, **filters: Any) -> Iterator[Record]:
    offset = 0
    while True:
        rows = content.find(limit=_PAGE, offset=offset, **filters)
        assert isinstance(rows, list)
        yield from rows
        if len(rows) < _PAGE:
            return
        offset += _PAGE


def held(
    content: Content, ids: Iterable[int], holder: str = HOLDER
) -> dict[int, datetime]:
    """``{id: expiry}`` of the unexpired ``holder`` leases among ids."""
    asked = list(dict.fromkeys(ids))
    if not asked:
        return {}
    return {
        t.record: t.expires_at
        for t in content.tags(asked, namespaces=tags.CLAIM_NAMESPACE)
        if t.name == holder and t.expires_at is not None
    }


def _pipeline(row: Record) -> dict[str, Any]:
    found = read.value(row, "pipeline")
    return found if isinstance(found, dict) else {}


def _under_miss_cap(row: Record, miss_pattern: str, miss_limit: int) -> bool:
    """The old ``triage_misses IS NULL OR !~ pattern OR ::int < limit``."""
    misses = _pipeline(row).get("triage_misses")
    if misses is None:
        return True
    text = misses if isinstance(misses, str) else read._jsonb_text(misses)
    return re.search(miss_pattern, text) is None or int(text) < miss_limit


def open_candidates(
    content: Content,
    *,
    now: datetime,
    reopened_tag: str,
    miss_pattern: str,
    miss_limit: int,
    flood_tag: str,
    limit: int,
    holder: str = HOLDER,
) -> list[tuple[int, bool]]:
    """``(id, reopened)`` of open gripes eligible for a lease, reopened first.

    Live ``STATUS:open`` gripes with ``dup_parents`` or older than the dedup
    grace, under the miss cap, without a live ``holder`` lease and not a
    ``flood`` gripe inside its hour; then reopened first, oldest, lowest id.
    """
    rows = list(_pages(content, types="gripe", tags=["STATUS:open"]))
    leased = held(content, [r.id for r in rows], holder)
    found = []
    for row in rows:
        names = set(tags.open_names(row))
        if "dup_parents" not in read.meta(row) and row.created_at >= now - DEDUP_GRACE:
            continue
        if row.id in leased or not _under_miss_cap(row, miss_pattern, miss_limit):
            continue
        if row.created_at > now - FLOOD_WINDOW and flood_tag in names:
            continue
        found.append((reopened_tag not in names, row.created_at, row.id))
    return [(id, not later) for later, _, id in sorted(found)[:limit]]


def backfill_candidates(
    content: Content,
    *,
    statuses: Collection[str],
    miss_pattern: str,
    miss_limit: int,
    limit: int,
    holder: str = HOLDER,
) -> list[tuple[int]]:
    """``(id,)`` of live gripes at ``statuses`` missing severity or a fix tag.

    Under the miss cap and without a live ``holder`` lease, oldest first.
    """
    rows = {
        r.id: r
        for s in statuses
        for r in _pages(content, types="gripe", tags=[f"STATUS:{s}"])
    }
    leased = held(content, rows, holder)
    found = []
    for row in rows.values():
        dispatch = read.value(row, "dispatch")
        severity = dispatch.get("severity") if isinstance(dispatch, dict) else None
        fixed = any(name.startswith("fix:") for name in tags.open_names(row))
        if severity is not None and fixed:
            continue
        if row.id in leased or not _under_miss_cap(row, miss_pattern, miss_limit):
            continue
        found.append((row.created_at, row.id))
    return [(id,) for _, id in sorted(found)[:limit]]


def claim(
    content: Content, ids: Iterable[int], *, until: datetime, holder: str = HOLDER
) -> dict[int, datetime]:
    """Lease the live gripes among ids that no one else holds: ``{id: expiry}``.

    Run inside the caller's transaction: the locks last until it ends, and a
    record another transaction holds is skipped. The lease is read again
    under the lock, so a racing claim that already committed wins.
    """
    asked = list(dict.fromkeys(ids))
    if not asked:
        return {}
    locked = content.lock(asked)
    gripes = read.live(content, locked, types=["gripe"])
    taken = held(content, gripes, holder)
    won = [id for id in locked if id in gripes and id not in taken]
    if won:
        content.tag(won, add=[holder], expires_at=until)
    return dict.fromkeys(won, until)


def release(content: Content, leases: dict[int, datetime], holder: str = HOLDER) -> int:
    """Drop the leases this claim took; one re-taken since (a new expiry) stays.

    Run inside the caller's transaction. The records are locked, waiting,
    before the expiries are read, so the comparison and the removal see the
    same lease: a claim racing this release either committed before the lock
    (a new expiry, kept) or waits behind it and skips the record. Releases on
    closed and retired gripes too. Returns the count released.
    """
    present = sorted(read.records(content, leases))
    if not present:
        return 0
    content.lock(present, wait=True)
    mine = [
        id
        for id, expiry in held(content, present, holder).items()
        if expiry == leases[id]
    ]
    if mine:
        content.tag(sorted(mine), remove=[holder])
    return len(mine)


@dataclass(frozen=True, slots=True)
class Report:
    """What triage reads of one claimed gripe, as the old report row gave it."""

    id: int
    title: str
    body: str
    created_at: datetime
    meta: dict[str, Any]
    #: The creating actor as stored (``user``, ``user:<handle>``, ``agent``,
    #: ``unknown`` …): the copy took it from the old metadata's author before
    #: ``set_by``, so the caller decides who is the owner.
    created_by: str
    #: ``OPEN:<name>`` per OPEN or FLAG tag.
    tags: tuple[str, ...]
    #: Outbound ``supersedes`` links.
    dup_count: int
    ruled_at: datetime | None
    spec_asked_at: datetime | None
    ask_todo_at: datetime | None
    ask_tag_at: datetime | None
    answered_at: datetime | None
    rec_before: str | None
    rec_after: str | None


def body_written(content: Content, row: Record) -> datetime:
    """When the record's body text was last written, not its title or data.

    Each ``version`` in the history holds the record as it was before the
    edit at its time, so the newest version whose text differs from the
    current text marks the edit that wrote it. A record never edited, or
    whose versions all carry the current text, has the body it was created
    with.
    """
    if row.edited_at is None:
        return row.created_at
    before = None
    while True:
        changes = content.history(row.id, limit=100, before=before)
        for change in changes:
            old = change.record
            if (
                change.event == "version"
                and change.subject == row.id
                and old is not None
                and old.text != row.text
            ):
                return change.at
        if len(changes) < 100:
            return row.created_at
        before = changes[-1].cursor


def _newest(stamps: Iterable[datetime]) -> datetime | None:
    return max(stamps, default=None)


def reports(
    content: Content,
    ids: Iterable[int],
    *,
    ruling_pattern: str,
    comment_kind: str,
    spec_prefix: str,
    digest: str,
    terminal_statuses: Collection[str],
    answer_pattern: str,
    recommend_prefix: str,
    priority_nudge_prefix: str,
) -> list[Report]:
    """The claimed gripes' reports and ruling-question stamps, in id order.

    ``ruling_pattern`` and ``answer_pattern`` are POSIX patterns written for
    Python's ``re`` too (``[[:space:]]`` is translated); the prefixes are
    plain text, as the old ``LIKE '<prefix>%'``.
    """
    rows = read.records(content, ids)
    ruled = re.compile(_posix(ruling_pattern))
    answer_body = re.compile(_posix(answer_pattern), re.IGNORECASE)
    terminal = {f"STATUS:{s}" for s in terminal_statuses}
    named = _asks_named(content, rows.values(), digest)
    linked: dict[int, list[int]] = {}
    for e in content.links(sorted(rows), types="blocked-by"):
        if e.src in rows and e.dst is not None:
            linked.setdefault(e.src, []).append(e.dst)
    asks = read.live(content, [d for ds in linked.values() for d in ds], types=["todo"])
    supersedes: dict[int, int] = {}
    for e in content.links(sorted(rows), types="supersedes"):
        if e.src in rows:
            supersedes[e.src] = supersedes.get(e.src, 0) + 1
    out = []
    for id, row in sorted(rows.items()):
        notes = comments.pieces(content, id, comment_kind, retired=True)
        live_notes = [n for n in notes if n.retired_at is None]
        ruled_at = _newest(
            [n.created_at for n in notes if ruled.search(n.text or "")]
            + ([body_written(content, row)] if ruled.search(row.text or "") else [])
        )
        spec_asked_at = _newest(
            n.created_at for n in notes if (n.text or "").startswith(spec_prefix)
        )
        mine = named.get(str(id), [])
        ask_todo_at = _newest(
            t.created_at
            for t in mine
            if f"STATUS:{status.status_or_open(t)}" not in terminal
        )
        by_link = [asks[d] for d in linked.get(id, []) if d in asks]
        candidates = {t.id: t for t in [*by_link, *mine]}
        reto = sorted(
            (t.name, t.set_at)
            for t in content.tags([id])
            if t.name.startswith("reto:") and not tags.closed(t.name)
        )
        answered_at = _answered_at(
            content, list(candidates.values()), id, terminal, answer_body
        )
        recommends = [
            n
            for n in live_notes
            if (n.text or "").startswith(recommend_prefix)
            and not (n.text or "").startswith(priority_nudge_prefix)
        ]
        out.append(
            Report(
                id=id,
                title=row.title or "",
                body=row.text or "",
                created_at=row.created_at,
                meta=read.meta(row),
                created_by=row.created_by or "",
                tags=tuple(f"OPEN:{name}" for name in tags.open_names(row)),
                dup_count=supersedes.get(id, 0),
                ruled_at=ruled_at,
                spec_asked_at=spec_asked_at,
                ask_todo_at=ask_todo_at,
                ask_tag_at=reto[0][1] if reto else None,
                answered_at=answered_at,
                rec_before=_recommendation(recommends, answered_at, after=False),
                rec_after=_recommendation(recommends, answered_at, after=True),
            )
        )
    return out


def _recommendation(
    notes: list[Record], answered_at: datetime | None, *, after: bool
) -> str | None:
    """The newest recommendation written before (or after) the answer."""
    if answered_at is None:
        return None
    picked = [n for n in notes if (n.created_at > answered_at) is after]
    if not picked:
        return None
    return max(picked, key=lambda n: (n.created_at, n.pos or 0, n.id)).text


def _answered_at(
    content: Content,
    asks: list[Record],
    gripe: int,
    terminal: set[str],
    answer_body: re.Pattern[str],
) -> datetime | None:
    """The newest ``answer:`` on a terminal ask the gripe is blocked by."""
    stamps: list[datetime] = []
    for ask in asks:
        names = set(tags.open_names(ask))
        asked = (
            read.text(ask, "ask_of") == str(gripe)
            or isinstance(read.value(ask, "ask"), dict)
            or any(n == "ask-user" or n.startswith("ask-user:") for n in names)
        )
        if not asked or f"STATUS:{status.status_or_open(ask)}" not in terminal:
            continue
        stamps.extend(
            n.created_at
            for n in comments.pieces(content, ask.id, "todo_comment")
            if (n.text or "").lstrip().lower().startswith("answer:")
        )
        if answer_body.search(ask.text or ""):
            stamps.append(body_written(content, ask))
    return _newest(stamps)


def _asks_named(
    content: Content, gripes: Iterable[Record], digest: str
) -> dict[str, list[Record]]:
    """Live triage asks by their ``ask_of`` text, any status.

    Core cannot filter todos on undeclared data keys, so this scans the live
    todos created since the oldest gripe asked about (an ask is minted after
    its gripe) and keeps those carrying ``digest``. Declaring ``digest`` and
    ``ask_of`` on the todo type would make it one filtered find.
    """
    oldest = min((g.created_at for g in gripes), default=None)
    if oldest is None:
        return {}
    found: dict[str, list[Record]] = {}
    for todo in _pages(content, types="todo", since=oldest):
        if read.text(todo, "digest") == digest:
            ask_of = read.text(todo, "ask_of")
            if ask_of is not None:
                found.setdefault(ask_of, []).append(todo)
    return found


def _posix(pattern: str) -> str:
    """A POSIX ``~`` pattern for Python's ``re``: only ``[[:space:]]`` differs."""
    return pattern.replace("[[:space:]]", r"\s")

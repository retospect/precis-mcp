"""Open gripes in the work view (dark-factory step 1, td540842).

``search(kind='todo', view='work')`` hangs every open gripe under the
todo root that carries its ``thread:<slug>`` tag, one row each::

    gr541348 in-build [claude] after td584321 — title

``after`` names the open ``blocked-by`` target (gr656970) when one
holds the gripe. ``<stage>`` is the gripe's STATUS tag as stored (``open → triaged →
fixing → verify``, plus the older ``ready_for_fix`` / ``in_review``); an
untagged gripe reads ``open``. ``[lane]`` is ``meta.lane`` of the gripe's
newest child job (a lane is adapter + credential pool + concurrency cap,
a field on the job, never prose); absent when the gripe has no job.

Gripes whose thread matches no rendered root go in one "unplaced" bucket
at the end of the view — the count plus the five oldest — so
``placed + unplaced == open gripes``. "Open" is every non-terminal STATUS,
the same definition as ``get(kind='gripe', id='/open')``. A gripe that
carries two thread tags hangs under both roots.

Rows are data first (td541980): :func:`root_gripes` (one root's rows) and
:func:`unplaced_gripes` (the closing bucket) return a :class:`GripeBlock`
of frozen :class:`GripeRow`, carried by :mod:`precis.todo.work_view`'s
model; :func:`render_root_gripes` / :func:`render_unplaced` format a block
as the MCP text above and the ``/work`` page formats the same rows as
HTML (``data-handle``, ``/eye`` link), so the two cannot drift.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING

from precis.mcpd.verbcall import render_verb
from precis.store._secret_scope import secret_fence, secret_fence_for
from precis.todo import views
from precis.todo.blocked import open_blocked_by
from precis.utils import handle_registry

if TYPE_CHECKING:
    from precis.store import Ref, Store

THREAD_PREFIX = "thread:"
#: Gripe rows shown under one root before the ``… +N`` line.
MAX_GRIPES_PER_ROOT = 15
#: Oldest unplaced gripes listed in the closing bucket.
UNPLACED_SHOWN = 5
#: Indent of a gripe row: one level below the root's children.
_INDENT = "    "
#: STATUS values in ladder order, the row sort; a value outside it
#: (vocabulary drift) sorts last.
_STAGE_ORDER = (
    "open",
    "triaged",
    "fixing",
    "ready_for_fix",
    "in_review",
    "verify",
    "auto_verify",
    "user_verify",
    "needs_spec",
    "parked",
)
_STAGE_RANK = {s: i for i, s in enumerate(_STAGE_ORDER)}


@dataclass(frozen=True)
class GripeRow:
    """One open gripe. ``stage`` is its STATUS tag value and ``lane`` the
    newest child job's ``meta.lane`` (``""`` with no job; module
    docstring); ``created_at`` is the web age column; ``threads`` every
    ``thread:`` slug it carries (a row hung under one root may carry
    others)."""

    ref_id: int
    title: str
    stage: str
    lane: str
    created_at: datetime
    threads: tuple[str, ...]
    #: Open blocked-by target handles in id order (``td<N>`` / ``gr<N>``,
    #: the sequencing pair gr656970 — a blocked gripe names what holds it).
    after: tuple[str, ...] = ()
    #: ``gr<id>`` — the click / ``get`` handle.
    handle: str = ""


@dataclass(frozen=True)
class GripeBlock:
    """The rows one view section shows, plus what the cap left out.
    ``hidden`` rows are not in ``rows``; ``more`` is the call that lists
    them."""

    rows: tuple[GripeRow, ...] = ()
    hidden: int = 0
    more: str = ""


def thread_slugs(tags: list[str]) -> tuple[str, ...]:
    """The ``<slug>`` of every ``thread:<slug>`` tag, sorted, deduped."""
    return tuple(
        sorted(
            {
                t[len(THREAD_PREFIX) :]
                for t in tags
                if t.startswith(THREAD_PREFIX) and len(t) > len(THREAD_PREFIX)
            }
        )
    )


def _terminal_tags() -> list[str]:
    # Lazy: the numeric-ref base pulls the handler stack in. Parked is
    # off the open queue too (gr543711) — the live-excluded set.
    from precis.handlers._numeric_ref import _live_excluded_tags

    return sorted(_live_excluded_tags("gripe"))


def _open_gripes(store: Store, *, tags: list[str] | None = None) -> list[Ref]:
    return store.list_refs(
        kind="gripe",
        tags=tags,
        exclude_tags=_terminal_tags(),
        order_by="created_asc",
        limit=5000,
    )


def _lanes(store: Store, gripe_ids: list[int]) -> dict[int, str]:
    """``{gripe id: lane}`` from each gripe's newest child job's
    ``meta.lane`` (one query); a gripe with no job, or a job naming no
    lane, is absent."""
    if not gripe_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT ON (parent_id) parent_id, meta->>'lane' "
            "FROM refs WHERE parent_id = ANY(%s) AND kind = 'job' "
            "AND retired_at IS NULL "
            f"AND {secret_fence('refs', path='gripe_lanes')} "
            f"AND {secret_fence_for('parent_id', path='gripe_lanes')} "
            "ORDER BY parent_id, created_at DESC, ref_id DESC",
            (gripe_ids,),
        ).fetchall()
    return {int(pid): str(lane) for pid, lane in rows if lane}


def _stage(tags: list[tuple[str, str]]) -> str:
    """The STATUS tag value; an untagged gripe reads ``open``."""
    return next((v for ns, v in tags if ns == "STATUS"), "open")


def _rows(store: Store, refs: list[Ref]) -> list[GripeRow]:
    """Rows for ``refs`` in the order given (one query for the tags, one
    for the lanes, one for the open blocked-by targets)."""
    tag_rows = store.ref_tags_bulk([r.id for r in refs])
    lanes = _lanes(store, [r.id for r in refs])
    blocked = open_blocked_by(store, [r.id for r in refs])
    out: list[GripeRow] = []
    for ref in refs:
        open_tags = [v for ns, v in tag_rows.get(ref.id, []) if ns == "OPEN"]
        out.append(
            GripeRow(
                ref_id=ref.id,
                handle=_handle(ref.id),
                title=ref.title or "",
                stage=_stage(tag_rows.get(ref.id, [])),
                lane=lanes.get(ref.id, ""),
                created_at=ref.created_at,
                threads=thread_slugs(open_tags),
                after=tuple(
                    handle_registry.try_format(kind, tid) or f"{kind}:{tid}"
                    for kind, tid in blocked.get(ref.id, ())
                ),
            )
        )
    return out


def gripes_by_thread(store: Store) -> dict[str, list[GripeRow]]:
    """``{slug: rows}`` over every open gripe carrying a ``thread:`` tag;
    a gripe with several threads appears under each. Rows are ordered by
    stage, then id."""
    refs = _open_gripes(store)
    out: dict[str, list[GripeRow]] = {}
    for row in _rows(store, refs):
        for slug in row.threads:
            out.setdefault(slug, []).append(row)
    for rows in out.values():
        rows.sort(key=lambda r: (_STAGE_RANK.get(r.stage, 99), r.ref_id))
    return out


def _handle(ref_id: int) -> str:
    return handle_registry.try_format("gripe", ref_id) or f"gripe:{ref_id}"


def _first_line(title: str, cap: int = 72) -> str:
    line = title.split("\n", 1)[0].strip()
    return line if len(line) <= cap else line[: cap - 1].rstrip() + "…"


def render_gripe_rows(rows: list[GripeRow], *, indent: str = _INDENT) -> list[str]:
    """One ``gr<id> <stage> [lane] after td<N> — title`` line per row."""
    out = []
    for r in rows:
        cells = [r.handle, r.stage]
        if r.lane:
            cells.append(f"[{r.lane}]")
        if r.after:
            cells.append(f"after {','.join(r.after)}")
        out.append(f"{indent}{' '.join(cells)} — {_first_line(r.title)}")
    return out


def root_gripes(store: Store, root_tags: list[str]) -> GripeBlock:
    """The open gripes tagged with any of the root's ``thread:`` slugs
    (``root_tags`` are the root's open tags), by stage then id, capped
    at :data:`MAX_GRIPES_PER_ROOT`."""
    slugs = thread_slugs(root_tags)
    if not slugs:
        return GripeBlock()
    seen: set[int] = set()
    refs: list[Ref] = []
    for slug in slugs:
        for ref in _open_gripes(store, tags=[f"{THREAD_PREFIX}{slug}"]):
            if ref.id not in seen:
                seen.add(ref.id)
                refs.append(ref)
    if not refs:
        return GripeBlock()
    rows = _rows(store, refs)
    rows.sort(key=lambda r: (_STAGE_RANK.get(r.stage, 99), r.ref_id))
    return GripeBlock(
        rows=tuple(rows[:MAX_GRIPES_PER_ROOT]),
        hidden=max(0, len(rows) - MAX_GRIPES_PER_ROOT),
        more=f"{render_verb('search', 'gripe', tags=[f'{THREAD_PREFIX}{slugs[0]}'])}",
    )


def render_root_gripes(block: GripeBlock) -> list[str]:
    """A root's gripe rows as MCP text lines (empty for an empty block)."""
    out = render_gripe_rows(list(block.rows))
    if block.hidden:
        out.append(f"{_INDENT}… +{block.hidden} more gripes — {block.more}")
    return out


def _rendered_root_ids(store: Store, served: set[int]) -> set[int]:
    """The served roots the view renders as roots: a served todo that sits
    inside another served root's tree renders there instead."""
    refs = store.fetch_refs_by_ids(set(served))
    rendered: set[int] = set()
    for rid, ref in refs.items():
        seen = {rid}
        parent = ref.parent_id
        nested = False
        while parent is not None and parent not in seen:
            if parent in served:
                nested = True
                break
            seen.add(parent)
            up = store.fetch_refs_by_ids({parent}).get(parent)
            parent = up.parent_id if up is not None else None
        if not nested:
            rendered.add(rid)
    return rendered


def unplaced_gripes(store: Store, served: set[int]) -> GripeBlock:
    """The "unplaced" bucket: open gripes whose thread matches no rendered
    root — the :data:`UNPLACED_SHOWN` oldest as rows, the rest as
    ``hidden`` (so ``len(rows) + hidden`` is the bucket's count)."""
    roots = store.fetch_refs_by_ids(_rendered_root_ids(store, served))
    root_tags = views._all_open_tags(store, list(roots))
    placed_threads: set[str] = set()
    for tags in root_tags.values():
        placed_threads.update(thread_slugs(tags))
    refs = _open_gripes(store)
    tag_rows = store.ref_tags_bulk([r.id for r in refs])
    unplaced = [
        r
        for r in refs
        if not placed_threads.intersection(
            thread_slugs([v for ns, v in tag_rows.get(r.id, []) if ns == "OPEN"])
        )
    ]
    if not unplaced:
        return GripeBlock()
    return GripeBlock(
        rows=tuple(_rows(store, unplaced[:UNPLACED_SHOWN])),
        hidden=max(0, len(unplaced) - UNPLACED_SHOWN),
        more='get {"path": "gripe/get", "id": "/open"}',
    )


#: A ``hold:no-dispatch`` older than this many days is listed for review.
HOLD_REVIEW_DAYS = 14
HOLD_TAG = "hold:no-dispatch"
#: The ``ref_events`` row a hold's ``reason=`` rides on (payload ``reason``).
HOLD_EVENT = "hold"

#: A review date inside a hold reason: ``review by 2026-12-01``,
#: ``until 2026-12-01``, … — word-bounded so version-looking prose
#: (``fix-2026-12``) is not read as a date.
_REVIEW_DATE = re.compile(
    r"\b(?:review(?:\s+(?:by|on|at))?|until|till|by)\s*:?\s*"
    r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)",
    re.IGNORECASE,
)
#: Longest rendered hold line, in UTF-8 bytes — bounds one row's cost so
#: the budget fit below can reserve for the frame and still emit every
#: selected row whole (td765975 review).
HOLD_LINE_BYTES = 300
HOLD_PAGE_MAX = 50
#: Bytes of the hold section that are not rows — the leading blank, the
#: header and the continuation line — reserved before rows are fitted so
#: all three emit whole under the budget (td765975 review).
HOLD_FRAME_BYTES = 320
#: Slack a caller leaves under the effective result cap for the runtime's
#: hint/cost suffix (mirrors memory's ``_PAGED_FOOTER_BYTES``): the fitted
#: section plus that suffix stays under the cap, so the generic line cut
#: never engages and the continuation is never the line it removes.
HOLD_FIT_RESERVE = 400
#: Alphabetic characters a hold reason must carry beyond its review-date
#: expression — a bare deadline (``until 2026-12-01``) says when, not why
#: (td765975 review).
_HOLD_WHY_MIN_LETTERS = 3


def hold_review_date(reason: str) -> str | None:
    """The ``YYYY-MM-DD`` review date a hold reason must carry (td765975:
    a hold without a date outlives its cause silently — the tag door
    refuses those, and the listing displays the date as its own field so
    a long reason cannot hide it)."""
    for m in _REVIEW_DATE.finditer(reason):
        try:
            date.fromisoformat(m.group(1))
        except ValueError:
            continue
        return m.group(1)
    return None


def hold_reason_has_why(reason: str) -> bool:
    """The reason says why the hold exists, not only until when — what
    remains once every review-date expression is removed still carries
    prose (td765975 review: ``until 2026-12-01`` alone is a deadline,
    not a reason)."""
    rest = _REVIEW_DATE.sub(" ", reason)
    return sum(c.isalpha() for c in rest) >= _HOLD_WHY_MIN_LETTERS


@dataclass(frozen=True)
class HoldRow:
    """One open gripe held ``hold:no-dispatch`` past the review age."""

    handle: str
    title: str
    since: datetime
    set_by: str
    reason: str
    #: The ``YYYY-MM-DD`` review date, as its own field — never cut by
    #: the display-width truncation that bounds ``reason`` (td765975).
    review_by: str | None = None


@dataclass(frozen=True)
class HoldBlock:
    """Oldest visible holds and the number of newer visible holds omitted."""

    rows: tuple[HoldRow, ...] = ()
    hidden: int = 0


HOLD_PAGE = 50


def stale_holds(
    store: Store,
    *,
    page: int = 1,
    per_page: int = HOLD_PAGE,
    offset: int | None = None,
) -> HoldBlock:
    """Visible open gripes whose ``hold:no-dispatch`` is older than 14 days,
    oldest hold first, with the reason, who set it and the review date.
    Who-set-it prefers the same hold event as the reason, then
    ``ref_tags.principal`` (``slice:…``/``user:…``/``worker:…``, migration
    0287) over the closed-actors ``set_by``; the reason is the newest
    ``hold`` event at/after the tag row's ``created_at`` — a hold lifted
    and re-set never inherits the earlier hold's reason — and reads
    ``(none recorded)`` for a hold set before reasons were required. The
    review date rides only the event's ``review_by`` field — an event
    written before that field existed shows none, and the reason text is
    never re-parsed for one (gr761331 review, td765975). ``offset``
    resumes the oldest-first walk at an exact row — the continuation a
    budget-fitted page prints — and wins over ``page`` (td765975 review)."""
    terminal = _terminal_tags()
    page = max(page, 1)
    per_page = max(1, min(per_page, HOLD_PAGE_MAX))
    off = (page - 1) * per_page if offset is None else max(0, offset)
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.ref_id, r.title, rt.created_at,
                   COALESCE(
                     (SELECT e.payload->>'set_by' FROM ref_events e
                       WHERE e.ref_id = r.ref_id AND e.event = %s
                         AND e.ts >= rt.created_at
                       ORDER BY e.event_id DESC LIMIT 1),
                     rt.principal, rt.set_by) AS set_by,
                   (SELECT e.payload->>'reason' FROM ref_events e
                     WHERE e.ref_id = r.ref_id AND e.event = %s
                       AND e.ts >= rt.created_at
                     ORDER BY e.event_id DESC LIMIT 1),
                   (SELECT NULLIF(e.payload->>'review_by', '')
                     FROM ref_events e
                     WHERE e.ref_id = r.ref_id AND e.event = %s
                       AND e.ts >= rt.created_at
                     ORDER BY e.event_id DESC LIMIT 1),
                   count(*) OVER () AS total
            FROM refs r
            JOIN ref_tags rt ON rt.ref_id = r.ref_id
            JOIN tags t ON t.tag_id = rt.tag_id
            WHERE r.kind = 'gripe' AND r.retired_at IS NULL
              AND {secret_fence("r", path="stale_holds")}
              AND t.namespace = 'OPEN' AND t.value = %s
              AND rt.created_at < now() - make_interval(days => %s)
              AND NOT EXISTS (
                SELECT 1 FROM ref_tags x JOIN tags xt ON xt.tag_id = x.tag_id
                WHERE x.ref_id = r.ref_id
                  AND xt.namespace || ':' || xt.value = ANY(%s))
            ORDER BY rt.created_at, r.ref_id
            LIMIT %s OFFSET %s
            """,
            (
                HOLD_EVENT,
                HOLD_EVENT,
                HOLD_EVENT,
                HOLD_TAG,
                HOLD_REVIEW_DAYS,
                terminal,
                per_page,
                off,
            ),
        ).fetchall()
    return HoldBlock(
        rows=tuple(
            HoldRow(
                handle=_handle(int(rid)),
                title=title or "",
                since=since,
                set_by=str(set_by or "?"),
                reason=str(reason or "(none recorded)"),
                review_by=review_by,
            )
            for rid, title, since, set_by, reason, review_by, _ in rows
        ),
        hidden=max(rows[0][-1] - off - len(rows), 0) if rows else 0,
    )


def _hold_line(h: HoldRow) -> str:
    review = f" — review by {h.review_by}" if h.review_by else ""
    line = (
        f"  {h.handle} since {h.since:%Y-%m-%d} by {h.set_by}{review} — "
        f"{h.reason[:160]} — {_first_line(h.title, 60)}"
    )
    return (
        line.encode()[:HOLD_LINE_BYTES].decode(errors="ignore")
        if len(line.encode()) > HOLD_LINE_BYTES
        else line
    )


def render_stale_holds(
    holds: HoldBlock,
    *,
    offset: int = 0,
    budget: int | None = None,
    min_rows: int = 1,
) -> list[str]:
    """The stale-hold section as MCP text lines (empty for none).

    ``offset`` is the walk row ``holds.rows[0]`` sits at; the continuation
    names ``offset + shown`` so the next page starts at the first unshown
    row. With ``budget`` (bytes for the whole section) the rows are fitted
    so the frame — header and continuation — plus every emitted row lands
    under it whole: the runtime's byte cut then never removes the
    continuation, and no shown row is counted that the cut would drop
    (td765975 review). ``min_rows=1`` keeps the first row even over budget
    so a paged walk always advances; a caller appending the section to a
    larger listing passes ``min_rows=0`` and may show none.
    """
    if not holds.rows:
        return []
    lines = [_hold_line(h) for h in holds.rows]
    shown = len(lines)
    if budget is not None:
        room = budget - HOLD_FRAME_BYTES
        used = 0
        shown = 0
        for line in lines:
            cost = len(line.encode("utf-8")) + 1
            if shown >= min_rows and used + cost > room:
                break
            used += cost
            shown += 1
    remaining = holds.hidden + (len(lines) - shown)
    overflow = f", +{remaining} more" if remaining else ""
    out = [
        "",
        f"holds to review ({shown} shown{overflow}) — {HOLD_TAG} older than "
        f"{HOLD_REVIEW_DAYS}d, oldest first; lift one with "
        'create {"path": "gripe/tag", "id": "<N>", "remove": ["hold:no-dispatch"]}',
    ]
    if remaining:
        out.insert(
            2,
            f"  more holds: {render_verb('get', 'gripe', id='/holds', offset=(offset + shown))}",
        )
    out.extend(lines[:shown])
    return out


def render_unplaced(block: GripeBlock) -> list[str]:
    """The unplaced bucket as MCP text lines (empty for an empty block)."""
    if not block.rows:
        return []
    count = len(block.rows) + block.hidden
    out = ["", f"unplaced gripes ({count}) — open, thread matches no root"]
    out.extend(render_gripe_rows(list(block.rows), indent="  "))
    if block.hidden:
        out.append(f"  … +{block.hidden} newer — {block.more}")
    return out


__all__ = [
    "HOLD_FIT_RESERVE",
    "HOLD_PAGE",
    "HOLD_PAGE_MAX",
    "MAX_GRIPES_PER_ROOT",
    "UNPLACED_SHOWN",
    "GripeBlock",
    "GripeRow",
    "HoldBlock",
    "HoldRow",
    "gripes_by_thread",
    "hold_reason_has_why",
    "hold_review_date",
    "render_gripe_rows",
    "render_root_gripes",
    "render_stale_holds",
    "render_unplaced",
    "root_gripes",
    "stale_holds",
    "thread_slugs",
    "unplaced_gripes",
]

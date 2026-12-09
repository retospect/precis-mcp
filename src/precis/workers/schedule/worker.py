"""Schedule worker — Slice 4 of the closed todo-tree-plan spec, extended
to also fire **push delivery** (the retired ``kind='cron'`` mechanism,
folded onto the recurring facet).

Why cron folded in: cron was push-notify (pg_notify → asa_bot) while
recurring todos are pull-into-queue — mechanically different, but two
mental models for "a thing that happens on a schedule" cost more than
the difference is worth. Anyone scheduling a reminder first had to pick
between two kinds, each with its own put-shape, views, and skill, over
data that mostly duplicated (a schedule + a fire history). Both
behaviours are now fields on one recurring todo: ``meta.deliver`` makes
a due tick push instead of minting a subtask.

Walks every ``todo`` whose ``meta.schedule`` is non-null (§M facet
normalization: this presence check IS "recurring" — the old
``level:recurring`` tag was redundant and is retired), computes ticks
since the last spawn event, and mints one ordinary worker-mintable
subtask child per due tick. The Watches umbrella is seeded on first run
via :func:`ensure_watches_root` so the second panel of ``view='roots'``
has somewhere to anchor.

Two schedule shapes, two tick actions
======================================

* ``meta.schedule.cron`` (recurring) — the existing per-tick spawn loop
  below. When the recurring ALSO carries ``meta.deliver = {'target': ...}``,
  a due tick fires a push notify (:func:`_fire_delivery_conn`) instead of
  minting a subtask — the tick's action *is* the delivery, matching how
  the retired cron kind never touched the todo queue either.
* ``meta.schedule.at`` (one-shot) — a single absolute fire time (the
  "remind me in/at" case). :func:`_process_one_shot` decides fire / wait /
  expire and, once resolved, tags the recurring root ``STATUS:done`` so it
  never re-fires — a one-shot is a recurring (``meta.schedule`` set) node
  that retires itself after its one tick.

Guards (in order, per the plan):

1. **Folder skip** — refs with ``meta.schedule is None`` (the Watches
   umbrella, and any future "folder" recurring) are walked but
   never spawn anything.
2. **Paused / resolved skip** — recurrings tagged ``STATUS:paused`` (or,
   for a one-shot, already resolved to ``STATUS:done``) are skipped.
3. **Idempotency** — queue-mode: each candidate tick stamps the spawned
   child with ``meta.spawned_for_tick='YYYY-MM-DDTHH:MM'``. Delivery-mode
   (``meta.deliver`` set): the same stamp lives on a ``schedule:deliver``
   ``ref_events`` row instead (no child to stamp). Either way, a second
   pass on the same tick is a no-op.
4. **Collision-skip** (queue-mode only) — when the previous spawned
   child is still genuinely in flight (no ``STATUS:done``-class tag
   AND its work isn't settled — no job minted yet, a job still
   non-terminal or cancelled-pending-re-mint, or a live child todo
   remains), the new tick is skipped. A stalled queue doesn't pile
   up; the nursery sweep surfaces the stuck leaf. Delivery-mode has
   no queue item to collide with, so this guard doesn't apply there.
5. **Backfill policy** — when the schedule's ``backfill_missed`` is
   ``False`` (the default), only the most recent tick is considered;
   missed ticks for weather / news are dropped. ``True`` walks every
   missed tick since the last spawn, so birthdays catch up.

Settled-tick close (gr601246)
==============================

A spawned child whose minted jobs all went terminal
(``succeeded``/``failed``) with no live ``kind='todo'`` child is
*settled*, not in flight — the same judgement collision-skip already
makes to keep the cadence moving (gr592215). The ``STATUS`` flip that
was supposed to land on such a tick is the auto_check pass's
``child_job_succeeded`` evaluator — a *sampled* sweep whose latency is
unbounded, so every settled tick lingered ``STATUS:open`` (6/h on
``release_poll`` alone) and ``view='doable'``, loop-completion and the
ask/rescue counters all read it as live work. Two closers now own it:

* :func:`_close_settled_tick_children_conn` runs inside the
  per-recurring claim, before the tick loop — a settled instance
  flips ``STATUS:done`` (``won't-do`` when no job succeeded) on the
  same pass that mints its successor, or sooner.
* :func:`sweep_settled_tick_instances` is the global backstop: it
  closes settled instances older than one cadence under recurrings the
  pass didn't claim (paused, lock-held, past ``limit``).

Only ``STATUS:open`` children are ever closed — an operator's own
``doing``/``blocked``/``paused`` mark wins over hygiene.

The worker is sql + python only — no LLM calls — and stays in the
default ``precis worker`` rotation alongside ``auto_check``.

Multi-host concurrency
======================

Each recurring is processed under a per-row exclusive lock
(``SELECT … FROM refs … FOR UPDATE SKIP LOCKED``) opened inside a
``store.tx()`` block. The lock spans the full claim-check-spawn
sequence including the ``meta.spawned_for_tick`` write — so two
workers (same host or different hosts) racing on the same recurring
serialise cleanly. The loser's ``SELECT`` returns no row and it
moves on to the next candidate.

Crash safety: the lock is bound to the connection's transaction.
If the process dies hard (OOM, network partition, ``kill -9``),
Postgres rolls the tx back and releases the lock at the next
deadlock-check / connection-cleanup cycle. No heartbeat, no TTL
reaper, no stale-row sweeper. Same property the ingest claim
(``ingest/claim.py``) relies on, scaled down to per-row.

The pass on core
================

With todos on core and jobs on ``job.run`` the pass reads and writes
through :mod:`precis.todocore.schedule` (:func:`_run_core_pass`): the
claim is ``Content.lock`` without waiting, held for the transaction that
checks the stamp and mints; the tick child is a todo mint with the
``spawned_for_tick`` data key, under the recurring in the tree. Cron
ticks only, for now: one-shots, push deliveries, deliverable retries and
the settled-tick close are not on core yet and each skip leaves a line in
``extra['notes']`` (a recurring with ``deliver`` still gets its tick
minted). Todos and jobs on different layouts refuse the pass.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from precis import jobapi
from precis.errors import BadInput
from precis.jobrows.history import planning as jobrow_history
from precis.store import Store
from precis.todocore import read as core_read
from precis.todocore import schedule as core_schedule
from precis.todorows import activity as todorow_activity
from precis.todorows import data as todorow_data
from precis.todorows import locks as todorow_locks
from precis.todorows.schedule_candidates import (
    CRON_INELIGIBLE_STATUSES,
    CRON_INELIGIBLE_STATUSES_SQL,
    IS_ONE_SHOT_SQL,
    ONE_SHOT_INELIGIBLE_STATUSES,
    ONE_SHOT_INELIGIBLE_STATUSES_SQL,
    WATCHES_BUILTIN,
    eligible_recurring_ids,
)
from precis.workers._mint import JOB_TERMINAL_STATUSES
from precis.workers.runner import BatchResult
from precis.workers.schedule.parse import (
    Schedule,
    one_shot_action,
    parse_schedule,
    tick_gap_before,
    ticks_since,
)
from precis.workers.schedule.seed import ensure_watches_root
from precis.workers.sweeper import STUCK_JOB_HOURS

log = logging.getLogger(__name__)


def run_schedule_pass(
    store: Store, *, limit: int = 50, now: datetime | None = None
) -> BatchResult:
    """One sweep of the recurring queue.

    With todos on core (``PRECIS_CORE_KINDS``) and jobs on ``job.run``
    (``PRECIS_JOB_RUN``) the pass runs :func:`_run_core_pass`; with exactly
    one of the two it refuses (:func:`_require_one_layout`).

    Returns a :class:`BatchResult` where:

    * ``claimed`` = number of recurring refs inspected this pass
    * ``ok`` = number of subtasks minted (one per due tick)
    * ``failed`` = number of ticks **skipped** (collision-skip, or
      stamps that already existed)
    * ``extra['ticks_closed']`` = settled tick instances flipped to a
      terminal ``STATUS`` this pass (the per-recurring close +
      :func:`sweep_settled_tick_instances`; gr601246)

    The naming follows the shared ``BatchResult`` shape; ``failed``
    here is not a software failure but the "didn't spawn this tick"
    counter that the operator may want to see in metrics.
    """
    if _require_one_layout():
        return _run_core_pass(store, limit=limit, now=now or datetime.now(UTC))
    # Seed the umbrella first so the panel renders even before the
    # operator creates any explicit recurrings.
    try:
        ensure_watches_root(store)
    except Exception:
        # Don't let a transient seed failure (race, transient DB
        # error) kill the pass — the umbrella shows up on the next
        # tick. Log loudly so a persistent failure gets noticed.
        log.exception("schedule: ensure_watches_root failed")

    now = now or datetime.now(UTC)
    try:
        n_retried = mint_deliverable_retries(store, now=now)
    except Exception:
        log.exception("schedule: deliverable retry sweep failed")
        n_retried = 0
    try:
        n_closed = sweep_settled_tick_instances(store, now=now)
    except Exception:
        log.exception("schedule: settled-tick sweep failed")
        n_closed = 0

    candidate_ids = _candidate_recurring_ids(store, limit=limit)
    if not candidate_ids:
        return BatchResult(
            handler="schedule",
            claimed=0,
            ok=n_retried,
            failed=0,
            extra={"ticks_closed": n_closed},
        )

    n_claimed = 0
    n_spawned = n_retried
    n_skipped = 0
    for rec_id in candidate_ids:
        try:
            claimed, spawned, skipped, closed = _claim_and_process(
                store, rec_id, now=now
            )
        except Exception:
            # Bad schedule shape, missing index, etc. — log and
            # continue. The handler boundary validates at write time,
            # so a bad ``meta.schedule`` here is a pre-existing row
            # or a system-modified meta.
            log.exception("schedule: failed to process recurring id=%d", rec_id)
            n_skipped += 1
            continue
        n_claimed += claimed
        n_spawned += spawned
        n_skipped += skipped
        n_closed += closed

    return BatchResult(
        handler="schedule",
        claimed=n_claimed,
        ok=n_spawned,
        failed=n_skipped,
        extra={"ticks_closed": n_closed},
    )


# ── the pass on core (first half: recurring ticks) ────────────────


class MixedLayout(RuntimeError):
    """Todos and jobs are on different layouts; the pass refuses to run."""


def _require_one_layout() -> bool:
    """True when todos and jobs are both on core, False when neither is.

    The pass reads a tick's runs to decide whether it is settled and mints
    the todos dispatch turns into runs, so one layout must hold both.
    """
    todos = core_read.on_core("todo")
    jobs = jobapi.on_run()
    if todos != jobs:
        raise MixedLayout(
            "schedule: todos and jobs are on different layouts "
            f"(todo on core: {todos}, job.run: {jobs}); set PRECIS_CORE_KINDS "
            "to include todo and PRECIS_JOB_RUN=1 together, or neither"
        )
    return todos


#: Pass-result lines naming work this slice leaves to the second half.
NOTES_KEY = "notes"


def _run_core_pass(store: Store, *, limit: int, now: datetime) -> BatchResult:
    """The schedule pass on core: mint due ticks of cron recurrings.

    One-shot schedules, push deliveries, deliverable retries and the
    settled-tick close are not on core yet: each is skipped with a line in
    ``extra['notes']``; one-shots are neither claimed nor counted against
    ``limit``. A recurring with ``deliver`` still gets its tick
    minted. The Watches umbrella is not seeded: the copy carries it.
    """
    with store.pool.connection() as conn:
        content = core_read.reader(conn)
        found = core_schedule.candidates(
            content,
            conn,
            excluded_builtin=WATCHES_BUILTIN,
            one_shot_ineligible=ONE_SHOT_INELIGIBLE_STATUSES,
            cron_ineligible=CRON_INELIGIBLE_STATUSES,
            limit=limit,
        )
    n_claimed = n_spawned = n_skipped = 0
    notes = [_one_shot_note(rec_id) for rec_id in found.one_shot]
    for rec_id in found.cron:
        try:
            claimed, spawned, skipped, note = _claim_and_process_core(
                store, rec_id, now=now
            )
        except Exception:
            log.exception("schedule: failed to process recurring id=%d", rec_id)
            n_skipped += 1
            continue
        n_claimed += claimed
        n_spawned += spawned
        n_skipped += skipped
        if note:
            notes.append(note)
    return BatchResult(
        handler="schedule",
        claimed=n_claimed,
        ok=n_spawned,
        failed=n_skipped,
        extra={"ticks_closed": 0, NOTES_KEY: notes},
    )


def _one_shot_note(rec_id: int) -> str:
    return f"td{rec_id}: one-shot schedule not on core yet; skipped"


def _claim_and_process_core(
    store: Store, rec_id: int, *, now: datetime
) -> tuple[int, int, int, str | None]:
    """Claim one recurring on core and mint its due ticks in one transaction.

    Returns ``(claimed, spawned, skipped, note)``. The claim is
    ``Content.lock`` without waiting: a recurring another worker holds is
    skipped, and that worker's stamped child makes the next pass a no-op.
    """
    with store.pool.connection() as conn, conn.transaction():
        content = core_read.reader(conn)
        rec = core_schedule.claim(
            content,
            rec_id,
            excluded_builtin=WATCHES_BUILTIN,
            one_shot_ineligible=ONE_SHOT_INELIGIBLE_STATUSES,
            cron_ineligible=CRON_INELIGIBLE_STATUSES,
        )
        if rec is None:
            return (0, 0, 0, None)
        if not rec.schedule:
            return (1, 0, 0, None)
        schedule = parse_schedule(rec.schedule)
        if schedule.at is not None:
            # Turned into a one-shot since the candidate read.
            return (1, 0, 0, _one_shot_note(rec.id))
        ticks = ticks_since(rec.last_fired, schedule, now=now)
        spawned = skipped = 0
        for tick in ticks:
            stamp = tick.isoformat(timespec="minutes")
            if core_schedule.stamped(content, rec.id, stamp, tick=tick):
                skipped += 1
                continue
            if core_schedule.open_previous_tick(
                content,
                conn,
                rec.id,
                since=now - timedelta(hours=STUCK_JOB_HOURS),
                settled_job_statuses=_TICK_SETTLED_JOB_STATUSES,
            ):
                log.info(
                    "schedule: rec id=%d skipping tick %s (previous still open)",
                    rec.id,
                    stamp,
                )
                skipped += 1
                continue
            child = core_schedule.mint_tick(
                content,
                conn,
                rec,
                title=_render_child_title({"title": rec.title}, tick),
                stamp=stamp,
                fired_at=now,
            )
            log.info(
                "schedule: rec id=%d spawned child id=%d for tick %s",
                rec.id,
                child,
                stamp,
            )
            spawned += 1
        note = None
        if rec.deliver and spawned:
            note = (
                f"td{rec.id}: delivery to {rec.deliver.get('target')} skipped, "
                "not on core yet; tick minted"
            )
        return (1, spawned, skipped, note)


#: Meta key a deliverable job stamps on its tick todo to ask for one more
#: attempt at that instant (``precis.workers.job_types.briefing``, gr347551).
DELIVERABLE_RETRY_AT = "deliverable_retry_at"


def mint_deliverable_retries(store: Store, *, now: datetime) -> int:
    """Re-mint tick children whose deliverable asked to be retried by now.

    A budget-paused deliverable (the morning briefing) stamps
    ``meta.deliverable_retry_at`` on its tick todo instead of failing. Once
    that instant passes, mint a fresh sibling tick under the same recurring
    — same ``job_type``/``params``, stamp ``<tick>~retry<n>`` — and move
    the stamp to ``deliverable_retried_at`` so it fires once. The deadline
    is the deliverable's own call (it stops stamping past it), so this
    sweep needs no policy. Rows are locked ``SKIP LOCKED`` for multi-host
    safety, like the per-recurring claim. Returns the number minted.
    """
    n = 0
    with store.tx() as conn:
        rows = todorow_locks.due_deliverable_retry_todos(
            conn, retry_at_key=DELIVERABLE_RETRY_AT, now=now
        )
        for child_id, child_meta, rec_id, title, executor, job_type, params in rows:
            meta = dict(child_meta or {})
            base = str(
                meta.get("deliverable_tick") or meta.get("spawned_for_tick") or ""
            )
            attempt = int(meta.get("deliverable_attempt") or 0) + 1
            rec = {
                "id": int(rec_id),
                "title": title,
                "executor": executor,
                "job_type": job_type,
                "params": params,
            }
            _mint_child_conn(
                store,
                conn,
                rec,
                tick=now,
                stamp=f"{base}~retry{attempt}",
                extra_meta={"deliverable_tick": base, "deliverable_attempt": attempt},
            )
            todorow_data.consume_deliverable_retry(
                conn,
                retry_at_key=DELIVERABLE_RETRY_AT,
                retried_at=now.isoformat(),
                ref_id=int(child_id),
            )
            n += 1
    return n


# ── candidate enumeration (unlocked) ──────────────────────────────


def _candidate_recurring_ids(store: Store, *, limit: int) -> list[int]:
    """Return ref ids that *might* need ticking this pass.

    Pure SELECT — no locks held. The per-row claim happens later
    inside :func:`_claim_and_process` under ``FOR UPDATE SKIP LOCKED``.
    A candidate that turns out to be claimed by another worker
    silently disappears at the lock step.

    Eligibility:

    * ``kind='todo'`` and not deleted
    * has a ``meta.schedule`` block — the §M facet-normalized
      replacement for the old ``level:recurring`` open tag; this
      presence check IS "recurring" now (redundant with the tag, so the
      tag was retired)
    * not ineligible by ``STATUS`` — the excluded set depends on the
      schedule shape (:data:`IS_ONE_SHOT_SQL`): a one-shot excludes
      :data:`ONE_SHOT_INELIGIBLE_STATUSES_SQL` (paused + the done-class
      terminals it self-tags on resolve); a cron excludes only
      :data:`CRON_INELIGIBLE_STATUSES_SQL` (``paused``) — a cron never
      self-resolves, so a stray ``STATUS:done`` must not silently retire
      its cadence forever
    * not the umbrella folder (``meta.builtin = 'watches-root'``)
    """
    with store.pool.connection() as conn:
        rows = eligible_recurring_ids(conn, limit=limit)
    return [int(r[0]) for r in rows]


# ── per-recurring locked spawn ────────────────────────────────────


def _claim_and_process(
    store: Store,
    rec_id: int,
    *,
    now: datetime,
) -> tuple[int, int, int, int]:
    """Lock one recurring's refs row, compute ticks, mint children.

    Returns ``(claimed, spawned, skipped, closed)``:

    * ``claimed`` = 1 if we successfully acquired the row lock, 0 if
      another worker already holds it.
    * ``spawned`` = number of subtasks minted under this recurring.
    * ``skipped`` = number of ticks the spawner refused to mint
      (stamp-collision idempotency, or collision-skip when previous
      tick still open).
    * ``closed`` = number of settled spawned children flipped to a
      terminal ``STATUS`` (:func:`_close_settled_tick_children_conn`;
      gr601246 — a settled tick closes on this pass whether or not a
      new tick was due).

    The lock spans the entire claim-check-spawn sequence including
    the spawned-child insert + the ``schedule:spawn`` event append,
    so two workers racing on the same recurring serialise on the
    refs row's tx lock. ``SKIP LOCKED`` means the loser walks past
    rather than queueing — the next pass picks it up if there's
    still work, otherwise it's a no-op.
    """
    with store.tx() as conn:
        row = todorow_locks.eligible_recurring_todo(
            conn,
            is_one_shot_sql=IS_ONE_SHOT_SQL,
            one_shot_ineligible_statuses_sql=ONE_SHOT_INELIGIBLE_STATUSES_SQL,
            cron_ineligible_statuses_sql=CRON_INELIGIBLE_STATUSES_SQL,
            ref_id=rec_id,
            excluded_builtin=WATCHES_BUILTIN,
        )
        if row is None:
            # Either another worker holds the row, or the row was
            # paused / deleted / resolved between the enumeration
            # pass and now. Both cases: do nothing, return clean.
            return (0, 0, 0, 0)

        rec: dict[str, Any] = {
            "id": int(row[0]),
            "title": row[1],
            "schedule": dict(row[2] or {}),
            "executor": row[3],
            "job_type": row[4],
            "params": row[5],
            "deliver": dict(row[6]) if row[6] else None,
            "last_tick": row[7],
        }
        # Close settled tick children before minting: the flip belongs
        # to this pass whether or not a new tick is due (gr601246).
        closed = _close_settled_tick_children_conn(store, conn, rec["id"])
        spawned, skipped = _spawn_due_ticks(store, rec, now=now, conn=conn)
        return (1, spawned, skipped, closed)


def _spawn_due_ticks(
    store: Store,
    rec: dict[str, Any],
    *,
    now: datetime,
    conn: Any,
) -> tuple[int, int]:
    """Compute due ticks and act on each, inside the locked tx.

    Called only from :func:`_claim_and_process`, which holds the row
    lock. ``conn`` is the transaction-bound connection so every write
    (child insert, delivery notify, event append, STATUS tag) shares
    the tx; commit happens when the outer ``with store.tx()`` exits.

    Branches on the schedule shape:

    * ``schedule.at`` set — one-shot; delegates to
      :func:`_process_one_shot`.
    * ``schedule.cron`` set — recurring; the existing per-tick loop.
      When ``rec['deliver']`` is set, a due tick fires a push
      delivery (:func:`_fire_delivery_conn`) instead of minting a
      subtask — no collision-skip guard applies (there's no queue
      item to collide with, matching the retired cron kind).
    """
    spec = rec["schedule"]
    if not spec:
        return (0, 0)
    schedule: Schedule = parse_schedule(spec)
    if schedule.at is not None:
        return _process_one_shot(store, conn, rec, schedule, now=now)
    last_tick = rec["last_tick"]
    if last_tick is not None and last_tick.tzinfo is None:
        last_tick = last_tick.replace(tzinfo=UTC)
    ticks = ticks_since(last_tick, schedule, now=now)
    if not ticks:
        return (0, 0)
    deliver = rec.get("deliver")
    spawned = 0
    skipped = 0
    for tick in ticks:
        stamp = tick.isoformat(timespec="minutes")
        if deliver:
            if _deliver_stamp_exists_conn(conn, rec["id"], stamp):
                skipped += 1
                continue
            _fire_delivery_conn(
                conn, rec, stamp=stamp, target=deliver["target"], store=store
            )
            spawned += 1
            continue
        if _child_with_stamp_exists_conn(conn, rec["id"], stamp):
            skipped += 1
            continue
        if _has_open_previous_tick_conn(conn, rec["id"], stuck_hours=STUCK_JOB_HOURS):
            log.info(
                "schedule: rec id=%d skipping tick %s (previous still open)",
                rec["id"],
                stamp,
            )
            skipped += 1
            continue
        _mint_child_conn(store, conn, rec, tick=tick, stamp=stamp)
        spawned += 1
    return (spawned, skipped)


def _process_one_shot(
    store: Store,
    conn: Any,
    rec: dict[str, Any],
    schedule: Schedule,
    *,
    now: datetime,
) -> tuple[int, int]:
    """Resolve a one-shot ``meta.schedule.at`` recurring.

    A one-shot is a recurring (``meta.schedule`` set) node whose schedule
    fires exactly once: this decides fire / wait / expire via
    :func:`~precis.workers.schedule.parse.one_shot_action`, acts on the
    fire (push notify when ``rec['deliver']`` is set, mint a queue child
    otherwise — gr632810: a queue-mode one-shot must SURFACE work, not
    just log an event, or an agent's "check on job 632755 in two days"
    fires silently), and — on either a fire or an expire — tags the
    recurring root ``STATUS:done`` so it drops out of
    :func:`_candidate_recurring_ids` for good (no self-inflicted
    re-fire next pass).

    Returns ``(spawned, skipped)`` where ``spawned`` counts a fire and
    ``skipped`` counts a not-yet-due wait or an expiry.
    """
    from precis.store.types import Tag

    assert schedule.at is not None
    at = _parse_iso(schedule.at)
    action = one_shot_action(at, catch_up=schedule.catch_up, now=now)
    if action == "wait":
        return (0, 0)
    stamp = at.isoformat(timespec="minutes")
    deliver = rec.get("deliver")
    already_resolved = (
        _deliver_stamp_exists_conn(conn, rec["id"], stamp)
        if deliver
        else _child_with_stamp_exists_conn(conn, rec["id"], stamp)
    )
    if already_resolved:
        # Already resolved this exact tick (shouldn't happen — the
        # STATUS:done tag below should have excluded it from the next
        # candidate scan — but stay idempotent regardless). Queue-mode
        # idempotency lives on the child's ``spawned_for_tick`` stamp,
        # delivery-mode on the ``schedule:deliver`` event, mirroring
        # the per-tick guards of the cron branch.
        return (0, 0)
    if action == "fire":
        if deliver:
            _fire_delivery_conn(
                conn, rec, stamp=stamp, target=deliver["target"], store=store
            )
        else:
            # Queue mode — the one-shot's whole point is work that
            # surfaces when due: mint the ordinary tick child into the
            # doable queue, same shape as a cron recurring's spawn
            # (gr632810). Before the cron-fold this branch only
            # appended a `schedule:deliver` event, so the fire was
            # invisible outside the event log.
            _mint_child_conn(store, conn, rec, tick=at, stamp=stamp)
        result = (1, 0)
    else:  # "expire"
        store.append_event(
            rec["id"],
            source="schedule",
            event="deliver",
            payload={"tick": stamp, "action": "expire"},
            conn=conn,
        )
        log.info(
            "schedule: rec id=%d one-shot expired (missed, catch_up=False)", rec["id"]
        )
        result = (0, 1)
    store.add_tag(
        rec["id"],
        Tag.closed("STATUS", "done"),
        set_by="system",
        replace_prefix=True,
        conn=conn,
    )
    return result


def _parse_iso(s: str) -> datetime:
    """Parse an ISO 8601 timestamp into an aware UTC datetime."""
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _deliver_stamp_exists_conn(conn: Any, rec_id: int, stamp: str) -> bool:
    """True when a ``schedule:deliver`` event already carries this tick stamp.

    Delivery-mode ticks mint no child row (nothing to check
    ``spawned_for_tick`` against), so idempotency lives directly on
    ``ref_events`` — the same table :func:`_mint_child_conn` appends
    ``schedule:spawn`` to for queue-mode ticks.
    """
    row = todorow_activity.schedule_delivery_marker(conn, ref_id=rec_id, stamp=stamp)
    return row is not None


def _fire_delivery_conn(
    conn: Any, rec: dict[str, Any], *, stamp: str, target: str, store: Store
) -> None:
    """Fire the push-delivery notify + stamp the tick.

    Emits the *exact* wire payload the retired ``kind='cron'`` fired —
    ``pg_notify('precis.cron', {cron_id, payload, target})`` — so asa_bot's
    listener (``asa_bot/pg_listen.py`` + ``bot.py::_handle_cron``) needs no
    change: it never read back a ``kind='cron'`` ref, only the notify
    payload. ``payload`` is the recurring's own title/text — recurring
    reminders don't carry a fresh per-tick body, same as the retired cron.
    """
    import json

    payload_text = rec.get("title") or ""
    conn.execute(
        "SELECT pg_notify('precis.cron', %s)",
        (
            json.dumps(
                {"cron_id": rec["id"], "payload": payload_text, "target": target}
            ),
        ),
    )
    store.append_event(
        rec["id"],
        source="schedule",
        event="deliver",
        payload={"tick": stamp, "target": target},
        conn=conn,
    )


def _child_with_stamp_exists_conn(conn: Any, parent_id: int, stamp: str) -> bool:
    """True when a child already carries this ``spawned_for_tick`` stamp."""
    row = todorow_data.live_child_with_tick_stamp(
        conn, parent_id=parent_id, stamp=stamp
    )
    return row is not None


#: Job STATUS values that settle a spawned tick for the collision
#: guard — ``workers._mint.JOB_TERMINAL_STATUSES`` minus ``cancelled``.
#: A cancelled run never did its work and dispatch re-mints a fresh job
#: under the same still-open tick todo ("cancelled → re-mint
#: immediately"), so the tick's work is still owed and must keep
#: blocking; only ``succeeded`` and ``failed`` settle it.
_TICK_SETTLED_JOB_STATUSES: tuple[str, ...] = tuple(
    s for s in JOB_TERMINAL_STATUSES if s != "cancelled"
)


def _has_open_previous_tick_conn(
    conn: Any, parent_id: int, *, stuck_hours: float
) -> bool:
    """True when a prior spawned tick is still genuinely *in flight*.

    Plan's collision policy: skip the new tick if the previous one
    is still on the queue. We check *all* spawned children — if any
    prior spawn is still in flight, the queue is already stalled and
    minting more would compound the problem.

    "In flight" excludes both the done-class terminals (``done`` /
    ``won't-do`` / ``auto-timeout``) **and** a tick that has terminally
    *failed*. A recurring tick whose job fails bubbles a
    ``child-failed:<job_id>`` open tag onto the spawned child but leaves
    its ``STATUS:open`` (awaiting an owner retry/give-up decision — the
    failure-bubble convention). That child is terminal-for-scheduling,
    not in-flight: counting it as "still open" wedged the recurring
    *forever* (one failed ``news_poll`` / ``briefing`` tick silently
    stopped the whole cadence — every subsequent pass logged "skipping
    tick … (previous still open)" with no way out short of a manual
    close). A recurring must be resilient to a single bad tick: skip the
    failed one, fire the next. The failure still surfaces (the
    ``child-failed`` bubble + the nursery ``stalled-recurring`` alert),
    so it isn't lost — it just no longer halts the schedule.

    ``stuck_hours`` additionally time-bounds a still-``running``/open
    child: it only counts as "in flight" (blocking) when it was spawned
    *within* ``stuck_hours``. Composes cap at 600s, so any tick-child
    still open longer than that is orphaned, not genuine progress — and
    the sweeper's lease-past test doesn't catch it if lease-churn keeps
    renewing the lease out from under a killed subprocess. Without this
    bound, a single orphaned tick-child blocks *every* subsequent
    tick indefinitely (one killed ``claude_inproc`` compose silently lost
    every following daily recurring). For a daily cron the previous
    tick is always older than ``stuck_hours`` so it never blocks (daily
    ticks can't pile up regardless); for a frequent cron (e.g. an
    every-30-min ``news_poll``) a genuinely in-flight *recent* child
    (younger than ``stuck_hours``) still blocks, to prevent pile-up.

    The settled-work clause below bounds it from the other side: once
    every ``kind='job'`` minted under the tick child is *settled*
    (``succeeded`` / ``failed`` — :data:`_TICK_SETTLED_JOB_STATUSES`)
    AND no ``kind='todo'`` child of the tick is still live, the tick's
    work is over and the child is settled-for-scheduling even though its
    own ``STATUS:open`` hasn't flipped yet. That flip is the auto_check
    pass's ``child_job_succeeded`` evaluator — a *sampled* sweep whose
    latency is unbounded (leaf-count over the pass limit starves it),
    while the job's terminal write is the fact. gr592215: a
    ``job_inproc`` tick whose job succeeded three seconds after mint sat
    ``STATUS:open`` for over an hour and skipped every following tick on
    two recurrings until the ``stuck_hours`` bound aged it out — the
    close lag must not hold the cadence.

    Two shapes still count as in flight with no live job row:

    * ``cancelled`` — a cancelled run never did its work and dispatch
      re-mints a fresh job under the same still-open tick todo
      ("cancelled → re-mint immediately"). Exempting it spawned the next
      tick alongside the old tick's retry — overlapping runs of one
      recurring.
    * live ``kind='todo'`` children — mirrors ``child_job_succeeded``'s
      completion guard: a settled job does not settle the tick while
      the todos its work spawned remain open. Exempting it minted a
      second tick over still-running work.

    A child with no job yet (the dispatch sweep hasn't minted, or the
    tick is plain agentic work) is still pending and blocks as before.
    """
    row = jobrow_history.open_previous_tick(
        conn,
        parent_id=parent_id,
        stuck_age=f"{stuck_hours} hours",
        settled_job_statuses=sorted(_TICK_SETTLED_JOB_STATUSES),
    )
    return row is not None


# ── settled-tick close (gr601246) ─────────────────────────────────


def _close_tick_child_conn(
    store: Store,
    conn: Any,
    *,
    rec_id: int,
    child_id: int,
    stamp: str,
    status: str,
) -> None:
    """Write the terminal STATUS on one settled tick child + audit event.

    The ``schedule:close`` event lands on the recurring (like
    ``schedule:spawn``) so the instance's whole lifecycle — minted,
    settled, closed — reads off one row's event log.
    """
    from precis.store.types import Tag

    store.add_tag(
        child_id,
        Tag.closed("STATUS", status),
        set_by="system",
        replace_prefix=True,
        conn=conn,
    )
    store.append_event(
        rec_id,
        source="schedule",
        event="close",
        payload={"tick": stamp, "child_id": child_id, "status": status},
        conn=conn,
    )
    log.info(
        "schedule: rec id=%d closed settled tick child id=%d → %s",
        rec_id,
        child_id,
        status,
    )


def _close_settled_tick_children_conn(store: Store, conn: Any, rec_id: int) -> int:
    """Close this recurring's spawned tick children whose work settled.

    Runs inside the per-recurring claim, before the tick loop — the
    flip lands on the same pass that mints the successor, or sooner.
    ``FOR UPDATE OF c SKIP LOCKED`` serializes with the hygiene sweep
    (and auto_check) on multi-host: whoever holds the child row does
    the close, the other skips a row that's about to be terminal
    anyway.
    """
    rows = jobrow_history.settled_tick_children(
        conn, parent_id=rec_id, settled_job_statuses=sorted(_TICK_SETTLED_JOB_STATUSES)
    )
    for child_id, stamp, succeeded in rows:
        _close_tick_child_conn(
            store,
            conn,
            rec_id=rec_id,
            child_id=int(child_id),
            stamp=str(stamp or ""),
            status="done" if succeeded else "won't-do",
        )
    return len(rows)


#: Page size for the hygiene sweep's keyset scan — bounds one page's
#: rows, not the pass's: cadence eligibility lives in Python below the
#: query, so a ``LIMIT`` on the whole scan would re-head every pass on
#: the first page of unclosable rows and starve every eligible
#: instance behind them (td602154). Settled-tick rows are few once the
#: per-recurring close lands, so this stays a belt, not the mover.
_SWEEP_LIMIT = 200


def sweep_settled_tick_instances(store: Store, *, now: datetime) -> int:
    """Close settled tick instances older than one cadence — the
    stragglers the per-recurring close can't reach (gr601246).

    :func:`_close_settled_tick_children_conn` only runs for recurrings
    the pass claims; a paused recurring, one locked by another worker,
    or one past the pass ``limit`` keeps leaving settled instances
    ``STATUS:open``. A spawned child counts as older than one cadence
    when its ``spawned_for_tick`` stamp plus the parent's cron gap —
    the two most recent ticks at-or-before ``now``
    (:func:`tick_gap_before`) — sits at-or-before ``now``. A recurring
    with a sparser-than-monthly cadence yields no gap and is left to
    the nursery's ``stalled-recurring`` alert rather than guessed at.

    The scan pages on a ``c.ref_id`` keyset so skipped rows — an
    unresolvable cadence, an unparseable stamp, a still-young tick —
    are left behind by the cursor instead of re-heading the next pass.
    One transaction per page caps the row-lock footprint; the
    ``FOR UPDATE OF c SKIP LOCKED`` multi-host serialization with the
    per-recurring close and auto_check is unchanged.
    """
    n = 0
    periods: dict[str, timedelta | None] = {}
    cursor = 0
    while True:
        with store.tx() as conn:
            rows = jobrow_history.settled_tick_instances(
                conn,
                after_id=cursor,
                settled_job_statuses=sorted(_TICK_SETTLED_JOB_STATUSES),
                limit=_SWEEP_LIMIT,
            )
            if not rows:
                break
            cursor = int(rows[-1][0])
            for child_id, stamp, rec_id, cron, succeeded in rows:
                if not isinstance(cron, str) or not isinstance(stamp, str):
                    continue
                if cron not in periods:
                    try:
                        periods[cron] = tick_gap_before(cron, before=now)
                    except BadInput:
                        periods[cron] = None
                period = periods[cron]
                if period is None:
                    continue
                # ``<tick>~retry<n>`` stamps (deliverable retries) age
                # by the base tick they retry.
                try:
                    tick_dt = _parse_iso(stamp.split("~", 1)[0])
                except ValueError:
                    continue
                if tick_dt + period > now:
                    continue
                _close_tick_child_conn(
                    store,
                    conn,
                    rec_id=int(rec_id),
                    child_id=int(child_id),
                    stamp=stamp,
                    status="done" if succeeded else "won't-do",
                )
                n += 1
    return n


def _mint_child_conn(
    store: Store,
    conn: Any,
    rec: dict[str, Any],
    *,
    tick: datetime,
    stamp: str,
    extra_meta: dict[str, Any] | None = None,
) -> None:
    """Insert one spawned child + the ``spawn`` event on the held tx.

    The child carries:

    * ``parent_id = rec.id``
    * ``meta.spawned_for_tick = stamp``
    * ``meta.executor = rec.executor`` (if present on the recurring)
    * ``meta.job_type`` / ``meta.params`` = rec's (if present) — lets a
      recurring drive a deterministic in-process job_type, not just an
      agentic claude task
    * ``prio = 2`` (the cron-spawn default, see plan)
    * ``STATUS:open`` open tag (handled by ``add_tag``)
    * no facet fields set — an ordinary worker-mintable subtask is the
      default (§M facet normalization; the old ``level:subtask`` tag is
      retired)

    The ``ref_events`` row carries ``source='schedule', event='spawn',
    payload={'tick': stamp}`` so the dashboard can surface "last tick"
    without parsing meta on every read.
    """
    from precis.store.types import Tag

    title = _render_child_title(rec, tick)
    meta: dict[str, Any] = {"spawned_for_tick": stamp}
    if rec.get("executor"):
        meta["executor"] = rec["executor"]
    # Carry job_type + params so a recurring whose executor runs a
    # deterministic job_type (e.g. news_poll / briefing) spawns a child
    # the dispatch pass can mint a *typed* job from. Without these the
    # child would carry only `executor` and the executor would fail it
    # ("missing meta.job_type"), so recurrings could only ever run
    # agentic (claude-on-the-text) work, never an in-process pass.
    if rec.get("job_type"):
        meta["job_type"] = rec["job_type"]
    if rec.get("params") is not None:
        meta["params"] = rec["params"]
    if extra_meta:
        meta.update(extra_meta)
    child = store.insert_ref(
        kind="todo",
        slug=None,
        title=title,
        meta=meta,
        parent_id=rec["id"],
        prio=2,
        conn=conn,
    )
    store.add_tag(
        child.id,
        Tag.closed("STATUS", "open"),
        set_by="system",
        replace_prefix=True,
        conn=conn,
    )
    store.append_event(
        rec["id"],
        source="schedule",
        event="spawn",
        payload={"tick": stamp, "child_id": int(child.id)},
        conn=conn,
    )
    log.info(
        "schedule: rec id=%d spawned child id=%d for tick %s",
        rec["id"],
        child.id,
        stamp,
    )


def _render_child_title(rec: dict[str, Any], tick: datetime) -> str:
    """Render the spawned child's title as ``<rec_title> <YYYY-MM-DD>``.

    Short and indexable — the date suffix gives the operator an
    at-a-glance "which tick is this" without having to read meta.
    Hour-resolution recurrings still get day-stamped titles; the
    full minute is in ``meta.spawned_for_tick`` for tooling.
    """
    base = (rec.get("title") or "Untitled recurring").split("\n", 1)[0]
    return f"{base} {tick.date().isoformat()}"


__all__ = [
    "DELIVERABLE_RETRY_AT",
    "mint_deliverable_retries",
    "run_schedule_pass",
    "sweep_settled_tick_instances",
]

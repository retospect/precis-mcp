"""The schedule pass mints a recurring todo's ticks on core content.

With todos on core and jobs on ``job.run``, the pass reads the recurring,
claims it and mints its tick child through core only: each old Store door
fails the test, and the old content tables are renamed away for the test's
transaction, so raw SQL on them fails too.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.record import JSON
from mcp_dispatch_pg.registry import link_type_put

from precis import jobapi, jobrun
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    OLD_TABLES,
    old_tables_renamed,
    register_type,
    registry_rows,
    seed_age,
    seed_copied,
    seed_created_at,
)
from precis.testing.db import connection_dsn
from precis.testing.jobrun import job_run_enabled as job_run_enabled
from precis.testing.jobrun import job_store_connection as job_store_connection
from precis.testing.jobrun import seed_actor
from precis.todocore import read, status
from precis.todocore import schedule as core_schedule
from precis.utils.db import with_tcp_keepalive
from precis.workers.schedule import worker
from precis.workers.sweeper import STUCK_JOB_HOURS

HOURLY: dict[str, JSON] = {"cron": "0 * * * *", "backfill_missed": False}

pytestmark = pytest.mark.db


def _forbid_old(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "tx",
        "get_ref",
        "insert_ref",
        "stamp_ref_meta",
        "retire_ref",
        "add_tag",
        "remove_tag",
        "add_link",
        "tags_for",
        "append_event",
    ):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(insert_chunks=Mock(side_effect=AssertionError("old chunks"))),
    )


@pytest.fixture
def core(
    store: Store,
    content_db: psycopg.Connection[Any],
    job_run_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Content:
    """Todos on core and jobs on job.run, with the old Store doors poisoned."""
    types = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    if "related-to" not in registry_rows(content_db, links=True):
        link_type_put(content_db, slug="related-to")
    # The schedule actor comes from content migration 0005; production has
    # the worker actor from the copy (every old event source is an actor).
    seed_actor(content_db, jobapi.WORKER_ACTOR)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    _forbid_old(store, monkeypatch)
    return Content(content_db, actor=ACTOR)


@pytest.fixture
def content(
    core: Content,
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Content:
    """``core`` on the test's one connection, with the old tables renamed away."""
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    old_tables_renamed(content_db)
    return core


def _now() -> tuple[datetime, datetime]:
    """Now, and the hourly tick at or before it."""
    now = datetime.now(UTC)
    return now, now.replace(minute=0, second=0, microsecond=0)


def _stamp(tick: datetime) -> str:
    return tick.isoformat(timespec="minutes")


def _recurring(content: Content, **data: Any) -> Record:
    return content.put(
        "todo",
        title="Nightly poll\nwith a body line",
        data={"schedule": HOURLY, **data},
        tags=["STATUS:open"],
    )


def _children(content: Content, parent: int) -> list[Record]:
    rows = content.find(types="todo", parent=parent, limit=100)
    assert isinstance(rows, list)
    return sorted(rows, key=lambda row: row.id)


def test_a_due_recurring_gets_one_open_child_once(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    rec = _recurring(
        content, executor="job_inproc", job_type="news_poll", params={"feed": "a"}
    )
    now, tick = _now()
    first = worker.run_schedule_pass(store, now=now)
    assert (first.claimed, first.ok, first.failed) == (1, 1, 0)
    (child,) = _children(content, rec.id)
    assert child.title == f"Nightly poll {tick.date().isoformat()}"
    assert child.parent == rec.id
    assert status.status(child) == "open"
    assert read.priority(child) == 2
    assert child.data == {
        "spawned_for_tick": _stamp(tick),
        "executor": "job_inproc",
        "job_type": "news_poll",
        "params": {"feed": "a"},
    }
    assert content.states(core_schedule.LAST_FIRED_KEY, id=rec.id) == {
        core_schedule.LAST_FIRED_KEY: now.isoformat()
    }
    events = content_db.execute(
        "SELECT actor, event, payload FROM core.event WHERE record = %s AND actor = %s",
        (rec.id, core_schedule.EVENT_ACTOR),
    ).fetchall()
    assert events == [
        ("schedule", "spawn", {"tick": _stamp(tick), "child_id": child.id})
    ]

    again = worker.run_schedule_pass(store, now=now)
    assert (again.claimed, again.ok) == (1, 0)
    assert [row.id for row in _children(content, rec.id)] == [child.id]


def test_a_recurring_not_yet_due_is_left_alone(store: Store, content: Content) -> None:
    now, tick = _now()
    ticked = _recurring(content)
    content.put(
        "todo",
        title="already ticked",
        parent=ticked.id,
        data={"spawned_for_tick": _stamp(tick)},
        tags=["STATUS:done"],
    )
    # Daily, twelve hours from now: never inside the first-fire hour, whatever
    # the wall clock says (a fixed yearly cron was due on 1 January 00:xx).
    later = content.put(
        "todo",
        title="twelve hours away",
        data={"schedule": {"cron": f"0 {(now.hour + 12) % 24} * * *"}},
        tags=["STATUS:open"],
    )
    paused = _recurring(content)
    content.tag(paused.id, add=["STATUS:paused"])
    result = worker.run_schedule_pass(store, now=now)
    assert result.ok == 0
    assert len(_children(content, ticked.id)) == 1
    assert _children(content, later.id) == []
    assert _children(content, paused.id) == []
    # The paused one is not even claimed.
    assert result.claimed == 2


def _run(conn: psycopg.Connection[Any], parent: int, state: str) -> None:
    number, _ = jobrun.put(
        conn, "news_poll", "job_inproc", jobapi.WORKER_ACTOR, parent=parent
    )
    assert jobrun.close(conn, number, state)


@pytest.mark.parametrize(
    ("case", "blocks"),
    [
        # The old rule (_has_open_previous_tick_conn): a tick whose work is
        # still owed holds the next one.
        ("no run yet", True),
        ("cancelled run", True),
        ("succeeded run, open todo under it", True),
        ("succeeded run", False),
        ("failed run", False),
        ("child-failed", False),
        ("done", False),
        ("older than the stuck bound", False),
    ],
)
def test_an_open_previous_tick_follows_the_old_rule(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    case: str,
    blocks: bool,
) -> None:
    tick = datetime(2026, 6, 14, 12, 10, tzinfo=UTC)
    now = tick + timedelta(minutes=5)
    rec = content.put(
        "todo",
        title="every ten minutes",
        data={"schedule": {"cron": "*/10 * * * *"}},
        tags=["STATUS:open"],
    )
    previous = content.put(
        "todo",
        title="previous tick",
        parent=rec.id,
        data={"spawned_for_tick": _stamp(tick - timedelta(minutes=10))},
        tags=["STATUS:open"],
    )
    # Minted a minute before this tick: inside the stuck bound, and the
    # current tick is the next one due.
    seed_created_at(content_db, previous.id, tick - timedelta(minutes=1))
    if case == "cancelled run":
        _run(content_db, previous.id, "cancelled")
    elif case.startswith("succeeded run"):
        _run(content_db, previous.id, "succeeded")
        if case.endswith("open todo under it"):
            content.put(
                "todo", title="follow-up", parent=previous.id, tags=["STATUS:open"]
            )
    elif case == "failed run":
        _run(content_db, previous.id, "failed")
    elif case == "child-failed":
        content.tag(previous.id, add=["child-failed"])
    elif case == "done":
        content.tag(previous.id, add=["STATUS:done"])
    elif case == "older than the stuck bound":
        seed_created_at(
            content_db, previous.id, now - timedelta(hours=STUCK_JOB_HOURS + 1)
        )
    result = worker.run_schedule_pass(store, now=now)
    assert (result.ok, result.failed) == ((0, 1) if blocks else (1, 0))
    assert len(_children(content, rec.id)) == (1 if blocks else 2)


def test_a_delivery_todo_mints_its_tick_and_reports_the_skipped_delivery(
    store: Store, content: Content
) -> None:
    rec = _recurring(content, deliver={"target": "slack:general"})
    now, tick = _now()
    result = worker.run_schedule_pass(store, now=now)
    assert result.ok == 1
    (child,) = _children(content, rec.id)
    assert read.value(child, "spawned_for_tick") == _stamp(tick)
    assert result.extra[worker.NOTES_KEY] == [
        f"td{rec.id}: delivery to slack:general skipped, not on core yet; tick minted"
    ]


def test_a_one_shot_is_left_to_the_second_half(store: Store, content: Content) -> None:
    now, _ = _now()
    rec = content.put(
        "todo",
        title="remind me",
        data={"schedule": {"at": (now - timedelta(minutes=5)).isoformat()}},
        tags=["STATUS:open"],
    )
    result = worker.run_schedule_pass(store, now=now)
    assert result.ok == 0
    assert _children(content, rec.id) == []
    assert result.extra[worker.NOTES_KEY] == [
        f"td{rec.id}: one-shot schedule not on core yet; skipped"
    ]


def test_two_passes_in_two_connections_mint_one(
    store: Store,
    core: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass that finds the recurring locked by another mints nothing; the
    holder's stamped child makes every later pass a no-op."""
    rec = _recurring(core)
    content_db.commit()
    now, _ = _now()

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(
            with_tcp_keepalive(connection_dsn(content_db)),
            connect_timeout=5,
            options="-clock_timeout=10000 -cstatement_timeout=15000",
        )

    with connect() as first, connect() as second:
        current = [first]

        @contextmanager
        def pooled() -> Iterator[psycopg.Connection[Any]]:
            # The pool commits a connection's transaction when it comes back.
            conn = current[0]
            try:
                yield conn
            except BaseException:
                conn.rollback()
                raise
            conn.commit()

        monkeypatch.setattr(store.pool, "connection", pooled)
        mint = core_schedule.mint_tick
        raced: list[Any] = []

        def racing(*args: Any, **kwargs: Any) -> int:
            if not raced:
                raced.append(None)
                current[0] = second
                raced[0] = worker.run_schedule_pass(store, now=now)
                current[0] = first
            return mint(*args, **kwargs)

        monkeypatch.setattr(core_schedule, "mint_tick", racing)
        holder = worker.run_schedule_pass(store, now=now)
        current[0] = second
        later = worker.run_schedule_pass(store, now=now)

    assert (holder.claimed, holder.ok) == (1, 1)
    assert (raced[0].claimed, raced[0].ok) == (0, 0)
    assert (later.claimed, later.ok) == (1, 0)
    assert len(_children(core, rec.id)) == 1


@pytest.mark.parametrize(
    ("kinds", "job_run"), [("memory,todo,gripe", ""), ("memory,gripe", "1")]
)
def test_mixed_layouts_refuse_at_the_top(
    monkeypatch: pytest.MonkeyPatch, kinds: str, job_run: str
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", kinds)
    monkeypatch.setenv("PRECIS_JOB_RUN", job_run)
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})
    stub: Any = SimpleNamespace()
    with pytest.raises(worker.MixedLayout, match="different layouts"):
        worker.run_schedule_pass(stub)


def test_the_old_tables_are_gone_for_the_test(
    content: Content, content_db: psycopg.Connection[Any]
) -> None:
    for table in OLD_TABLES:
        with pytest.raises(psycopg.errors.UndefinedTable), content_db.transaction():
            content_db.execute(f"SELECT 1 FROM public.{table} LIMIT 1")


def test_a_late_backfill_mint_does_not_bring_skipped_ticks_due(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review repro: the 10:00 tick of an hourly backfill was minted at 12:05
    (11:00 and 12:00 skipped behind it) and settled. The old pass's last tick
    was the 12:05 spawn, so nothing is due before 13:00; the stamp 10:00 would
    bring 11:00 and 12:00 due again."""
    tick = datetime(2026, 6, 14, 12, 0, tzinfo=UTC)
    minted_at = tick + timedelta(minutes=5)
    now = tick + timedelta(minutes=10)
    rec = content.put(
        "todo",
        title="backfill",
        data={"schedule": {"cron": "0 * * * *", "backfill_missed": True}},
        tags=["STATUS:open"],
    )
    late = content.put(
        "todo",
        title="late tick",
        parent=rec.id,
        data={"spawned_for_tick": _stamp(tick - timedelta(hours=2))},
        tags=["STATUS:done"],
    )
    seed_created_at(content_db, late.id, minted_at)
    assert core_schedule.last_fired(content, rec.id) == minted_at
    result = worker.run_schedule_pass(store, now=now)
    assert (result.ok, result.failed) == (0, 0)
    assert [row.id for row in _children(content, rec.id)] == [late.id]


def test_the_last_mint_is_found_behind_a_hundred_ordinary_children(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review repro: a daily tick minted a day ago, then more than a page of
    ordinary children. The last tick must still be that mint, or the daily
    tick three hours ago falls outside the one-hour first-fire window."""
    now = datetime(2026, 6, 14, 12, 30, tzinfo=UTC)
    due = now - timedelta(hours=3)
    rec = content.put(
        "todo",
        title="daily",
        data={"schedule": {"cron": f"{due.minute} {due.hour} * * *"}},
        tags=["STATUS:open"],
    )
    minted = content.put(
        "todo",
        title="yesterday's tick",
        parent=rec.id,
        data={"spawned_for_tick": _stamp(due - timedelta(days=1))},
        tags=["STATUS:done"],
    )
    seed_created_at(content_db, minted.id, now - timedelta(days=1))
    for index in range(core_schedule._LAST_TICK_PAGE * 2 + 1):
        content.put("todo", title=f"note {index}", parent=rec.id, tags=["STATUS:done"])
    result = worker.run_schedule_pass(store, now=now)
    assert result.ok == 1
    rows = content.find(types="todo", parent=rec.id, limit=1000)
    assert isinstance(rows, list)
    stamps = [read.value(row, "spawned_for_tick") for row in rows]
    assert _stamp(due.replace(second=0, microsecond=0)) in stamps


def test_the_diff_reads_what_the_claim_reads_from_core(content: Content) -> None:
    from precis.todocore import check

    now, tick = _now()
    rec = _recurring(content, executor="job_inproc", params={"n": 1})
    minted = content.put(
        "todo",
        title="tick",
        parent=rec.id,
        data={"spawned_for_tick": _stamp(tick)},
        tags=["STATUS:done"],
    )
    paused = _recurring(content)
    content.tag(paused.id, add=["STATUS:paused"])
    assert {
        "queues.eligible_recurring_todo_ids",
        "locks.eligible_recurring_todo",
    } <= set(check.CHECKS)
    assert check._new_recurring(content, {"limit": 10}) == [rec.id]
    assert check._new_claimed(content, {"limit": 10}) == {
        rec.id: (
            rec.title,
            HOURLY,
            "job_inproc",
            None,
            {"n": 1},
            None,
            minted.created_at,
        )
    }


def test_the_diff_tells_two_monthly_histories_apart(
    content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review repro: a first-of-month cron last minted on 1 October and one
    last minted on 1 November both led to no tick within a week; the diff
    compares the last mint's time itself."""
    from precis.todocore import check

    monthly: dict[str, JSON] = {"cron": "0 9 1 * *"}
    last: list[Any] = []
    for days in (69, 39):
        rec = content.put(
            "todo", title="monthly", data={"schedule": monthly}, tags=["STATUS:open"]
        )
        child = content.put(
            "todo", title="tick", parent=rec.id, data={"spawned_for_tick": "x"}
        )
        seed_age(content_db, record=child.id, by=timedelta(days=days))
        last.append(check._new_claimed(content, {"limit": 10})[rec.id])
    assert last[0][-1] != last[1][-1]
    assert not check._equal(last[0], last[1])


def test_the_diff_reads_the_old_claim_through_the_legacy_readers(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    from precis.todocore import check

    rec = store.insert_ref(
        kind="todo",
        slug=None,
        title="old recurring",
        meta={"schedule": HOURLY, "executor": "job_inproc", "params": {"n": 1}},
    )
    store.append_event(rec.id, source="schedule", event="spawn", payload={})
    (spawn,) = store.events_for(rec.id, source="schedule", event="spawn")
    assert check._old_claimed(content_db, {"limit": 10}) == {
        rec.id: (
            "old recurring",
            HOURLY,
            "job_inproc",
            None,
            {"n": 1},
            None,
            spawn.ts,
        )
    }


# ── review 2: one watermark per schedule, and what the copy left behind ──

MIGRATION_0005 = "0005_schedule_after_the_copy.sql"


def _apply_0005(conn: psycopg.Connection[Any]) -> None:
    from precis.content import MODULE

    (path,) = [p for p in MODULE.directory.iterdir() if p.name == MIGRATION_0005]
    conn.execute(path.read_text(encoding="utf-8"), prepare=False)


def test_a_tick_retired_before_the_copy_does_not_fire_again(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review 2 repro: an hourly todo fired at 10:00, its child was retired at
    10:10 and the copy carried neither the child nor the spawn event. The
    first core pass at 10:20 must not mint 10:00 again: migration 0005 seeds
    the watermark from the old spawn event."""
    _, tick = _now()
    now = tick + timedelta(minutes=20)
    fired = tick + timedelta(seconds=5, microseconds=123456)
    rec = _recurring(content)
    seed_copied(content_db, [rec.id], spawns={rec.id: fired})
    _apply_0005(content_db)
    assert core_schedule.last_fired(content, rec.id) == fired
    result = worker.run_schedule_pass(store, now=now)
    assert (result.claimed, result.ok) == (1, 0)
    assert _children(content, rec.id) == []


def test_the_watermark_outlives_a_retired_core_mint(
    store: Store, content: Content
) -> None:
    """A tick minted on core and retired before the next pass is still the
    last fire: the watermark is on the recurring, not read from its child."""
    rec = _recurring(content)
    # Pinned inside the hour: on the wall clock, a run at hh:59 put the second
    # pass past the next hourly tick, which then fired (soak, 10 Dec).
    _, tick = _now()
    now = tick + timedelta(minutes=10)
    assert worker.run_schedule_pass(store, now=now).ok == 1
    (child,) = _children(content, rec.id)
    content.retire(child.id)
    assert _children(content, rec.id) == []
    later = worker.run_schedule_pass(store, now=now + timedelta(minutes=1))
    assert (later.claimed, later.ok) == (1, 0)


def test_a_copied_tick_whose_child_failed_tag_was_cut_does_not_hold_the_next(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review 2 repro: on the old tables an open tick with OPEN
    child-failed:<job>, a failed run and an open follow-up todo let the next
    tick mint. The copy cut the tag; migration 0005 puts the plain
    child-failed back, so the guard reads as before."""
    tick = datetime(2026, 6, 14, 12, 10, tzinfo=UTC)
    now = tick + timedelta(minutes=5)
    rec = content.put(
        "todo",
        title="every ten minutes",
        data={"schedule": {"cron": "*/10 * * * *"}},
        tags=["STATUS:open"],
    )
    previous = content.put(
        "todo",
        title="previous tick",
        parent=rec.id,
        data={"spawned_for_tick": _stamp(tick - timedelta(minutes=10))},
        tags=["STATUS:open"],
    )
    seed_created_at(content_db, previous.id, tick - timedelta(minutes=1))
    _run(content_db, previous.id, "failed")
    content.put("todo", title="follow-up", parent=previous.id, tags=["STATUS:open"])
    seed_copied(
        content_db,
        [rec.id, previous.id],
        open_tags={previous.id: "child-failed:4242"},
    )
    _apply_0005(content_db)
    reread = read.one(content, previous.id)
    assert reread is not None
    assert "child-failed" in reread.tags
    result = worker.run_schedule_pass(store, now=now)
    assert (result.ok, result.failed) == (1, 0)


def test_the_first_mint_needs_only_the_migration_s_actor(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review 2 repro: an installation whose recurrings never fired had no
    'schedule' actor after the copy, and every first mint rolled back."""
    content_db.execute(
        "DELETE FROM core.actor WHERE slug = %s", (core_schedule.EVENT_ACTOR,)
    )
    rec = _recurring(content)
    now, _ = _now()
    refused = worker.run_schedule_pass(store, now=now)
    assert (refused.ok, refused.failed) == (0, 1)
    _apply_0005(content_db)
    minted = worker.run_schedule_pass(store, now=now)
    assert (minted.ok, minted.failed) == (1, 0)
    assert len(_children(content, rec.id)) == 1


def test_a_deferred_one_shot_does_not_take_a_cron_recurring_s_place(
    store: Store, content: Content
) -> None:
    """Review 2 repro: with limit 1, an older due one-shot and a newer due
    cron, every pass skipped the one-shot and the cron never fired."""
    now, _ = _now()
    shot = content.put(
        "todo",
        title="remind me",
        data={"schedule": {"at": (now - timedelta(minutes=5)).isoformat()}},
        tags=["STATUS:open"],
    )
    rec = _recurring(content)
    assert shot.id < rec.id
    result = worker.run_schedule_pass(store, limit=1, now=now)
    assert result.ok == 1
    assert len(_children(content, rec.id)) == 1
    assert result.extra[worker.NOTES_KEY] == [
        f"td{shot.id}: one-shot schedule not on core yet; skipped"
    ]

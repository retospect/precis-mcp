"""``wake_runner`` re-queues paused coordinator jobs.

Most of the wake-runner is SQL talking to a real ``_migrations``-
schema database, so the bulk of the coverage lives behind the
``fresh_db`` fixture (skipped when Postgres isn't reachable).

The structural assertions below run anywhere — they pin the
SELECT queries to the documented wake-kind vocabulary and
guarantee the closed STATUS:waiting_* vocabulary stays in sync
with the coordinator executor's mapping.
"""

from __future__ import annotations

import inspect
import time

import pytest

from precis.plans.lanes import BREAKER_HOLD, HOST_REFUSAL_BACKOFF, LANE_PARK_WHY
from precis.store import Store
from precis.store.types import Tag
from precis.workers import wake_runner
from precis.workers.executors import coordinator
from precis.workers.executors._common import claim_executor_jobs, set_meta


def test_wake_runner_status_vocabulary_matches_coordinator() -> None:
    """Both modules pin the same STATUS:waiting_* values.

    Drift between them would mean the coordinator sets a
    STATUS the wake_runner doesn't look for — paused jobs would
    never resume.
    """
    assert wake_runner._WAITING_CHILDREN == coordinator._WAITING_CHILDREN
    assert wake_runner._WAITING_TIME == coordinator._WAITING_TIME
    assert wake_runner._WAITING_ASK_USER == coordinator._WAITING_ASK_USER
    assert wake_runner._WAITING_MANUAL_KICK == coordinator._WAITING_MANUAL_KICK


def test_every_wake_kind_has_a_selector() -> None:
    """Every WakeKind in the coordinator's status map must have a
    corresponding ``_wake_*`` selector in the wake_runner."""
    expected = {
        "children_done": wake_runner._wake_children_done,
        "at_time": wake_runner._wake_at_time,
        "tag_cleared": wake_runner._wake_tag_cleared,
        "tag_added": wake_runner._wake_tag_added,
    }
    for kind in coordinator._STATUS_FOR_WAKE_KIND:
        assert kind in expected, (
            f"WakeKind {kind!r} has no _wake_<kind> selector in wake_runner"
        )


def test_cancel_override_select_is_present() -> None:
    """The cancel-override selector exists separately from the
    four wake-kind selectors. ``STATUS:cancel_requested`` on a
    parked job is cancelled in place (gr570507; the real-PG tests
    below), never re-queued."""
    assert callable(wake_runner._wake_cancel_override)
    assert callable(wake_runner._cancel_parked)


def test_tag_pattern_glob_handling_documented() -> None:
    """The ``_tag_present`` helper honours trailing ``*`` globs.

    Static smoke check on the source so the documented contract
    (exact match OR ``foo:*`` trailing-glob suffix match) stays
    in place. End-to-end coverage runs through ``fresh_db``.
    """
    source = inspect.getsource(wake_runner._tag_present)
    assert "endswith" in source and "*" in source, (
        "_tag_present must branch on trailing-glob '*' suffix"
    )
    assert "LIKE" in source, "_tag_present must use LIKE for glob match"


def test_pass_entry_point_signature() -> None:
    """``run_wake_pass`` matches the RefPass-adapter contract."""
    sig = inspect.signature(wake_runner.run_wake_pass)
    assert list(sig.parameters)[0] == "store"
    assert "limit" in sig.parameters


def test_runner_adapter_returns_batch_result() -> None:
    """``wake_pass_for_runner`` wraps ``run_wake_pass`` so the
    CLI worker can register it directly as a RefPass."""
    sig = inspect.signature(wake_runner.wake_pass_for_runner)
    assert list(sig.parameters) == ["store", "batch_size"]


# ── Real-PG: children_done vs soft-deleted children ───────────────
#
# Regression for good-search-coordinator §Substrate fixes #1: the
# NOT EXISTS subquery in ``_wake_children_done`` must not count a
# soft-deleted child (``retired_at`` set, tags — including a
# non-terminal STATUS — persist) as still-pending. An operator
# soft-deleting a stuck child must unblock the wake, matching the
# hard-delete behaviour (a vanished row can't block the NOT EXISTS).


def _mk_job(
    store: Store,
    *,
    parent_id: int | None,
    status: str,
    meta: dict | None = None,
    title: str = "j",
) -> int:
    """Insert a ``kind='job'`` ref with a STATUS tag, bypassing the handler.

    ``Tag.closed`` (not ``parse_strict``) because the coordinator's
    ``waiting_*`` statuses are not in the parse-time closed vocab.
    """
    ref = store.insert_ref(
        kind="job",
        slug=None,
        title=title,
        meta=meta or {},
        parent_id=parent_id,
    )
    store.add_tag(
        ref.id,
        Tag.closed("STATUS", status),
        set_by="agent",
        replace_prefix=True,
    )
    return ref.id


def _status_of(store: Store, ref_id: int) -> str | None:
    for t in store.tags_for(ref_id):
        s = str(t)
        if s.startswith("STATUS:"):
            return s[len("STATUS:") :]
    return None


def test_at_time_wakes_only_legacy_breaker_parks_early(store: Store) -> None:
    now = int(time.time())
    # The job was already parked for two hours before the fix reached it.
    parked_at = now - 7200
    legacy_why = (
        f"{LANE_PARK_WHY}run_slice: lane 'codex' pinned by params.lane "
        "is backed off until 2027-11-19T12:00:00Z after a host refusal"
    )
    cases = (
        (
            "run_slice",
            legacy_why,
            parked_at,
            int(BREAKER_HOLD.total_seconds()),
            "queued",
        ),
        (
            "run_slice",
            legacy_why,
            now,
            int(HOST_REFUSAL_BACKOFF.total_seconds()),
            "waiting_time",
        ),
        (
            "run_slice",
            "quota pause",
            parked_at,
            int(BREAKER_HOLD.total_seconds()),
            "waiting_time",
        ),
        (
            "demo_campaign",
            legacy_why,
            parked_at,
            int(BREAKER_HOLD.total_seconds()),
            "waiting_time",
        ),
    )
    jobs = [
        (
            _mk_job(
                store,
                parent_id=None,
                status="waiting_time",
                meta={
                    "job_type": job_type,
                    "lane_park_at": start,
                    "wake_when": {
                        "kind": "at_time",
                        "payload": {"ts": start + seconds, "why": why},
                    },
                },
            ),
            expected,
        )
        for job_type, why, start, seconds, expected in cases
    ]
    assert wake_runner.run_wake_pass(store)["ok"] == 1
    assert all(_status_of(store, job_id) == expected for job_id, expected in jobs)
    assert wake_runner.run_wake_pass(store)["claimed"] == 0


def test_children_done_wake_treats_soft_deleted_child_as_terminal(
    store: Store,
) -> None:
    """Coordinator waits on 2 children: one succeeded, one soft-deleted
    while still non-terminal → the wake fires."""
    todo = store.insert_ref(kind="todo", slug=None, title="root", meta={})
    coord = _mk_job(
        store,
        parent_id=todo.id,
        status="waiting_children",
        meta={"job_type": "demo_campaign", "executor": "coordinator"},
        title="campaign",
    )
    done_child = _mk_job(store, parent_id=coord, status="succeeded")
    stuck_child = _mk_job(store, parent_id=coord, status="running")
    with store.pool.connection() as conn:
        set_meta(
            conn,
            coord,
            wake_when={
                "kind": "children_done",
                "payload": {"child_job_ids": [done_child, stuck_child]},
            },
        )
        conn.commit()

    # Sanity: while the stuck child is live + non-terminal the
    # coordinator stays parked.
    wake_runner.run_wake_pass(store)
    assert _status_of(store, coord) == "waiting_children"

    # Operator soft-deletes the stuck child. ``retired_at`` is set but
    # the STATUS:running tag persists — the pre-fix subquery kept
    # counting it as pending, parking the coordinator forever.
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET retired_at = now() WHERE ref_id = %s",
            (stuck_child,),
        )
        conn.commit()

    result = wake_runner.run_wake_pass(store)
    assert result["ok"] >= 1
    assert _status_of(store, coord) == "queued"


# ── §H piece 5: child-deadlock deadline ────────────────────────────


def _tags_of(store: Store, ref_id: int) -> set[str]:
    return {str(t) for t in store.tags_for(ref_id)}


def _job_meta(store: Store, ref_id: int) -> dict:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    assert row is not None
    return dict(row[0] or {})


def test_past_deadline_parent_requeues_degraded_with_bubble(store: Store) -> None:
    """A waiting_children parent past its wake_deadline, with a child
    still non-terminal, is re-queued "woken-degraded" — a
    child-failed:<id> bubble on the coordinator job's OWN PARENT todo
    (never the coordinator job itself — see Finding 1 / the module
    docstring) for the straggler, then STATUS:queued (the master's "a
    parent never blocks forever on a child") — even though the normal
    children_done wake never fired.

    REQUIRED (review Finding 1): after the degraded re-queue, the
    coordinator's own claim (the REAL SQL, coordinator's exact flags
    including exclude_paused=True) must find the job claimable — the
    pre-fix bug tagged the coordinator job itself, which self-wedged it
    out of ``exclude_paused``'s NOT EXISTS forever.
    """
    todo = store.insert_ref(kind="todo", slug=None, title="root", meta={})
    coord = _mk_job(
        store,
        parent_id=todo.id,
        status="waiting_children",
        meta={"job_type": "demo_campaign", "executor": "coordinator"},
        title="campaign",
    )
    stuck_child = _mk_job(store, parent_id=coord, status="queued")
    with store.pool.connection() as conn:
        set_meta(
            conn,
            coord,
            wake_when={
                "kind": "children_done",
                "payload": {"child_job_ids": [stuck_child]},
            },
            wake_deadline=0.0,  # unix epoch 0 — always in the past
        )
        conn.commit()

    result = wake_runner.run_wake_pass(store)

    assert result["ok"] == 1
    assert _status_of(store, coord) == "queued"
    # The bubble lands on the coordinator's own PARENT todo, not on the
    # coordinator job itself.
    assert f"child-failed:{stuck_child}" in _tags_of(store, todo.id)
    assert not any(t.startswith("child-failed:") for t in _tags_of(store, coord))
    # The coordinator job records what happened on itself, for its own
    # next slice to see.
    coord_meta = _job_meta(store, coord)
    assert coord_meta["degraded_children"] == [stuck_child]
    assert "wake_degraded_at" in coord_meta
    # The straggler itself is UNTOUCHED — the parent stops waiting, it
    # doesn't force-fail the child (that's the sweeper/reclaim's job).
    assert _status_of(store, stuck_child) == "queued"
    # REQUIRED: the real coordinator claim (same flags coordinator._claim_jobs
    # uses) must see the re-queued job as claimable.
    with store.pool.connection() as conn:
        claimed = claim_executor_jobs(
            conn, executor="coordinator", limit=10, exclude_paused=True, node=None
        )
        conn.rollback()  # inspection only — don't actually consume the claim
    assert coord in {r[0] for r in claimed}


def test_future_deadline_parent_keeps_waiting(store: Store) -> None:
    """A waiting_children parent whose deadline is still hours away is
    left alone even with a non-terminal child — no false degrade."""
    todo = store.insert_ref(kind="todo", slug=None, title="root", meta={})
    coord = _mk_job(
        store,
        parent_id=todo.id,
        status="waiting_children",
        meta={"job_type": "demo_campaign", "executor": "coordinator"},
        title="campaign",
    )
    stuck_child = _mk_job(store, parent_id=coord, status="running")
    with store.pool.connection() as conn:
        set_meta(
            conn,
            coord,
            wake_when={
                "kind": "children_done",
                "payload": {"child_job_ids": [stuck_child]},
            },
            wake_deadline=time.time() + 3600,
        )
        conn.commit()

    result = wake_runner.run_wake_pass(store)

    assert result["claimed"] == 0
    assert _status_of(store, coord) == "waiting_children"
    assert not any(t.startswith("child-failed:") for t in _tags_of(store, coord))


def test_past_deadline_all_children_terminal_uses_clean_wake_not_degraded(
    store: Store,
) -> None:
    """A past-deadline parent whose children are now ALL terminal wakes
    the CLEAN way (children_done) — the deadline path only ever fires for
    a genuine timeout, never as a second route to the happy ending, so no
    spurious child-failed bubble lands on a parent that was about to wake
    normally anyway."""
    todo = store.insert_ref(kind="todo", slug=None, title="root", meta={})
    coord = _mk_job(
        store,
        parent_id=todo.id,
        status="waiting_children",
        meta={"job_type": "demo_campaign", "executor": "coordinator"},
        title="campaign",
    )
    done_child = _mk_job(store, parent_id=coord, status="succeeded")
    with store.pool.connection() as conn:
        set_meta(
            conn,
            coord,
            wake_when={
                "kind": "children_done",
                "payload": {"child_job_ids": [done_child]},
            },
            wake_deadline=0.0,
        )
        conn.commit()

    result = wake_runner.run_wake_pass(store)

    assert result["ok"] == 1
    assert _status_of(store, coord) == "queued"
    assert not any(  # no degraded bubble — the clean wake fired instead
        t.startswith("child-failed:") for t in _tags_of(store, coord)
    )


def test_at_time_wake_clears_the_stale_lease(store: Store) -> None:
    """A woken job is back in ``queued`` and so holds no claim; leaving
    ``meta.lease_until`` behind makes it look like a job whose executor
    died. The quest reconciler reaps exactly that shape — see
    ``test_woken_loop_is_not_reaped_as_a_reboot_orphan``."""
    coord = _mk_job(
        store,
        parent_id=None,
        status="waiting_time",
        meta={"job_type": "quest_tick", "executor": "coordinator"},
    )
    with store.pool.connection() as conn:
        set_meta(
            conn,
            coord,
            wake_when={"kind": "at_time", "payload": {"ts": 0}},
            lease_until="2020-01-01T00:00:00+00:00",
        )
        conn.commit()

    result = wake_runner.run_wake_pass(store)

    assert result["ok"] == 1
    assert _status_of(store, coord) == "queued"
    assert "lease_until" not in _job_meta(store, coord)


def test_at_time_requeue_echoes_the_park_why(store: Store) -> None:
    """gr508162: a dispatcher annotates its park with
    ``wake_when.payload.why`` (what the wait is for); the re-queue audit
    line echoes it so an ``at_time`` loop's record says what it waited
    for, not just that it woke."""
    coord = _mk_job(
        store,
        parent_id=None,
        status="waiting_time",
        meta={"job_type": "survey_extract", "executor": "coordinator"},
    )
    with store.pool.connection() as conn:
        set_meta(
            conn,
            coord,
            wake_when={
                "kind": "at_time",
                "payload": {
                    "ts": 0,
                    "why": "paused: local reader lane saturated · pause streak 3/24",
                },
            },
        )
        conn.commit()

    result = wake_runner.run_wake_pass(store)

    assert result["ok"] == 1
    with store.pool.connection() as conn:
        texts = [
            str(r[0])
            for r in conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'job_event'",
                (coord,),
            ).fetchall()
        ]
    assert any(
        "re-queued (at_time" in t and "local reader lane saturated" in t for t in texts
    )


def _events(store: Store, ref_id: int) -> list[str]:
    with store.pool.connection() as conn:
        return [
            str(r[0])
            for r in conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s AND chunk_kind = 'job_event'",
                (ref_id,),
            ).fetchall()
        ]


def _retire_job(store: Store, ref_id: int) -> None:
    with store.pool.connection() as conn:
        conn.execute("UPDATE refs SET retired_at = now() WHERE ref_id = %s", (ref_id,))
        conn.commit()


def test_a_due_wake_is_dropped_when_the_job_retires_after_selection(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    job = _mk_job(
        store,
        parent_id=None,
        status="waiting_time",
        meta={"wake_when": {"kind": "at_time", "payload": {"ts": 0, "why": "pause"}}},
    )
    requeue = wake_runner._requeue
    consumed: list[int] = []

    def retire_before_requeue(
        store: Store,
        ref_id: int,
        reason: str,
        *,
        expect: tuple[str, ...] | None = None,
    ) -> bool:
        assert ref_id == job
        consumed.append(job)
        _retire_job(store, job)
        return requeue(store, ref_id, reason, expect=expect)

    monkeypatch.setattr(wake_runner, "_requeue", retire_before_requeue)
    with caplog.at_level("INFO", logger=wake_runner.__name__):
        result = wake_runner.run_wake_pass(store)
    assert result == {"claimed": 0, "ok": 0, "failed": 0}
    assert consumed == [job]
    assert _status_of(store, job) == "waiting_time"
    assert _events(store, job) == []
    assert f"job {job} is gone; dropped queued wake" in caplog.text
    assert wake_runner.run_wake_pass(store) == result
    assert consumed == [job]


def test_a_manual_wake_is_dropped_when_the_job_has_retired(store: Store) -> None:
    job = _mk_job(store, parent_id=None, status="waiting_time")
    _retire_job(store, job)

    assert wake_runner._requeue(store, job, "manual") is False
    assert _events(store, job) == []
    assert _status_of(store, job) == "waiting_time"
    assert wake_runner.run_wake_pass(store) == {"claimed": 0, "ok": 0, "failed": 0}


def test_a_parked_cancel_is_dropped_when_the_job_retires_after_selection(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    job = _mk_job(
        store,
        parent_id=None,
        status="cancel_requested",
        meta={"wake_when": {"kind": "at_time", "payload": {"ts": 0}}},
    )
    cancel = wake_runner._cancel_parked
    consumed: list[int] = []

    def retire_before_cancel(store: Store, ref_id: int) -> bool:
        assert ref_id == job
        consumed.append(job)
        _retire_job(store, job)
        return cancel(store, ref_id)

    monkeypatch.setattr(wake_runner, "_cancel_parked", retire_before_cancel)
    with caplog.at_level("INFO", logger=wake_runner.__name__):
        result = wake_runner.run_wake_pass(store)
    assert result == {"claimed": 0, "ok": 0, "failed": 0}
    assert consumed == [job]
    assert _events(store, job) == []
    assert _status_of(store, job) == "cancel_requested"
    assert f"job {job} is gone; dropped parked cancel" in caplog.text
    assert wake_runner.run_wake_pass(store) == result
    assert consumed == [job]


def test_a_degraded_wake_is_dropped_when_the_job_retires_after_selection(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    parent = store.insert_ref(kind="todo", slug=None, title="root", meta={})
    child = _mk_job(store, parent_id=None, status="queued")
    job = _mk_job(
        store,
        parent_id=parent.id,
        status="waiting_children",
        meta={
            "wake_when": {
                "kind": "children_done",
                "payload": {"child_job_ids": [child]},
            },
            "wake_deadline": 0,
        },
    )
    requeue = wake_runner._requeue_degraded
    consumed: list[int] = []

    def retire_before_requeue(store: Store, ref_id: int, children: list[int]) -> bool:
        assert ref_id == job
        assert children == [child]
        consumed.append(job)
        _retire_job(store, job)
        return requeue(store, ref_id, children)

    monkeypatch.setattr(wake_runner, "_requeue_degraded", retire_before_requeue)
    with caplog.at_level("INFO", logger=wake_runner.__name__):
        result = wake_runner.run_wake_pass(store)
    assert result == {"claimed": 0, "ok": 0, "failed": 0}
    assert consumed == [job]
    assert _status_of(store, job) == "waiting_children"
    assert _events(store, job) == []
    assert "degraded_children" not in _job_meta(store, job)
    assert f"child-failed:{child}" not in _tags_of(store, parent.id)
    assert f"job {job} is gone; dropped degraded wake" in caplog.text
    assert wake_runner.run_wake_pass(store) == result
    assert consumed == [job]


def test_cancel_on_a_parked_job_cancels_it_in_place(store: Store) -> None:
    """gr570507: ``STATUS:cancel_requested`` on a lane-parked job was
    re-queued — ``queued`` replaced the cancel (``STATUS:`` is
    closed-prefix) and the next claim launched the job as if never
    cancelled. Nobody holds a parked job (``park_job_until`` released its
    reservation, ``submit_started_at`` was cleared, no compute handle), so
    the wake pass cancels it where it sits and echoes the park's why."""
    job = _mk_job(
        store,
        parent_id=None,
        status="cancel_requested",
        meta={"job_type": "run_slice", "executor": "ssh_node"},
    )
    with store.pool.connection() as conn:
        set_meta(
            conn,
            job,
            wake_when={
                "kind": "at_time",
                "payload": {"ts": 2**40, "why": "lane 'claude-sub' at its cap"},
            },
            compute_handle=None,
            submit_started_at=None,
        )
        conn.commit()

    result = wake_runner.run_wake_pass(store)

    assert result == {"claimed": 1, "ok": 1, "failed": 0}
    assert _status_of(store, job) == "cancelled"
    texts = _events(store, job)
    assert any("cancelled while parked" in t and "claude-sub" in t for t in texts)
    assert not any("re-queued" in t for t in texts)


def test_cancel_on_a_launched_job_is_left_to_its_executor(store: Store) -> None:
    """A job that parked once keeps ``meta.wake_when`` after it launches.
    With a compute handle the executor's own cancel drive owns the stop
    (``ssh_node._cancelling_jobs`` TERM/KILLs the process); the wake pass
    must neither cancel nor re-queue it — a re-queue would launch a
    second compute beside the first."""
    job = _mk_job(
        store,
        parent_id=None,
        status="cancel_requested",
        meta={"job_type": "run_slice", "executor": "ssh_node"},
    )
    with store.pool.connection() as conn:
        set_meta(
            conn,
            job,
            wake_when={"kind": "at_time", "payload": {"ts": 0}},
            compute_handle={"pid": 4242, "pgid": 4242},
        )
        conn.commit()

    result = wake_runner.run_wake_pass(store)

    assert result == {"claimed": 0, "ok": 0, "failed": 0}
    assert _status_of(store, job) == "cancel_requested"
    assert _events(store, job) == []


def test_woken_loop_is_not_reaped_as_a_reboot_orphan(store: Store) -> None:
    """The bug this clearing exists for, end to end.

    A loop parked on ``at_time`` is woken by a live wake_runner. Its last
    chunk is the wake audit line and its old lease is long expired, so
    before the fix the reconciler's orphan arm matched it and cancelled a
    perfectly healthy loop — 47 quest_tick loops died this way in three
    days with 0 succeeding (prod job 393999 was reaped 13 minutes after
    being woken)."""
    from precis.quest.loop import _reap_orphaned_loop

    quest = store.insert_ref(kind="quest", slug=None, title="q", meta={})
    coord = _mk_job(
        store,
        parent_id=None,
        status="waiting_time",
        meta={
            "job_type": "quest_tick",
            "executor": "coordinator",
            "idem_key": f"quest_tick:{quest.id}",
        },
    )
    with store.pool.connection() as conn:
        set_meta(
            conn,
            coord,
            wake_when={"kind": "at_time", "payload": {"ts": 0}},
            lease_until="2020-01-01T00:00:00+00:00",
        )
        conn.commit()

    wake_runner.run_wake_pass(store)
    # Age the wake audit chunk past the grace window. Without this the
    # test passes even with the fix removed: the chunk the wake just
    # wrote is itself fresh enough to hold the reaper off, which is
    # exactly why the reap lands ~13 minutes later in prod and not
    # immediately. The lease is what has to carry the job after that.
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET created_at = now() - interval '20 minutes' "
            " WHERE ref_id = %s",
            (coord,),
        )
        conn.commit()

    reaped = _reap_orphaned_loop(store, int(quest.id), grace_s=600)

    assert reaped is None, "a freshly woken loop must not read as an orphan"
    assert _status_of(store, coord) == "queued"


def test_yield_park_releases_the_claim_lease(store: Store) -> None:
    """gr507636: persisting a Yield IS releasing the claim — the park must
    drop ``meta.lease_until`` the same way the wake_runner's re-queue does,
    so the parked job can't read as an expired claim to the quest
    reconciler's reboot-orphan reap (the re-queue clear only covered the
    back half of the same window)."""
    from precis.workers.executors._yield import WakeWhen, Yield

    coord = _mk_job(
        store,
        parent_id=None,
        status="running",
        meta={"job_type": "quest_tick", "executor": "coordinator"},
    )
    with store.pool.connection() as conn:
        set_meta(conn, coord, lease_until="2030-01-01T00:00:00+00:00")
        conn.commit()

    coordinator._persist_dispatch_result(
        store,
        coord,
        Yield(
            state={"phase": "await"},
            wake_when=WakeWhen("at_time", {"ts": 0}),
        ),
    )

    assert "lease_until" not in _job_meta(store, coord)
    assert _status_of(store, coord) == "waiting_time"

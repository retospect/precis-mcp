"""Stuck-job sweeper tests — transition, dedup, race-skip, bubble.

The sweeper is SQL-only: any ``kind='job'`` whose current
``STATUS:running`` is older than the threshold flips to
``STATUS:failed`` with an ``swept:claim-orphaned`` open tag and the
parent's ``child-failed:<job_id>`` bubble fires.

Tests:

* fresh STATUS:running (< threshold) is left alone
* stale STATUS:running (> threshold) is transitioned, parent gets
  ``child-failed:<job>``, and a ``swept:claim-orphaned`` tag lands
* already-failed jobs are skipped (idempotent)
* bubble has no parent → no crash (orphan job edge case)

Mirrors ``test_nursery.py``'s SQL-backdate-via-``ref_tags.created_at``
pattern.
"""

from __future__ import annotations

import re
import time

import pytest

from precis.dispatch import Hub
from precis.handlers.todo import TodoHandler
from precis.store import Store
from precis.store.types import Tag
from precis.workers.sweeper import (
    _KIND_PROVIDER_GC_LOCK,
    _REOPEN_MAX_ATTEMPTS,
    _WORKER_LOG_GC_BATCH,
    _WORKER_LOG_GC_LOCK,
    _WORKER_LOG_GC_SQL,
    UNPARK_CAP,
    _gc_kind_providers,
    _gc_transcripts,
    _gc_worker_logs,
    _reopen_transient_failed_embeds,
    _reopen_transient_failed_summaries,
    run_sweeper_pass,
)


@pytest.fixture
def handler(hub: Hub) -> TodoHandler:
    return TodoHandler(hub=hub)


def _id_of(body: str) -> int:
    match = re.search(r'"id": (\d+)', body)
    assert match is not None, body
    return int(match[1])


def _query(store: Store, sql: str, params: tuple) -> list:
    with store.pool.connection() as conn:
        return conn.execute(sql, params).fetchall()


def _insert_worker_log(store: Store, host: str, *, age_days: int) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (ts, host, level, message) "
            "VALUES (now() - make_interval(days => %s), %s, 'INFO', 'gc-test')",
            (age_days, host),
        )
        conn.commit()


def _insert_worker_process_log(
    store: Store, host: str, process: str, *, age_minutes: float
) -> None:
    """Seed a ``worker_logs`` row for a continuous daemon process — the
    dead-node reap's "is the target_node worker alive" signal."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (ts, host, process, level, message) "
            "VALUES (now() - (%s || ' minutes')::interval, %s, %s, 'INFO', 'alive-test')",
            (age_minutes, host, process),
        )
        conn.commit()


def _upsert_host_heartbeat(store: Store, host: str, *, age_minutes: float) -> None:
    """Seed/refresh a ``host_heartbeat`` row — the dead-node reap's "is the
    host itself up" signal (PK on ``host``, so this is an upsert)."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO host_heartbeat (host, ts) "
            "VALUES (%s, now() - (%s || ' minutes')::interval) "
            "ON CONFLICT (host) DO UPDATE SET ts = excluded.ts",
            (host, age_minutes),
        )
        conn.commit()


def _backdate_ref_created_at(store: Store, ref_id: int, *, days: int) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - %s::interval WHERE ref_id = %s",
            (f"{days} days", ref_id),
        )
        conn.commit()


def test_gc_transcripts_strips_transcript_raw_alongside_transcript(
    store: Store,
) -> None:
    # gr170252: quest_tick's job-ref transcript companion
    # (``meta.transcript_raw``, :func:`precis.quest.tick._persist_job_transcript`)
    # rides the SAME retention clock as a plan_tick's ``meta.transcript`` — no
    # separate knob, no separate GC path. A job past the window loses both
    # keys in the one UPDATE; a fresh job keeps both.
    old_job = store.insert_ref(
        kind="job",
        slug=None,
        title="old quest_tick coordinator",
        meta={
            "transcript": "quest_tick #1 [failed] mode=local",
            "transcript_raw": "raw model output",
        },
    )
    _backdate_ref_created_at(store, old_job.id, days=40)

    fresh_job = store.insert_ref(
        kind="job",
        slug=None,
        title="fresh quest_tick coordinator",
        meta={
            "transcript": "quest_tick #2 [succeeded] mode=local",
            "transcript_raw": "raw model output",
        },
    )

    reaped = _gc_transcripts(store)

    assert reaped >= 1
    got_old = store.get_ref(kind="job", id=old_job.id)
    assert got_old is not None
    assert "transcript" not in got_old.meta
    assert "transcript_raw" not in got_old.meta

    got_fresh = store.get_ref(kind="job", id=fresh_job.id)
    assert got_fresh is not None
    assert got_fresh.meta.get("transcript")
    assert got_fresh.meta.get("transcript_raw")


def test_gc_worker_logs_prunes_aged_and_is_single_flight(store: Store) -> None:
    # worker_logs is insert-only; the sweeper prunes rows past the 30d window,
    # single-flighted (the sweeper runs fleet-wide). Tag by a uuid host so the
    # shared precis_test DB doesn't perturb the assertion.
    from uuid import uuid4

    host = f"gc-{uuid4().hex[:8]}"

    def _count() -> int:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT count(*) FROM worker_logs WHERE host = %s", (host,)
            ).fetchone()
        assert row is not None
        return int(row[0])

    for _ in range(3):
        _insert_worker_log(store, host, age_days=100)  # past the window
    for _ in range(2):
        _insert_worker_log(store, host, age_days=1)  # fresh — keep
    assert _count() == 5

    # A held lock makes the pruner fast-fail (0), deleting nothing — the guard
    # that stops the fleet from piling concurrent prunes onto the DB.
    with store.pool.connection() as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (_WORKER_LOG_GC_LOCK,))
        holder.commit()
        assert _gc_worker_logs(store) == 0
        assert _count() == 5
        holder.execute("SELECT pg_advisory_unlock(%s)", (_WORKER_LOG_GC_LOCK,))
        holder.commit()

    # Lock free: aged rows pruned, the 2 fresh rows survive.
    _gc_worker_logs(store)
    assert _count() == 2


def test_gc_worker_logs_plan_uses_ts_index(store: Store) -> None:
    # gr573439: the GC's `ts < cutoff LIMIT n` subquery is a bare-ts read.
    # Once the backlog drained, retention deletes freed heap space that new
    # inserts reuse, so aged rows no longer sit at the heap head and the
    # unordered LIMIT seq-scanned most of the table every pass. 0315's
    # (ts) b-tree turns it into a range scan. Seq and bitmap scans are off
    # so the tiny test table can't hide a missing index behind a cheap
    # seq scan.
    with store.pool.connection() as conn:
        conn.execute("SET LOCAL enable_seqscan = off")
        conn.execute("SET LOCAL enable_bitmapscan = off")
        plan = "\n".join(
            str(r[0])
            for r in conn.execute(
                "EXPLAIN " + _WORKER_LOG_GC_SQL, ("30 days", _WORKER_LOG_GC_BATCH)
            ).fetchall()
        )
    assert "worker_logs_ts_idx" in plan, plan


def test_gc_kind_providers_prunes_aged_and_is_single_flight(store: Store) -> None:
    # gr452084 defect 4: kind_provider is a boot-time UPSERT nothing pruned; a
    # (host, process) that stopped booting ages past the 30d window. Tag by a
    # uuid host so the shared precis_test DB doesn't perturb the assertion.
    from uuid import uuid4

    host = f"kp-{uuid4().hex[:8]}"

    def _count() -> int:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT count(*) FROM kind_provider WHERE host = %s", (host,)
            ).fetchone()
        assert row is not None
        return int(row[0])

    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO kind_provider (slug, host, process, last_seen) "
            "VALUES ('paper', %s, 'precis-test', now() - interval '100 days'), "
            "       ('todo',  %s, 'precis-test', now() - interval '100 days'), "
            "       ('se',    %s, 'precis-test', now())",
            (host, host, host),
        )
        conn.commit()
    assert _count() == 3

    # A held lock makes the pruner fast-fail (0) — the fleet-wide single-flight.
    with store.pool.connection() as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (_KIND_PROVIDER_GC_LOCK,))
        holder.commit()
        assert _gc_kind_providers(store) == 0
        assert _count() == 3
        holder.execute("SELECT pg_advisory_unlock(%s)", (_KIND_PROVIDER_GC_LOCK,))
        holder.commit()

    # Lock free: the two aged rows go, the fresh one survives.
    _gc_kind_providers(store)
    assert _count() == 1


def _mint_running_job(
    store: Store,
    parent_id: int | None,
    *,
    backdate_hours: float,
    lease_offset_hours: float | None = None,
    executor: str = "coordinator",
    job_type: str = "plan_tick",
    params: dict | None = None,
) -> int:
    """Insert a ``kind='job'`` ref, tag STATUS:running, backdate the tag.

    ``lease_offset_hours`` (optional) stamps ``meta.lease_until`` at
    ``now() + offset``: a positive value gives a *live* lease (worker
    still owns the job — must not be swept), a negative value an
    *expired* one. ``None`` leaves the meta lease-less (legacy job).

    ``executor`` sets ``meta.executor`` — default ``"coordinator"``, the
    one executor that still depends on this wall-clock sweep as its only
    crash recovery (§H piece 6: ``ssh_node`` / ``claude_inproc`` /
    ``claude_docker`` all now reclaim their own expired-lease running jobs
    and are excluded from the generic timeout sweep — pass one of those
    explicitly to exercise/assert that exclusion).
    """
    meta: dict = {"job_type": job_type, "executor": executor}
    if params is not None:
        meta["params"] = params
    job = store.insert_ref(
        kind="job",
        slug=None,
        title="plan_tick test job",
        meta=meta,
        parent_id=parent_id,
    )
    store.add_tag(
        job.id,
        Tag.closed("STATUS", "running"),
        set_by="system",
        replace_prefix=True,
    )
    with store.pool.connection() as conn:
        conn.execute(
            """
            UPDATE ref_tags
               SET created_at = now() - %s::interval
             WHERE ref_id = %s
               AND tag_id IN (
                 SELECT tag_id FROM tags
                  WHERE namespace='STATUS' AND value='running'
               )
            """,
            (f"{backdate_hours} hours", job.id),
        )
        if lease_offset_hours is not None:
            conn.execute(
                "UPDATE refs SET meta = meta || jsonb_build_object("
                "  'lease_until', (now() + %s::interval)::text) "
                "WHERE ref_id = %s",
                (f"{lease_offset_hours} hours", job.id),
            )
            conn.commit()
    return int(job.id)


def test_fresh_running_job_is_left_alone(handler: TodoHandler, store: Store) -> None:
    """A STATUS:running tag younger than the threshold is not swept."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(store, rid, backdate_hours=0.1)

    result = run_sweeper_pass(store, limit=10)

    assert result.ok == 0
    assert result.claimed == 0
    tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in tags
    assert "STATUS:failed" not in tags


def test_stale_running_job_is_swept_and_parent_bubbled(
    handler: TodoHandler, store: Store
) -> None:
    """Stale STATUS:running → STATUS:failed + swept tag.

    The parent bubble itself is infra-class bounded auto-retry (see
    ``test_infra_orphan_retry_*`` below) — a single sweep, under the
    retry cap, must NOT latch ``child-failed:`` on the parent. The old
    "always latches on the first sweep" behaviour is exactly the bug the
    2026-07-26→30 incident was filed against.
    """
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(store, rid, backdate_hours=2.0)

    result = run_sweeper_pass(store, limit=10)

    assert result.ok == 1
    assert result.failed == 0
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:failed" in job_tags
    assert "STATUS:running" not in job_tags
    assert "swept:claim-orphaned" in job_tags
    parent_tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{job_id}" not in parent_tags


def test_stale_coordinator_job_is_swept_to_cancelled_not_failed(
    handler: TodoHandler, store: Store
) -> None:
    """A claim-orphaned ``coordinator`` row terminalizes as ``cancelled``.

    2026-08-12 incident: deploy SIGKILLs orphaned every quest loop; the
    sweeper marked them ``failed``, which quest/loop.py's
    ``_failed_rest_cooldown_active`` reads as "the tick is broken — back
    off exponentially", stalling all quests ~3 h for a death the deploy
    inflicted. ``cancelled`` is the reconciler's reboot-orphan reap
    semantics: re-mint immediately. No failure bubble either —
    cancellation is not a failure.
    """
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store, rid, backdate_hours=2.0, executor="coordinator", job_type="quest_tick"
    )

    result = run_sweeper_pass(store, limit=10)

    assert result.ok == 1
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:cancelled" in job_tags
    assert "STATUS:failed" not in job_tags
    assert "STATUS:running" not in job_tags
    assert "swept:claim-orphaned" in job_tags  # recovery path stays legible
    parent_tags = {str(t) for t in store.tags_for(rid)}
    # no child-failed bubble, now or ever (not retry-cap gated — skipped)
    assert not any(t.startswith("child-failed") for t in parent_tags)


def test_swept_cancelled_coordinator_loop_is_not_backoff_gated(
    handler: TodoHandler, store: Store
) -> None:
    """End-to-end with quest/loop.py: after a sweep, the quest's most-recent
    loop rests ``cancelled``, so ``_failed_rest_cooldown_active`` must NOT
    hold the re-mint back."""
    from precis.quest.loop import _failed_rest_cooldown_active

    quest = store.insert_ref(kind="quest", slug=None, title="test quest", meta={})
    job_id = _mint_running_job(
        store,
        quest.id,
        backdate_hours=2.0,
        executor="coordinator",
        job_type="quest_tick",
        params={"quest_id": quest.id, "tier": "big"},
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || jsonb_build_object("
            "  'idem_key', 'quest_tick:' || %s::text) WHERE ref_id = %s",
            (quest.id, job_id),
        )
        conn.commit()

    assert run_sweeper_pass(store, limit=10).ok == 1
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:cancelled" in job_tags
    assert (
        _failed_rest_cooldown_active(store, quest.id, base_s=1800, max_s=21600) is False
    )


def test_stale_running_job_with_live_lease_is_left_alone(
    handler: TodoHandler, store: Store
) -> None:
    """A job past the hours threshold but with an unexpired ``lease_until``
    is still owned by a live worker — the sweeper must not touch it.

    Mirrors the ``coordinator`` executor's own short-lease-per-slice
    pattern (a live lease means a slice is still in flight, even once the
    original ``STATUS:running`` tag is well past the hours threshold)."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    # STATUS:running is 1.1h old (> threshold) but the lease still has
    # ~30 min to run, mirroring a coordinator slice claimed ~1h ago.
    job_id = _mint_running_job(store, rid, backdate_hours=1.1, lease_offset_hours=0.5)

    result = run_sweeper_pass(store, limit=10)

    assert result.claimed == 0
    assert result.ok == 0
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in job_tags
    assert "STATUS:failed" not in job_tags
    parent_tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{job_id}" not in parent_tags


def test_stale_running_job_with_expired_lease_is_swept(
    handler: TodoHandler, store: Store
) -> None:
    """Once the lease has expired (and the hours threshold is past) the
    worker is presumed dead — the sweeper transitions it as before."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(store, rid, backdate_hours=2.0, lease_offset_hours=-0.5)

    result = run_sweeper_pass(store, limit=10)

    assert result.ok == 1
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:failed" in job_tags
    assert "swept:claim-orphaned" in job_tags


# ── infra-class bounded auto-retry (2026-07-30 agent-lane stall) ──────


def test_infra_orphan_retry_leaves_parent_a_candidate_and_re_mints(
    handler: TodoHandler, store: Store
) -> None:
    """A single sweep-caused (infra-class) child failure, under the retry
    cap, must NOT latch ``child-failed:`` — the parent stays/re-becomes a
    dispatch candidate WITHOUT any manual tag removal, and a fresh child
    actually mints on the next dispatch tick (the whole point of the
    bounded-retry fix: re-dispatch must be real, not just "tag absent")."""
    from precis.workers.dispatch import _candidate_parent_ids, run_dispatch_pass

    r = handler.put(
        text="planner",
        meta={"executor": "claude_inproc", "job_type": "fix_gripe", "params": {}},
    )
    rid = _id_of(r.body)
    job_id = _mint_running_job(store, rid, backdate_hours=2.0)

    result = run_sweeper_pass(store, limit=10)
    assert result.ok == 1

    parent_tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{job_id}" not in parent_tags
    assert rid in _candidate_parent_ids(store, limit=50)

    dispatch_result = run_dispatch_pass(store)
    assert dispatch_result.claimed == 1
    assert dispatch_result.ok == 1
    child_job_ids = {
        int(row[0])
        for row in _query(
            store,
            "SELECT ref_id FROM refs WHERE parent_id = %s AND kind = 'job' "
            "AND retired_at IS NULL",
            (rid,),
        )
    }
    assert job_id in child_job_ids
    assert len(child_job_ids) == 2  # the swept job + the freshly minted one
    fresh_id = next(iter(child_job_ids - {job_id}))
    fresh_tags = {str(t) for t in store.tags_for(fresh_id)}
    assert "STATUS:queued" in fresh_tags


def test_infra_orphan_retry_latches_past_the_cap(
    handler: TodoHandler, store: Store
) -> None:
    """Repeated infra-class (sweeper) failures on the same parent, past
    ``ORPHAN_RETRY_CAP``, DO latch — a persistently-orphaned coordinator
    (dead executor, not a transient sweep) must stop instead of retrying
    forever. Latches with both ``child-failed:`` and
    ``halt:orphan-retry-cap`` for visibility."""
    from precis.utils.job_bubble import ORPHAN_RETRY_CAP
    from precis.workers.dispatch import _candidate_parent_ids

    r = handler.put(
        text="chronically orphaned planner",
        meta={"executor": "claude_inproc", "job_type": "fix_gripe", "params": {}},
    )
    rid = _id_of(r.body)

    last_job_id = None
    for i in range(ORPHAN_RETRY_CAP):
        last_job_id = _mint_running_job(store, rid, backdate_hours=2.0)
        result = run_sweeper_pass(store, limit=10)
        assert result.ok == 1
        if i < ORPHAN_RETRY_CAP - 1:
            parent_tags = {str(t) for t in store.tags_for(rid)}
            assert f"child-failed:{last_job_id}" not in parent_tags
            assert "halt:orphan-retry-cap" not in parent_tags

    parent_tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{last_job_id}" in parent_tags
    assert "halt:orphan-retry-cap" in parent_tags
    assert rid not in _candidate_parent_ids(store, limit=50)


def test_infra_orphan_retry_never_fires_on_live_lease(
    handler: TodoHandler, store: Store
) -> None:
    """A child still within its lease is not sweep-eligible at all, so the
    infra-retry counter must never bump — mirrors
    ``test_stale_running_job_with_live_lease_is_left_alone``, plus asserts
    the bounded-retry counter itself stayed untouched (lease-race safety:
    an auto-retry must never fire while a live worker could still be
    holding the job)."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(store, rid, backdate_hours=1.1, lease_offset_hours=0.5)

    result = run_sweeper_pass(store, limit=10)

    assert result.claimed == 0
    assert result.ok == 0
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in job_tags
    assert "swept:claim-orphaned" not in job_tags
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta->'orphan_retry_count' FROM refs WHERE ref_id = %s", (rid,)
        ).fetchone()
    assert row is not None
    assert row[0] is None


def test_ssh_node_job_is_never_swept(handler: TodoHandler, store: Store) -> None:
    """An ``ssh_node``-executor job past the threshold with an *expired* lease
    is left alone — that executor reclaims and retries its own crashed jobs
    (lease-steal + attempt cap), so a sweeper failure here would race and win
    the steal, stranding the compute result instead of re-running it."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=2.0,
        lease_offset_hours=-0.5,
        executor="ssh_node",
    )

    result = run_sweeper_pass(store, limit=10)

    assert result.claimed == 0
    assert result.ok == 0
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in job_tags  # left for the executor to reclaim
    assert "STATUS:failed" not in job_tags
    parent_tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{job_id}" not in parent_tags


def test_claude_inproc_job_is_never_swept_by_generic_timeout(
    handler: TodoHandler, store: Store
) -> None:
    """§H piece 6: ``claude_inproc`` also now reclaims its own expired-lease
    running jobs (epoch-aware lease-steal + generalized attempt cap) — the
    ~90-min bounce wedge this closed would have been re-introduced by the
    generic sweep racing it. Mirrors ``test_ssh_node_job_is_never_swept``."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=2.0,
        lease_offset_hours=-0.5,
        executor="claude_inproc",
    )

    result = run_sweeper_pass(store, limit=10)

    assert result.claimed == 0
    assert result.ok == 0
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in job_tags  # left for the executor to reclaim
    parent_tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{job_id}" not in parent_tags


def test_coordinator_job_still_swept_by_generic_timeout(
    handler: TodoHandler, store: Store
) -> None:
    """``coordinator`` does NOT opt into ``reclaim_stale_running`` (a
    crashed slice has no reclaim path of its own — see
    ``executors/coordinator.py``'s own note), so it must NOT be swept into
    the §H piece 6 exclusion list — it still depends on this wall-clock
    sweep as its only crash recovery."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=2.0,
        lease_offset_hours=-0.1,
        executor="coordinator",
    )

    result = run_sweeper_pass(store, limit=10)

    assert result.ok == 1
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:failed" in job_tags
    assert "swept:claim-orphaned" in job_tags


def test_claude_docker_job_is_never_swept_by_generic_timeout(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§H piece 6: ``claude_docker`` now reclaims its own expired-lease
    running jobs (epoch-aware lease-steal + generalized attempt cap), so
    it's excluded from the generic wall-clock timeout sweep exactly like
    ``ssh_node`` — mirrors ``test_ssh_node_job_is_never_swept``. (Its
    container is instead reaped on its OWN terminal paths, including a
    wall-clock deadline kill — ``executors/claude_docker.py``'s
    ``_poll_job``/``_terminate`` — not by this sweeper's
    ``_kill_job_container`` any more.)"""
    from precis.workers.executors import claude_docker

    killed: list[str] = []
    monkeypatch.setattr(claude_docker, "_reap", lambda name: killed.append(name))
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=2.0,
        lease_offset_hours=-0.5,
        executor="claude_docker",
    )

    result = run_sweeper_pass(store, limit=10)

    assert result.claimed == 0
    assert result.ok == 0
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in job_tags  # left for the executor to reclaim
    assert "STATUS:failed" not in job_tags
    assert killed == []


def test_swept_struct_relax_job_kills_its_compute_container(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A swept ``struct_relax`` job's ``precis-job-<id>`` container is killed
    on its ``target_node`` (gripe 50905)."""
    from precis.workers.job_types import struct_relax

    killed: list[tuple[int, str | None]] = []
    monkeypatch.setattr(
        struct_relax,
        "kill_container",
        lambda ref_id, *, node=None, **kw: killed.append((ref_id, node)),
    )
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    # executor left at the default (coordinator, non-lease-owning) so this
    # reaches the generic timeout path — a real struct_relax job runs under
    # ssh_node, which is excluded above; this pins the job_type→
    # kill_container wiring itself, independent of that exclusion
    # (belt-and-suspenders is the stale-container watchdog, tested
    # separately).
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=2.0,
        job_type="struct_relax",
        params={"target_node": "spruce"},
    )

    result = run_sweeper_pass(store, limit=10)

    assert result.ok == 1
    assert killed == [(job_id, "spruce")]


def test_kill_job_container_never_raises(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container-kill failure (docker/ssh down) must not crash the sweep —
    the DB-row transition already succeeded and must stay that way."""
    from precis.workers.job_types import struct_relax

    def _raise(*a, **kw):
        raise OSError("no docker")

    monkeypatch.setattr(struct_relax, "kill_container", _raise)
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(store, rid, backdate_hours=2.0, job_type="struct_relax")

    result = run_sweeper_pass(store, limit=10)

    assert result.ok == 1  # the DB transition still succeeded
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:failed" in job_tags


def test_stale_dft_container_watchdog_local_node_every_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the DFT node itself the watchdog reaps every pass, unthrottled;
    with no DFT node configured it is a no-op."""
    from precis.workers import sweeper
    from precis.workers.job_types import struct_relax

    calls: list[int] = []

    def _fake_reap(**kw: object) -> int:
        calls.append(1)
        return 3

    monkeypatch.setattr(struct_relax, "reap_stale_containers", _fake_reap)

    monkeypatch.setattr(struct_relax, "_NODE", None)
    assert sweeper._reap_stale_dft_containers() == 0
    assert calls == []

    monkeypatch.setattr(struct_relax, "_NODE", "spruce")
    monkeypatch.setenv("PRECIS_NODE", "spruce")
    assert sweeper._reap_stale_dft_containers() == 3
    assert sweeper._reap_stale_dft_containers() == 3
    assert calls == [1, 1]


def test_stale_dft_container_watchdog_remote_throttled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sweeper host that is NOT the DFT node still reaps (the DFT node
    may run a heartbeat-only worker with no sweeper of its own, gr310809)
    but throttled — one ssh scan per interval, not one per per-minute
    pass."""
    from precis.workers import sweeper
    from precis.workers.job_types import struct_relax

    calls: list[int] = []

    def _fake_reap(**kw: object) -> int:
        calls.append(1)
        return 2

    monkeypatch.setattr(struct_relax, "reap_stale_containers", _fake_reap)
    monkeypatch.setattr(struct_relax, "_NODE", "poplar")
    monkeypatch.setenv("PRECIS_NODE", "maple")
    monkeypatch.setattr(sweeper, "_last_remote_dft_reap", float("-inf"))

    assert sweeper._reap_stale_dft_containers() == 2
    assert calls == [1]
    # Immediately again: inside the throttle window — no second ssh scan.
    assert sweeper._reap_stale_dft_containers() == 0
    assert calls == [1]
    # Window elapsed: reaps again.
    monkeypatch.setattr(
        sweeper,
        "_last_remote_dft_reap",
        time.monotonic() - sweeper._remote_dft_reap_interval_s() - 1.0,
    )
    assert sweeper._reap_stale_dft_containers() == 2
    assert calls == [1, 1]


def test_already_failed_job_is_skipped(handler: TodoHandler, store: Store) -> None:
    """STATUS:failed jobs are not re-swept (idempotency)."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(store, rid, backdate_hours=2.0)

    first = run_sweeper_pass(store, limit=10)
    assert first.ok == 1

    second = run_sweeper_pass(store, limit=10)
    assert second.ok == 0
    assert second.claimed == 0


def test_orphan_job_without_parent_does_not_crash(store: Store) -> None:
    """A job with ``parent_id IS NULL`` sweeps cleanly; bubble no-ops."""
    job_id = _mint_running_job(store, None, backdate_hours=2.0)

    result = run_sweeper_pass(store, limit=10)
    assert result.ok == 1

    tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:failed" in tags


def _seed_failed_embed(
    store: Store,
    *,
    last_error: str | None,
    status: str = "failed",
    attempts: int = 1,
) -> int:
    """Create a ref + one chunk + a single ``chunk_embeddings`` row; return the
    chunk_id. Used to seed the sweeper's transient-failed re-open scenarios."""
    ref = store.insert_ref(kind="memory", slug=None, title="t", meta={})
    with store.pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
            "VALUES (%s, 0, 'paragraph', %s) RETURNING chunk_id",
            (ref.id, "a passage of prose long enough to embed and keyword"),
        ).fetchone()
        assert row is not None
        cid = int(row[0])
        conn.execute(
            "INSERT INTO chunk_embeddings "
            "(chunk_id, embedder, status, attempts, last_error) "
            "VALUES (%s, 'bge-m3', %s, %s, %s)",
            (cid, status, attempts, last_error),
        )
        conn.commit()
    return int(cid)


def test_sweeper_reopens_transient_failed_embeds(store: Store) -> None:
    """The sweeper DELETEs transient-classified ``status='failed'`` embed rows
    (embedder-down / OOM) so the embed pass re-claims them — but leaves genuine
    faults and over-cap rows terminal, and never touches ``ok`` rows."""
    transient = _seed_failed_embed(
        store, last_error="all embedder endpoints failed (['http://127.0.0.1:8181'])"
    )
    oom = _seed_failed_embed(
        store, last_error="MPS backend out of memory (MPS allocated: 15.03 GiB)"
    )
    poison = _seed_failed_embed(
        store, last_error="embedding dimension mismatch: expected 1024 got 768"
    )
    over_cap = _seed_failed_embed(
        store,
        last_error="all embedder endpoints failed",
        attempts=_REOPEN_MAX_ATTEMPTS,
    )
    ok_row = _seed_failed_embed(store, last_error=None, status="ok")
    mine = [transient, oom, poison, over_cap, ok_row]

    n = _reopen_transient_failed_embeds(store, limit=1000)

    assert n >= 2  # at least my two transient rows (shared DB may add more)
    with store.pool.connection() as conn:
        surviving = {
            r[0]
            for r in conn.execute(
                "SELECT chunk_id FROM chunk_embeddings WHERE chunk_id = ANY(%s)",
                (mine,),
            ).fetchall()
        }
    assert transient not in surviving  # transient outage → re-opened
    assert oom not in surviving  # OOM spike is transient → re-opened
    assert poison in surviving  # genuine per-chunk fault → stays terminal
    assert over_cap in surviving  # attempts at cap → not re-opened (no loop)
    assert ok_row in surviving  # ok row is never touched


def test_sweeper_embed_reopen_disabled_at_zero_limit(store: Store) -> None:
    """``limit=0`` (env off-switch) is a no-op — nothing re-opened."""
    transient = _seed_failed_embed(store, last_error="all embedder endpoints failed")
    assert _reopen_transient_failed_embeds(store, limit=0) == 0
    with store.pool.connection() as conn:
        still_there = conn.execute(
            "SELECT 1 FROM chunk_embeddings WHERE chunk_id = %s", (transient,)
        ).fetchone()
    assert still_there is not None


def _seed_failed_summary(
    store: Store,
    *,
    last_error: str | None,
    status: str = "failed",
    attempts: int = 3,
    summarizer: str = "llm-v1",
) -> int:
    """Create a ref + one chunk + a single ``chunk_summaries`` row; return the
    chunk_id. Mirrors ``_seed_failed_embed`` for the llm-v1 gloss re-open."""
    ref = store.insert_ref(kind="memory", slug=None, title="t", meta={})
    with store.pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
            "VALUES (%s, 0, 'paragraph', %s) RETURNING chunk_id",
            (ref.id, "a passage of prose long enough to summarize"),
        ).fetchone()
        assert row is not None
        cid = int(row[0])
        conn.execute(
            "INSERT INTO chunk_summaries "
            "(chunk_id, summarizer, status, attempts, last_error) "
            "VALUES (%s, %s, %s, %s, %s)",
            (cid, summarizer, status, attempts, last_error),
        )
        conn.commit()
    return int(cid)


def test_sweeper_reopens_transient_failed_llm_summaries(store: Store) -> None:
    """The sweeper re-opens transient ``empty summary`` llm-v1 failures so the
    (now retry-capable) llm_summarize pass re-summarizes them — but leaves
    genuine faults, over-cap rows, ``ok`` rows, and *other* summarizers alone."""
    empty = _seed_failed_summary(store, last_error="empty summary")
    real = _seed_failed_summary(store, last_error="psycopg NUL byte write error")
    over_cap = _seed_failed_summary(
        store, last_error="empty summary", attempts=_REOPEN_MAX_ATTEMPTS
    )
    ok_row = _seed_failed_summary(store, last_error=None, status="ok")
    other = _seed_failed_summary(
        store, last_error="empty summary", summarizer="rake-lemma"
    )
    mine = [empty, real, over_cap, ok_row, other]

    n = _reopen_transient_failed_summaries(store, limit=1000)

    assert n >= 1  # at least my transient llm-v1 empty (shared DB may add more)
    with store.pool.connection() as conn:
        surviving = {
            r[0]
            for r in conn.execute(
                "SELECT chunk_id FROM chunk_summaries WHERE chunk_id = ANY(%s)",
                (mine,),
            ).fetchall()
        }
    assert empty not in surviving  # transient blank → re-opened
    assert real in surviving  # genuine fault → stays terminal
    assert over_cap in surviving  # attempts at cap → not re-opened (no loop)
    assert ok_row in surviving  # ok row is never touched
    assert other in surviving  # a different summarizer is out of scope


# ── dead-node compute-lane reap (gr172886 part-b) ──────────────────────
#
# Distinct from the ssh_node exclusion above: these jobs DO get reaped, but
# only when the target_node's own worker is provably dead (no live executor
# left to race via ``reclaim_stale_running``). Each test uses a uuid-tagged
# host so the shared ``precis_test`` DB's ``worker_logs`` / ``host_heartbeat``
# rows from other tests/passes can't perturb the liveness predicate.


def test_dead_node_orphan_is_reaped_when_target_node_is_dead(
    handler: TodoHandler, store: Store
) -> None:
    """Expired lease + no worker_logs/host_heartbeat evidence the target_node
    is alive → reaped as an infra death (failed, failure_class=infra, tagged
    reaped:dead-node-orphan, bubble fires). A co-existing, unrelated stale
    non-ssh_node job in the same pass is still swept by the generic path —
    the two reaps don't interfere."""
    from uuid import uuid4

    node = f"dead-{uuid4().hex[:8]}"
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=0.1,
        lease_offset_hours=-1.0,  # well past the 300s default grace
        executor="ssh_node",
        job_type="struct_relax",
        params={"target_node": node},
    )
    # An unrelated, ordinary stale job that the generic timeout sweep should
    # still catch in the same pass (no double-handling / no interference).
    other_rid = _id_of(handler.put(text="other parent").body)
    other_job_id = _mint_running_job(store, other_rid, backdate_hours=2.0)

    result = run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:failed" in job_tags
    assert "STATUS:running" not in job_tags
    assert "reaped:dead-node-orphan" in job_tags
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta->>'failure_class' FROM refs WHERE ref_id = %s", (job_id,)
        ).fetchone()
    assert row is not None
    assert row[0] == "infra"
    events = store.events_for(job_id)
    assert any(e.event == "compute-reaped" for e in events)
    # gr210536: reaped:dead-node-orphan is infra-class in INFRA_FAILURE_TAGS,
    # so the bubble gives the parent the bounded retry — no immediate latch.
    parent_tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{job_id}" not in parent_tags

    # The generic sweep still ran and caught the unrelated job.
    other_tags = {str(t) for t in store.tags_for(other_job_id)}
    assert "STATUS:failed" in other_tags
    assert "swept:claim-orphaned" in other_tags
    assert result.ok == 1  # only the generic-path job counts toward BatchResult
    assert result.claimed == 1


def test_dead_node_orphan_not_reaped_when_worker_logged_recently(
    handler: TodoHandler, store: Store
) -> None:
    """The target_node's own worker logged inside DEAD_WORKER_SILENCE_MIN —
    it's alive and owns its own crash recovery, so the reap must abstain."""
    from uuid import uuid4

    node = f"alive-{uuid4().hex[:8]}"
    _insert_worker_process_log(store, node, "precis-worker", age_minutes=1.0)
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=0.1,
        lease_offset_hours=-1.0,
        executor="ssh_node",
        job_type="struct_relax",
        params={"target_node": node},
    )

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in job_tags
    assert "STATUS:failed" not in job_tags
    assert "reaped:dead-node-orphan" not in job_tags


def test_dead_node_orphan_not_reaped_when_lease_still_live(
    handler: TodoHandler, store: Store
) -> None:
    """The lease hasn't expired yet — a live worker could still hold the job
    even if the node currently looks quiet — so the reap must abstain."""
    from uuid import uuid4

    node = f"quiet-{uuid4().hex[:8]}"
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=0.1,
        lease_offset_hours=0.2,  # ~12 min still to run
        executor="ssh_node",
        job_type="struct_relax",
        params={"target_node": node},
    )

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in job_tags
    assert "STATUS:failed" not in job_tags
    assert "reaped:dead-node-orphan" not in job_tags


def test_dead_node_orphan_not_reaped_when_target_node_is_null(
    handler: TodoHandler, store: Store
) -> None:
    """No ``target_node`` pin means no host to prove dead — leave it for the
    executor / the operator, never guess."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=0.1,
        lease_offset_hours=-1.0,
        executor="ssh_node",
        job_type="struct_relax",
        params={},  # no target_node
    )

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in job_tags
    assert "STATUS:failed" not in job_tags
    assert "reaped:dead-node-orphan" not in job_tags


def test_dead_node_orphan_not_reaped_when_host_heartbeat_fresh(
    handler: TodoHandler, store: Store
) -> None:
    """No worker_logs evidence, but a fresh host_heartbeat means the host
    itself is up (some other process is alive) — a wedged single daemon is
    not the same as a dead node, so the reap must abstain."""
    from uuid import uuid4

    node = f"hb-{uuid4().hex[:8]}"
    _upsert_host_heartbeat(store, node, age_minutes=0.5)
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=0.1,
        lease_offset_hours=-1.0,
        executor="ssh_node",
        job_type="struct_relax",
        params={"target_node": node},
    )

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:running" in job_tags
    assert "STATUS:failed" not in job_tags


# ── dead-node QUEUED reap (executor-agnostic, gr292747 follow-through) ──
#
# The queued-side complement: a job pinned to a node that died before any
# claim has ``lease_until IS NULL`` and stays ``STATUS:queued``, so it
# matches neither the generic timeout sweep nor the running-side dead-node
# reap above — and its idem_key blocks re-mints forever. Same uuid-tagged
# host convention as above against shared-DB liveness noise.


def _mint_queued_job(
    store: Store,
    parent_id: int | None,
    *,
    age_seconds: float,
    executor: str = "ssh_node",
    job_type: str = "struct_relax",
    params: dict | None = None,
    idem_key: str | None = None,
    status: str = "queued",
) -> int:
    """Insert a ``kind='job'`` ref, tag STATUS:queued, backdate the ref.

    Unlike :func:`_mint_running_job` the age lives on ``refs.created_at``
    (the queued reap's grace anchor — there is no lease to anchor on), and
    ``meta.lease_until`` is deliberately absent: never claimed.
    ``status='yielded'`` mints a released-slice row instead.
    """
    meta: dict = {"job_type": job_type, "executor": executor}
    if params is not None:
        meta["params"] = params
    if idem_key is not None:
        meta["idem_key"] = idem_key
    job = store.insert_ref(
        kind="job",
        slug=None,
        title=f"{job_type} test job",
        meta=meta,
        parent_id=parent_id,
    )
    store.add_tag(
        job.id,
        Tag.closed("STATUS", status),
        set_by="system",
        replace_prefix=True,
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - %s::interval WHERE ref_id = %s",
            (f"{age_seconds} seconds", job.id),
        )
        conn.commit()
    return int(job.id)


def test_dead_node_queued_pinned_job_is_reaped(
    handler: TodoHandler, store: Store
) -> None:
    """Queued past grace, never claimed, pinned to a provably-dead node →
    reaped as an infra death (failed, failure_class=infra, tagged
    reaped:dead-node-queued, bubble fires). And because that tag is in
    INFRA_FAILURE_TAGS (gr210536), the parent gets the bounded infra retry —
    NOT an immediate ``child-failed:`` latch."""
    from uuid import uuid4

    node = f"dead-{uuid4().hex[:8]}"
    r = handler.put(
        text="parent",
        meta={"executor": "claude_inproc", "job_type": "fix_gripe", "params": {}},
    )
    rid = _id_of(r.body)
    job_id = _mint_queued_job(
        store,
        rid,
        age_seconds=1200,  # well past the 600s default grace
        params={"target_node": node},
    )

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:failed" in job_tags
    assert "STATUS:queued" not in job_tags
    assert "reaped:dead-node-queued" in job_tags
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta->>'failure_class', meta->>'error' FROM refs WHERE ref_id = %s",
            (job_id,),
        ).fetchone()
    assert row is not None
    assert row[0] == "infra"
    # gr522898: the harvested failure detail must not be a bare class —
    # meta.error names the dead-node cause.
    assert row[1] and "dead-node queued" in row[1]
    events = store.events_for(job_id)
    assert any(e.event == "job-reaped" for e in events)
    # Infra-class bubble under the retry cap: parent stays unlatched.
    parent_tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{job_id}" not in parent_tags


def test_dead_node_queued_not_reaped_within_grace(
    handler: TodoHandler, store: Store
) -> None:
    """A freshly-minted pinned job — even against a currently-quiet node —
    is left alone: the grace absorbs a mint that races a node reboot."""
    from uuid import uuid4

    node = f"fresh-{uuid4().hex[:8]}"
    rid = _id_of(handler.put(text="parent").body)
    job_id = _mint_queued_job(store, rid, age_seconds=60, params={"target_node": node})

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:queued" in job_tags
    assert "reaped:dead-node-queued" not in job_tags


def test_dead_node_queued_not_reaped_when_node_alive(
    handler: TodoHandler, store: Store
) -> None:
    """The target node's worker logged recently — it will claim the job
    itself; the reap must abstain."""
    from uuid import uuid4

    node = f"alive-{uuid4().hex[:8]}"
    _insert_worker_process_log(store, node, "precis-worker", age_minutes=1.0)
    rid = _id_of(handler.put(text="parent").body)
    job_id = _mint_queued_job(
        store, rid, age_seconds=1200, params={"target_node": node}
    )

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:queued" in job_tags
    assert "reaped:dead-node-queued" not in job_tags


def test_dead_node_queued_not_reaped_when_heartbeat_fresh(
    handler: TodoHandler, store: Store
) -> None:
    """No worker_logs evidence but the host itself heartbeats — a wedged
    daemon is not a dead node; abstain."""
    from uuid import uuid4

    node = f"hb-{uuid4().hex[:8]}"
    _upsert_host_heartbeat(store, node, age_minutes=0.5)
    rid = _id_of(handler.put(text="parent").body)
    job_id = _mint_queued_job(
        store, rid, age_seconds=1200, params={"target_node": node}
    )

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:queued" in job_tags


def test_dead_node_queued_unpinned_job_left_alone(
    handler: TodoHandler, store: Store
) -> None:
    """No ``target_node`` pin means any live worker can claim it — queued is
    its normal state, not a wedge; the reap (and the generic sweep, which is
    running-only) must both leave it."""
    rid = _id_of(handler.put(text="parent").body)
    job_id = _mint_queued_job(store, rid, age_seconds=7200, params={})

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:queued" in job_tags
    assert "STATUS:failed" not in job_tags


def test_dead_node_queued_grace_env_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env override parses, clamps negatives to 0, and garbage falls back to
    the 600s default."""
    from precis.workers.sweeper import _dead_node_queued_grace_s

    monkeypatch.delenv("PRECIS_DEAD_NODE_QUEUED_GRACE_S", raising=False)
    assert _dead_node_queued_grace_s() == 600
    monkeypatch.setenv("PRECIS_DEAD_NODE_QUEUED_GRACE_S", "120")
    assert _dead_node_queued_grace_s() == 120
    monkeypatch.setenv("PRECIS_DEAD_NODE_QUEUED_GRACE_S", "-5")
    assert _dead_node_queued_grace_s() == 0
    monkeypatch.setenv("PRECIS_DEAD_NODE_QUEUED_GRACE_S", "bogus")
    assert _dead_node_queued_grace_s() == 600


def test_dead_node_queued_transition_lost_race_returns_false(
    handler: TodoHandler, store: Store
) -> None:
    """The locked re-check inside the transition re-verifies the whole
    predicate: if the node came back (fresh heartbeat) between enumerate and
    lock, the transition declines — returns False, job untouched."""
    from uuid import uuid4

    from precis.workers.sweeper import (
        _DeadNodeOrphan,
        _transition_dead_node_queued_to_failed,
    )

    node = f"back-{uuid4().hex[:8]}"
    rid = _id_of(handler.put(text="parent").body)
    job_id = _mint_queued_job(
        store, rid, age_seconds=1200, params={"target_node": node}
    )
    orphan = _DeadNodeOrphan(ref_id=job_id, target_node=node, meta={})
    # Node comes back between enumerate and the locked re-check.
    _upsert_host_heartbeat(store, node, age_minutes=0.5)

    assert _transition_dead_node_queued_to_failed(store, orphan, 600) is False

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:queued" in job_tags
    assert "reaped:dead-node-queued" not in job_tags


def test_dead_node_queued_reap_returns_count_and_meta(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The arm reports exactly how many it reaped, and enumerate carries the
    job's meta through (mutation survivors: the transition's success ``True``,
    both counter increments, and the ``meta or {}`` fallback were previously
    unasserted). The candidate set is pinned via monkeypatch so sibling test
    runs on the shared DB can't skew the count."""
    from uuid import uuid4

    from precis.workers import sweeper
    from precis.workers.sweeper import _enumerate_dead_node_queued

    node = f"dead-{uuid4().hex[:8]}"
    rid = _id_of(handler.put(text="parent").body)
    j1 = _mint_queued_job(store, rid, age_seconds=1200, params={"target_node": node})
    j2 = _mint_queued_job(store, rid, age_seconds=1200, params={"target_node": node})

    ours = [
        c
        for c in _enumerate_dead_node_queued(store, 600, limit=200)
        if c.target_node == node
    ]
    assert {c.ref_id for c in ours} == {j1, j2}
    assert ours[0].meta["params"]["target_node"] == node

    monkeypatch.setattr(sweeper, "_enumerate_dead_node_queued", lambda *a, **k: ours)
    assert sweeper._reap_dead_node_queued(store, limit=200) == 2


def test_dead_node_queued_quest_tick_left_to_loop_arm(
    handler: TodoHandler, store: Store
) -> None:
    """A pinned, never-claimed quest loop matches every other predicate but
    belongs to quest/loop.py's ``_reap_dead_node_pinned_loop`` (cancel +
    re-mint, not failed + bubble) — the idem_key prefix excludes it here."""
    from uuid import uuid4

    node = f"dead-{uuid4().hex[:8]}"
    rid = _id_of(handler.put(text="quest parent").body)
    job_id = _mint_queued_job(
        store,
        rid,
        age_seconds=1200,
        executor="coordinator",
        job_type="quest_tick",
        params={"target_node": node},
        idem_key="quest_tick:424242",
    )

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:queued" in job_tags
    assert "reaped:dead-node-queued" not in job_tags


# ── unpark phase (parked-leaf-recovery, docs/backlog/
#    parked-leaf-recovery.md) ─────────────────────────────────────────


def _park_leaf(
    store: Store,
    rid: int,
    *,
    job_id: int,
    parked_hours_ago: float | None = None,
    unpark_attempts: int | None = None,
    also_halt_tag: bool = False,
) -> None:
    """Latch ``child-failed:<job_id>`` on ``rid`` (mirrors what
    ``bubble_job_failure`` itself writes) and optionally seed
    ``meta.last_parked_at`` / ``meta.unpark_attempts`` directly.

    The unpark phase measures cool-down against ``meta.last_parked_at``
    (initialized to ``now()`` the first time the phase sees a leaf without
    one — see the sweeper module docstring), not the tag's own
    ``created_at`` — so a test wanting "already parked N hours" seeds it
    explicitly, exactly like a park that predates this feature's deploy
    looks after its first sweep pass.
    """
    store.add_tag(rid, Tag.open(f"child-failed:{job_id}"), set_by="system")
    if also_halt_tag:
        store.add_tag(rid, Tag.open("halt:orphan-retry-cap"), set_by="system")
    if parked_hours_ago is None and unpark_attempts is None:
        return
    with store.pool.connection() as conn:
        if parked_hours_ago is not None:
            conn.execute(
                "UPDATE refs SET meta = meta || jsonb_build_object("
                "  'last_parked_at', now() - %s::interval"
                ") WHERE ref_id = %s",
                (f"{parked_hours_ago} hours", rid),
            )
        if unpark_attempts is not None:
            conn.execute(
                "UPDATE refs SET meta = meta || jsonb_build_object("
                "  'unpark_attempts', %s::int"
                ") WHERE ref_id = %s",
                (unpark_attempts, rid),
            )
        conn.commit()


def _unpark_attempts_of(store: Store, rid: int) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT COALESCE((meta->>'unpark_attempts')::int, 0) "
            "FROM refs WHERE ref_id = %s",
            (rid,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_unpark_leaves_a_freshly_parked_leaf_alone(
    handler: TodoHandler, store: Store
) -> None:
    """A leaf the phase sees parked for the FIRST time initializes
    ``meta.last_parked_at`` to ``now()`` — the cool-down hasn't elapsed yet,
    so this pass must not touch its tags or bump the counter."""
    r = handler.put(text="freshly parked")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=999)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed:999" in tags
    assert "child-failed-final" not in tags
    assert _unpark_attempts_of(store, rid) == 0


def test_unpark_after_cooldown_clears_tags_and_bumps_attempts(
    handler: TodoHandler, store: Store
) -> None:
    """Acceptance: a todo parked >12h with ``unpark_attempts=0`` gets its
    ``child-failed:*`` tags removed by one sweeper run and
    ``unpark_attempts=1``."""
    r = handler.put(text="cooled down")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=999, parked_hours_ago=13)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed:999" not in tags
    assert _unpark_attempts_of(store, rid) == 1


def test_unpark_cooldown_escalates_with_attempts(
    handler: TodoHandler, store: Store
) -> None:
    """Acceptance: cool-down is enforced — a 13h-parked todo with
    ``unpark_attempts=1`` is NOT unparked before 24h (12h · 2¹)."""
    r = handler.put(text="escalated cooldown, not yet")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=999, parked_hours_ago=13, unpark_attempts=1)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed:999" in tags  # not unparked — still cooling down
    assert _unpark_attempts_of(store, rid) == 1


def test_unpark_cooldown_fires_once_the_escalated_window_elapses(
    handler: TodoHandler, store: Store
) -> None:
    """The positive case of the escalation test above: past 24h at
    ``unpark_attempts=1``, the leaf DOES unpark and the counter bumps to 2."""
    r = handler.put(text="escalated cooldown, elapsed")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=999, parked_hours_ago=25, unpark_attempts=1)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed:999" not in tags
    assert _unpark_attempts_of(store, rid) == 2


def test_unpark_removes_halt_orphan_retry_cap_tag_too(
    handler: TodoHandler, store: Store
) -> None:
    """A successful unpark also clears ``halt:orphan-retry-cap`` (the
    infra-retry-cap latch) if present — same rearm as a human unpark."""
    r = handler.put(text="also halted")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=999, parked_hours_ago=13, also_halt_tag=True)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed:999" not in tags
    assert "halt:orphan-retry-cap" not in tags


def test_unpark_at_cap_latches_child_failed_final_and_stops(
    handler: TodoHandler, store: Store
) -> None:
    """Acceptance: a todo at ``unpark_attempts=3`` (== UNPARK_CAP) gets
    ``child-failed-final`` and is never touched again — its
    ``child-failed:*`` tags are left alone (not removed) and the attempts
    counter does not advance past the cap, even across repeated sweeps."""
    r = handler.put(text="exhausted")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=999, parked_hours_ago=100, unpark_attempts=UNPARK_CAP)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed-final" in tags
    assert "child-failed:999" in tags  # left alone, not removed
    assert _unpark_attempts_of(store, rid) == UNPARK_CAP

    # A second pass must be a complete no-op — the candidate query excludes
    # any leaf already carrying child-failed-final.
    run_sweeper_pass(store, limit=10)
    tags_again = {str(t) for t in store.tags_for(rid)}
    assert tags_again == tags
    assert _unpark_attempts_of(store, rid) == UNPARK_CAP


def test_unpark_skips_a_leaf_with_terminal_status(
    handler: TodoHandler, store: Store
) -> None:
    """A leaf whose STATUS is already terminal (``done``) is not a
    candidate at all — mirrors ``nursery._detect_child_failed_parked``'s
    own exclusion set."""
    r = handler.put(text="already done")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=999, parked_hours_ago=13)
    store.add_tag(
        rid, Tag.closed("STATUS", "done"), set_by="system", replace_prefix=True
    )

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed:999" in tags  # untouched
    assert _unpark_attempts_of(store, rid) == 0


# ── transient retry_after short-circuit (retryable child-failed,
#    docs/backlog/todo-parked-transient-failures.md) ─────────────────


def _insert_failed_job(store: Store, *, retry_after_hours: float | None) -> int:
    """A ``kind='job'`` ref, optionally stamped ``meta.retry_after`` at
    now + the given (possibly negative) offset — the shape
    ``record_failure``'s transient classifier leaves behind."""
    job = store.insert_ref(kind="job", slug=None, title="failed child", meta={})
    if retry_after_hours is not None:
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET meta = meta || jsonb_build_object("
                "  'retry_after', to_char(now() + %s::interval, "
                "                         'YYYY-MM-DD\"T\"HH24:MI:SSOF')"
                ") WHERE ref_id = %s",
                (f"{retry_after_hours} hours", job.id),
            )
            conn.commit()
    return job.id


def test_unpark_transient_retry_after_short_circuits_cooldown(
    handler: TodoHandler, store: Store
) -> None:
    """A leaf parked moments ago by a job whose ``retry_after`` has
    already passed unparks on the very next sweep — the transient stamp
    replaces the 12h base cool-down. Attempts still bump (the cap still
    escalates a hard-down cause)."""
    r = handler.put(text="rate-limited child")
    rid = _id_of(r.body)
    job_id = _insert_failed_job(store, retry_after_hours=-0.1)
    _park_leaf(store, rid, job_id=job_id)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{job_id}" not in tags
    assert _unpark_attempts_of(store, rid) == 1


def test_unpark_transient_retry_after_in_future_blocks_past_cooldown(
    handler: TodoHandler, store: Store
) -> None:
    """The stamp binds in both directions: a still-ahead ``retry_after``
    holds the park even after the exponential window would have elapsed."""
    r = handler.put(text="spend-limited child, window not over")
    rid = _id_of(r.body)
    job_id = _insert_failed_job(store, retry_after_hours=2.0)
    _park_leaf(store, rid, job_id=job_id, parked_hours_ago=13)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{job_id}" in tags
    assert _unpark_attempts_of(store, rid) == 0


def test_unpark_mixed_transient_and_content_park_uses_cooldown(
    handler: TodoHandler, store: Store
) -> None:
    """One non-transient failure in the parking set (here: a tag whose job
    carries no ``retry_after``) means a decision is still owed — the
    exponential cool-down governs, so a fresh park stays latched even
    though the transient sibling's ``retry_after`` has passed."""
    r = handler.put(text="one transient, one real failure")
    rid = _id_of(r.body)
    transient_job = _insert_failed_job(store, retry_after_hours=-0.1)
    content_job = _insert_failed_job(store, retry_after_hours=None)
    _park_leaf(store, rid, job_id=transient_job)
    store.add_tag(rid, Tag.open(f"child-failed:{content_job}"), set_by="system")

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert f"child-failed:{transient_job}" in tags
    assert f"child-failed:{content_job}" in tags
    assert _unpark_attempts_of(store, rid) == 0


# ── deterministic geometry failure goes straight to final (gr496915) ──


def _insert_job_with_class(
    store: Store, failure_class: str | None, *, engine_token: str | None = None
) -> int:
    meta: dict = {}
    if engine_token is not None:
        meta["params"] = {"engine_token": engine_token}
    job = store.insert_ref(kind="job", slug=None, title="failed seed", meta=meta)
    if failure_class is not None:
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET meta = meta || jsonb_build_object("
                "  'failure_class', %s::text, 'error', 'placement rejected'"
                ") WHERE ref_id = %s",
                (failure_class, job.id),
            )
            conn.commit()
    return job.id


def test_unpark_invalid_geometry_latches_final_without_retry(
    handler: TodoHandler, store: Store
) -> None:
    """A park whose every job failed candidate-geometry validation cannot
    change on retry: the next sweep latches ``child-failed-final`` and
    records the error, with no unpark and no attempt bump."""
    r = handler.put(text="bad candidate geometry")
    rid = _id_of(r.body)
    job_id = _insert_job_with_class(store, "invalid-geometry")
    _park_leaf(store, rid, job_id=job_id)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed-final" in tags
    assert f"child-failed:{job_id}" in tags
    assert _unpark_attempts_of(store, rid) == 0
    final = [e for e in store.events_for(rid) if e.event == "unpark-final"]
    assert final and final[0].payload["error"] == "placement rejected"


def test_unpark_other_failure_class_keeps_cooldown_retry(
    handler: TodoHandler, store: Store
) -> None:
    """Only the geometry class short-circuits: any other failure (here a
    non-convergence) or a mixed set keeps the 12 h cool-down retry."""
    r = handler.put(text="geometry plus a transient sibling")
    rid = _id_of(r.body)
    geometry_job = _insert_job_with_class(store, "invalid-geometry")
    other_job = _insert_job_with_class(store, "non-convergence")
    _park_leaf(store, rid, job_id=geometry_job)
    store.add_tag(rid, Tag.open(f"child-failed:{other_job}"), set_by="system")

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed-final" not in tags
    assert f"child-failed:{other_job}" in tags
    assert _unpark_attempts_of(store, rid) == 0


# ── engine-changed re-arm of the deterministic latch (gr498683) ───────


def _latched_leaf_meta(store: Store, rid: int) -> dict:
    with store.pool.connection() as conn:
        row = conn.execute("SELECT meta FROM refs WHERE ref_id = %s", (rid,)).fetchone()
    assert row is not None
    return dict(row[0] or {})


def _latch_final(store: Store, rid: int, *, engine_version: str | None) -> None:
    """Mirror the deterministic latch's terminal state: the
    ``child-failed-final`` tag plus (post-gr498683) the recorded engine
    rev on ``meta.parked_engine_version``. ``None`` models a leaf latched
    before the stamp existed."""
    store.add_tag(rid, Tag.open("child-failed-final"), set_by="system")
    if engine_version is not None:
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET meta = meta || jsonb_build_object("
                "  'parked_engine_version', %s::text"
                ") WHERE ref_id = %s",
                (engine_version, rid),
            )
            conn.commit()


def test_deterministic_latch_records_engine_version(
    handler: TodoHandler, store: Store
) -> None:
    """The latch stamps the parking jobs' mint token — the engine rev that
    PRODUCED the failure — onto ``meta.parked_engine_version`` so the
    engine-changed re-arm can compare it later."""
    r = handler.put(text="geometry failure under engine A")
    rid = _id_of(r.body)
    job_id = _insert_job_with_class(store, "invalid-geometry", engine_token="0.31.0")
    _park_leaf(store, rid, job_id=job_id)

    run_sweeper_pass(store, limit=10)

    assert _latched_leaf_meta(store, rid)["parked_engine_version"] == "0.31.0"
    final = [e for e in store.events_for(rid) if e.event == "unpark-final"]
    assert final and final[0].payload["engine_version"] == "0.31.0"


def test_deterministic_latch_falls_back_to_current_token(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parking job minted before the ``engine_token`` stamp carries none
    — the latch records the CURRENT pin/rev instead of nothing."""
    monkeypatch.setenv("PRECIS_AUTOCATPATH_VERSION", "0.30.0")
    r = handler.put(text="geometry failure, pre-stamp job")
    rid = _id_of(r.body)
    job_id = _insert_job_with_class(store, "invalid-geometry")
    _park_leaf(store, rid, job_id=job_id)

    run_sweeper_pass(store, limit=10)

    assert _latched_leaf_meta(store, rid)["parked_engine_version"] == "0.30.0"


def test_engine_mismatch_rearms_latched_leaf(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr498683's release condition: a deterministic latch under an OLD
    engine unparks by itself once the deployed rev differs — final tag,
    ``child-failed:*`` bubble and retry bookkeeping all cleared."""
    monkeypatch.setenv("PRECIS_AUTOCATPATH_VERSION", "0.31.1")
    r = handler.put(text="latched under 0.31.0, engine now 0.31.1")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=777, unpark_attempts=3)
    _latch_final(store, rid, engine_version="0.31.0")

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed-final" not in tags
    assert "child-failed:777" not in tags
    meta = _latched_leaf_meta(store, rid)
    assert "parked_engine_version" not in meta
    assert "unpark_attempts" not in meta
    assert "last_parked_at" not in meta
    events = [e for e in store.events_for(rid) if e.event == "unparked"]
    assert events
    payload = events[0].payload
    assert payload["via"] == "engine-changed"
    assert payload["engine_version"] == "0.31.0"
    assert payload["new_engine_version"] == "0.31.1"


def test_same_engine_rev_keeps_latch(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same rev on both sides is no signal: the leaf stays latched and its
    ``child-failed:*`` bubble untouched."""
    monkeypatch.setenv("PRECIS_AUTOCATPATH_VERSION", "0.31.0")
    r = handler.put(text="latched under the same engine")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=888)
    _latch_final(store, rid, engine_version="0.31.0")

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed-final" in tags
    assert "child-failed:888" in tags


def test_unstamped_latch_stays_final(
    handler: TodoHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leaf latched before ``parked_engine_version`` existed has nothing
    to compare — it keeps the human-only latch even when the engine
    moves."""
    monkeypatch.setenv("PRECIS_AUTOCATPATH_VERSION", "0.31.1")
    r = handler.put(text="legacy latch, no engine stamp")
    rid = _id_of(r.body)
    _park_leaf(store, rid, job_id=999)
    _latch_final(store, rid, engine_version=None)

    run_sweeper_pass(store, limit=10)

    tags = {str(t) for t in store.tags_for(rid)}
    assert "child-failed-final" in tags
    assert "child-failed:999" in tags


def test_job_inproc_running_job_is_reclaimed_by_its_lane_not_swept(
    handler: TodoHandler, store: Store
) -> None:
    """gr506045: ``job_inproc`` opts into ``reclaim_stale_running`` but was
    missing from the sweeper's lease-owner exclusion — the generic sweep
    could race its own reclaim of the same row (two owners). Now excluded:
    the sweeper leaves the row, the lane's own claim reclaims it, and the
    sweeper still leaves it after — one owner per reclaim."""
    from precis.workers.executors._common import claim_executor_jobs

    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(
        store,
        rid,
        backdate_hours=2.0,
        lease_offset_hours=-0.5,
        executor="job_inproc",
        job_type="embed_batch",
    )

    # Sweeper must not own it.
    result = run_sweeper_pass(store, limit=10)
    assert result.claimed == 0

    # The lane's own claim path does (expiry arm — stale running row).
    with store.pool.connection() as conn:
        rows = claim_executor_jobs(
            conn,
            executor="job_inproc",
            limit=1,
            reclaim_stale_running=True,
        )
        conn.commit()
    assert [row[0] for row in rows] == [job_id]

    # Sweeper still leaves it alone after the reclaim.
    result = run_sweeper_pass(store, limit=10)
    assert result.claimed == 0
    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:failed" not in job_tags


def test_overqueued_reap_skips_ttl_exempt_job_types(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr506771 + gr508975: a queued job still ``STATUS:queued`` past its
    job_type's queue_ttl_s is cancelled, not failed — with the reason on
    the row — but a ``queue_ttl_exempt`` type is never reaped
    (Reto 2026-10-23, gr508975 option (a)): it scans live graph state at
    claim time, so a long wait leaves no stale input, and
    ``dedupe_pending`` already bounds the backlog to one. A fresh
    queued job is untouched either way."""
    import dataclasses

    from precis.workers import job_types
    from precis.workers.sweeper import _reap_overqueued

    # No built-in type declares queue_ttl_s after gr508975 made
    # graph_garden exempt; arm one on a real non-exempt type so the
    # TTL arm stays covered.
    spec = job_types.get_job_type("embed_batch")
    assert spec is not None
    monkeypatch.setitem(
        job_types._REGISTRY,
        "embed_batch",
        dataclasses.replace(spec, queue_ttl_s=4 * 3600),
    )

    def _queued(job_type: str, status_age_h: float) -> int:
        ref = store.insert_ref(
            kind="job",
            slug=None,
            title="queued job",
            meta={"executor": "job_inproc", "job_type": job_type, "params": {}},
        )
        store.add_tag(ref.id, Tag.closed("STATUS", "queued"), set_by="system")
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE ref_tags SET created_at = now() - %s::interval "
                "WHERE ref_id = %s AND tag_id IN ("
                "  SELECT tag_id FROM tags WHERE namespace='STATUS' AND value='queued')",
                (f"{status_age_h} hours", int(ref.id)),
            )
            conn.commit()
        return int(ref.id)

    garden_stale = _queued("graph_garden", 9.4)
    stale = _queued("embed_batch", 9.4)
    fresh = _queued("embed_batch", 0.5)

    n = _reap_overqueued(store, limit=10)

    assert n == 1
    assert "STATUS:queued" in {str(t) for t in store.tags_for(garden_stale)}
    assert "STATUS:cancelled" in {str(t) for t in store.tags_for(stale)}
    assert "STATUS:queued" in {str(t) for t in store.tags_for(fresh)}
    meta = _query(store, "SELECT meta FROM refs WHERE ref_id = %s", (stale,))[0][0]
    assert "queue_ttl_s" in meta["error"]


def test_swept_job_records_the_reason_on_the_record(
    handler: TodoHandler, store: Store
) -> None:
    """gr508162: a claim-orphaned terminalization says WHY where a
    reader of the job record looks — ``meta.error`` plus a
    ``job_event`` chunk — not only in the events log. jo504632 failed
    with 50 identical "re-queued (at_time)" lines and no exit reason."""
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_running_job(store, rid, backdate_hours=2.0)

    result = run_sweeper_pass(store, limit=10)

    assert result.ok == 1
    meta = _query(store, "SELECT meta FROM refs WHERE ref_id = %s", (job_id,))[0][0]
    assert "claim-orphaned" in meta["error"]
    chunks = _query(
        store,
        "SELECT chunk_kind, text FROM chunks WHERE ref_id = %s",
        (job_id,),
    )
    assert any(
        kind == "job_event" and "claim-orphaned" in text for kind, text in chunks
    )


def test_dead_node_queued_reaps_yielded_pinned_job(
    handler: TodoHandler, store: Store
) -> None:
    """relax-slices: a yielded job pinned to a provably-dead node reaps
    exactly like a queued one — claimable but unclaimable-forever (its
    checkpoint file is on the dead node too, so no resume can work
    anywhere else)."""
    from uuid import uuid4

    node = f"dead-{uuid4().hex[:8]}"
    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job_id = _mint_queued_job(
        store,
        rid,
        age_seconds=1200,
        params={"target_node": node},
        status="yielded",
    )

    run_sweeper_pass(store, limit=10)

    job_tags = {str(t) for t in store.tags_for(job_id)}
    assert "STATUS:failed" in job_tags
    assert "STATUS:yielded" not in job_tags
    assert "reaped:dead-node-queued" in job_tags
    meta = _query(store, "SELECT meta FROM refs WHERE ref_id = %s", (job_id,))[0][0]
    assert meta["failure_class"] == "infra"


def test_overqueued_yielded_counts_fresh_stamp(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """relax-slices pin: a yielded row IS in the overqueued candidate
    set (it is a claimable queue member), but the TTL clock is the
    yield's fresh tag stamp — a long-lived job re-queued seconds ago
    is never reaped as overqueued; a yielded tag left unclaimed past
    the type's queue_ttl_s reaps like any stale queued row."""
    import dataclasses

    from precis.workers import job_types
    from precis.workers.sweeper import _reap_overqueued

    spec = job_types.get_job_type("embed_batch")
    assert spec is not None
    monkeypatch.setitem(
        job_types._REGISTRY,
        "embed_batch",
        dataclasses.replace(spec, queue_ttl_s=4 * 3600),
    )

    def _yielded(status_age_h: float) -> int:
        ref = store.insert_ref(
            kind="job",
            slug=None,
            title="yielded job",
            meta={
                "executor": "job_inproc",
                "job_type": "embed_batch",
                "params": {},
            },
        )
        store.add_tag(ref.id, Tag.closed("STATUS", "yielded"), set_by="system")
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE ref_tags SET created_at = now() - %s::interval "
                "WHERE ref_id = %s AND tag_id IN ("
                "  SELECT tag_id FROM tags WHERE namespace='STATUS' AND value='yielded')",
                (f"{status_age_h} hours", int(ref.id)),
            )
            conn.commit()
        return int(ref.id)

    fresh_yielded = _yielded(0.5)
    stale_yielded = _yielded(9.4)

    n = _reap_overqueued(store, limit=10)

    assert n == 1
    assert "STATUS:yielded" in {str(t) for t in store.tags_for(fresh_yielded)}
    assert "STATUS:cancelled" in {str(t) for t in store.tags_for(stale_yielded)}

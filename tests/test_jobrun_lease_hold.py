"""job/0011: the lease record, the owner hold and the result-apply columns.

Scratch-database tests drive the SQL through the jobrun wrappers; the last
tests apply the module on the store's copied-layout clone and hold real core
todos and gripes there.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content, Holder

from precis import jobapi
from precis import jobrun as api
from precis.jobrun import lease, owner_hold
from precis.testing import jobrun as _fixtures
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.testing.jobrun import job_store_connection as job_store_connection
from precis.testing.jobrun import seed_actor

job_database = _fixtures.job_database
job_connection = _fixtures.job_connection

HOLDER = Holder("maple", "worker", "first")
LEASE = timedelta(minutes=5)
EXPIRED = timedelta(seconds=-1)
WAIT = "waiting-for:ci-rerun"
FUTURE = datetime(2099, 1, 1, tzinfo=UTC)
WAITING = (
    "waiting_children",
    "waiting_time",
    "waiting_ask_user",
    "waiting_manual_kick",
    "parked",
)


def _owner(connection: psycopg.Connection[Any]) -> int:
    """A core record standing in for a todo or gripe: a job thing.

    Its own run is closed, so only the runs a test puts under it are live.
    """
    number, _ = api.put(connection, "owner", "none", "writer", thing=True)
    assert api.close(connection, number, "succeeded")
    run = api.get(connection, number)
    assert run is not None and run.record is not None
    return run.record


def _put(connection: psycopg.Connection[Any], **kwargs: Any) -> int:
    number, created = api.put(connection, "example", "lane", "writer", **kwargs)
    assert created
    return number


def _claimable(connection: psycopg.Connection[Any], number: int) -> dict[str, bool]:
    """What each claim door says about one run, without keeping a take."""
    seen = {
        "candidates": number
        in {r.id for r in api.candidates(connection, "lane", "h", 50)},
        "lock": [r.id for r in api.lock(connection, [number], "lane", "h", 1)]
        == [number],
    }
    with connection.transaction(force_rollback=True):
        seen["take"] = api.take(connection, number, HOLDER, LEASE) is not None
    return seen


ALL = {"candidates": True, "lock": True, "take": True}
NONE = {"candidates": False, "lock": False, "take": False}


# -- schema ----------------------------------------------------------------


def test_the_migration_adds_the_tables_the_apply_columns_and_a_partial_index(
    job_connection: psycopg.Connection[Any],
) -> None:
    tables = job_connection.execute(
        "SELECT c.relname FROM pg_catalog.pg_class AS c "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'job' AND c.relkind = 'r' AND c.relname IN ('lease', 'owner_hold')"
    ).fetchall()
    assert {row[0] for row in tables} == {"lease", "owner_hold"}
    run = api.get(job_connection, _put(job_connection))
    assert run is not None
    assert (run.apply, run.apply_why, run.applied_at) == (None, None, None)
    index = job_connection.execute(
        "SELECT pg_catalog.pg_get_indexdef('job.run_apply_pending'::pg_catalog.regclass)"
    ).fetchone()
    assert index is not None and "WHERE (apply = 'pending'::text)" in index[0]
    with (
        pytest.raises(psycopg.errors.CheckViolation),
        job_connection.transaction(),
    ):
        job_connection.execute(
            "UPDATE job.run SET apply = 'eaten' WHERE id = %s", (run.id,)
        )


def test_the_tables_start_empty_and_every_claim_door_is_unchanged(
    job_connection: psycopg.Connection[Any],
) -> None:
    assert job_connection.execute("SELECT count(*) FROM job.lease").fetchone() == (0,)
    assert job_connection.execute("SELECT count(*) FROM job.owner_hold").fetchone() == (
        0,
    )
    owner = _owner(job_connection)
    assert _claimable(job_connection, _put(job_connection, parent=owner)) == ALL


# -- the owner hold at claim -------------------------------------------------


def test_a_run_under_a_held_parent_is_not_taken_by_any_door(
    job_connection: psycopg.Connection[Any],
) -> None:
    owner = _owner(job_connection)
    queued = _put(job_connection, parent=owner)
    free = _put(job_connection, parent=_owner(job_connection))
    assert owner_hold.hold(job_connection, [owner], "blocked-by td1", "writer") == 1
    minted_after = _put(job_connection, parent=owner)
    assert _claimable(job_connection, queued) == NONE
    assert _claimable(job_connection, minted_after) == NONE
    assert _claimable(job_connection, free) == ALL
    assert owner_hold.release(job_connection, [owner]) == 1
    assert _claimable(job_connection, queued) == ALL
    assert _claimable(job_connection, minted_after) == ALL


def test_a_hold_on_the_runs_own_record_holds_it_even_with_a_served_wait(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = api.put(
        job_connection,
        "example",
        "lane",
        "writer",
        thing=True,
        data={"serves_parent_wait": WAIT},
    )
    run = api.get(job_connection, number)
    assert run is not None and run.record is not None
    owner_hold.hold(job_connection, [run.record], "paused", "writer", wait=WAIT)
    assert _claimable(job_connection, number) == NONE


def test_a_served_wait_run_is_taken_under_its_parents_wait_hold(
    job_connection: psycopg.Connection[Any],
) -> None:
    owner = _owner(job_connection)
    served = _put(job_connection, parent=owner, data={"serves_parent_wait": WAIT})
    other_wait = _put(
        job_connection, parent=owner, data={"serves_parent_wait": "waiting-for:x"}
    )
    plain = _put(job_connection, parent=owner)
    owner_hold.hold(job_connection, [owner], WAIT, "writer", wait=WAIT)
    assert _claimable(job_connection, served) == ALL
    assert _claimable(job_connection, other_wait) == NONE
    assert _claimable(job_connection, plain) == NONE


def test_a_parent_hold_without_a_wait_holds_a_served_wait_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    owner = _owner(job_connection)
    served = _put(job_connection, parent=owner, data={"serves_parent_wait": WAIT})
    owner_hold.hold(job_connection, [owner], "halt", "writer")
    assert _claimable(job_connection, served) == NONE


def test_a_hold_keeps_a_dead_running_run_without_a_handle_from_being_reclaimed(
    job_connection: psycopg.Connection[Any],
) -> None:
    """With no open handle a reclaim would run the work again from the start."""
    owner = _owner(job_connection)
    number = _put(job_connection, parent=owner)
    assert api.take(job_connection, number, HOLDER, EXPIRED) is not None
    assert _claimable(job_connection, number) == ALL
    owner_hold.hold(job_connection, [owner], "paused", "writer")
    assert _claimable(job_connection, number) == NONE
    assert owner_hold.held(job_connection, [number]) == {number}


@pytest.mark.parametrize("on", ["parent", "record"])
def test_a_held_running_run_with_an_open_handle_is_taken_to_watch_it(
    job_connection: psycopg.Connection[Any], on: str
) -> None:
    """Taking it resumes watching the existing process; it starts no work."""
    owner = _owner(job_connection)
    number, _ = api.put(
        job_connection, "example", "lane", "writer", parent=owner, thing=True
    )
    assert api.take(job_connection, number, HOLDER, LEASE) is not None
    assert api.handle_set(job_connection, number, HOLDER, {"pid": 7})
    _fixtures.seed_run_fields(
        job_connection, number, lease_until=datetime(2000, 1, 1, tzinfo=UTC)
    )
    assert not api.handle_set(job_connection, number, HOLDER, {"pid": 8})
    run = api.get(job_connection, number)
    assert run is not None and run.record is not None
    owner_hold.hold(
        job_connection, [owner if on == "parent" else run.record], "paused", "writer"
    )
    assert _claimable(job_connection, number) == ALL
    # The taker is told the owner is held, so it stays watch-only.
    assert owner_hold.held(job_connection, [number]) == {number}
    assert api.handle_close(job_connection, number)
    assert _claimable(job_connection, number) == NONE


def test_a_hold_does_not_interrupt_a_running_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    owner = _owner(job_connection)
    number = _put(job_connection, parent=owner)
    assert api.take(job_connection, number, HOLDER, LEASE) is not None
    owner_hold.hold(job_connection, [owner], "blocked", "writer")
    assert api.renew(job_connection, number, HOLDER, LEASE)
    assert api.finish(job_connection, number, HOLDER, "succeeded")


def test_a_held_waiting_run_wakes_into_the_queue_but_stays_unclaimed(
    job_connection: psycopg.Connection[Any],
) -> None:
    owner = _owner(job_connection)
    number = _put(job_connection, parent=owner)
    assert api.take(job_connection, number, HOLDER, LEASE) is not None
    assert api.wait(job_connection, number, HOLDER, "parked")
    owner_hold.hold(job_connection, [owner], "paused", "writer")
    assert api.wake(job_connection, number)
    assert _claimable(job_connection, number) == NONE
    owner_hold.release(job_connection, [owner])
    assert _claimable(job_connection, number) == ALL


# -- hold, release, cancel ---------------------------------------------------


def test_holding_again_replaces_the_reason_and_keeps_the_first_hold_time(
    job_connection: psycopg.Connection[Any],
) -> None:
    first, second = _owner(job_connection), _owner(job_connection)
    assert owner_hold.hold(job_connection, [first, first, second], "a", "writer") == 2
    job_connection.execute(
        "UPDATE job.owner_hold SET at = at - interval '1 day' WHERE owner = %s",
        (first,),
    )
    before = owner_hold.holds(job_connection, [first])[first]
    assert owner_hold.hold(job_connection, [first], "a", "writer") == 0
    assert owner_hold.hold(job_connection, [first], "b", "editor", wait=WAIT) == 1
    after = owner_hold.holds(job_connection, [first, second])
    assert (after[first].reason, after[first].wait) == ("b", WAIT)
    assert after[first].at == before.at
    assert after[first].created_by == "editor"
    assert set(after) == {first, second}
    assert owner_hold.release(job_connection, [first, second, first]) == 2
    assert owner_hold.release(job_connection, [first]) == 0
    assert owner_hold.holds(job_connection, [first, second]) == {}


@pytest.mark.parametrize(
    "reason, actor, wait, message",
    [
        ("", "writer", None, "nonempty hold reason"),
        ("r", "writer", "", "nonempty wait or none"),
        ("r", "nobody", None, "Register the actor"),
    ],
)
def test_hold_refuses_bad_arguments(
    job_connection: psycopg.Connection[Any],
    reason: str,
    actor: str,
    wait: str | None,
    message: str,
) -> None:
    owner = _owner(job_connection)
    with pytest.raises(psycopg.Error, match=message), job_connection.transaction():
        owner_hold.hold(job_connection, [owner], reason, actor, wait=wait)


@pytest.mark.parametrize("state", ["queued", "yielded", *WAITING])
def test_cancel_queued_closes_unheld_runs_of_the_owner_by_parent_or_record(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    owner = _owner(job_connection)
    number = _put(job_connection, parent=owner)
    if state != "queued":
        assert api.take(job_connection, number, HOLDER, LEASE) is not None
        if state == "yielded":
            assert api.yield_run(job_connection, number, HOLDER)
        else:
            assert api.wait(job_connection, number, HOLDER, state)
    own, _ = api.put(job_connection, "example", "lane", "writer", thing=True)
    own_record = api.get(job_connection, own)
    assert own_record is not None and own_record.record is not None
    running = _put(job_connection, parent=owner)
    assert api.take(job_connection, running, HOLDER, LEASE) is not None
    elsewhere = _put(job_connection, parent=_owner(job_connection))
    cancelled = owner_hold.cancel_queued(
        job_connection, [owner, own_record.record], "closed: won't-do"
    )
    assert cancelled == sorted([number, own])
    for run_id in cancelled:
        run = api.get(job_connection, run_id)
        assert run is not None
        assert (run.state, run.error) == ("cancelled", "closed: won't-do")
        assert run.finished_at is not None
    for run_id, state_now in ((running, "running"), (elsewhere, "queued")):
        run = api.get(job_connection, run_id)
        assert run is not None and run.state == state_now
    assert owner_hold.cancel_queued(job_connection, [owner], "again") == []


# -- the lease record ----------------------------------------------------------


def _until(connection: psycopg.Connection[Any], hours: int = 4) -> datetime:
    row = connection.execute(
        "SELECT pg_catalog.statement_timestamp() + %s * interval '1 hour'", (hours,)
    ).fetchone()
    assert row is not None
    return row[0]


def test_a_session_lease_is_taken_renewed_refused_and_forced(
    job_connection: psycopg.Connection[Any],
) -> None:
    record = _owner(job_connection)
    first = lease.take(
        job_connection,
        record,
        "session",
        "lane-a",
        "writer",
        until=_until(job_connection),
    )
    assert first.ok and first.lease.holder == "lane-a" and first.lease.run is None
    renewed = lease.take(
        job_connection, record, "session", "lane-a", "writer", until=FUTURE
    )
    assert renewed.ok and renewed.lease.until == FUTURE
    assert renewed.lease.taken_at == first.lease.taken_at
    refused = lease.take(
        job_connection, record, "session", "lane-b", "writer", until=FUTURE
    )
    assert not refused.ok and refused.lease == renewed.lease
    refused = lease.take(
        job_connection, record, "person", "lane-a", "writer", until=FUTURE
    )
    assert not refused.ok and refused.lease.kind == "session"
    forced = lease.take(
        job_connection,
        record,
        "person",
        "reto",
        "editor",
        until=FUTURE,
        force=True,
        why="mine",
    )
    assert forced.ok and (forced.lease.kind, forced.lease.holder) == ("person", "reto")
    assert forced.lease.why == "mine" and forced.lease.created_by == "editor"
    assert lease.live(job_connection, [record]) == {record: forced.lease}


def test_an_expired_session_lease_is_not_live_and_is_taken_over(
    job_connection: psycopg.Connection[Any],
) -> None:
    record = _owner(job_connection)
    lease.take(job_connection, record, "session", "lane-a", "writer", until=FUTURE)
    job_connection.execute(
        "UPDATE job.lease SET until = pg_catalog.statement_timestamp() - interval '1 s'"
    )
    assert lease.live(job_connection, [record]) == {}
    taken = lease.take(
        job_connection, record, "session", "lane-b", "writer", until=FUTURE
    )
    assert taken.ok and taken.lease.holder == "lane-b"


def test_a_run_lease_lives_with_its_run_and_its_unapplied_result(
    job_connection: psycopg.Connection[Any],
) -> None:
    record = _owner(job_connection)
    number = _put(job_connection, parent=record)
    taken = lease.take(job_connection, record, "run", "lane-a", "writer", run=number)
    assert taken.ok and taken.lease.until is None
    assert (
        lease.take(job_connection, record, "session", "x", "writer", until=FUTURE).ok
        is False
    )
    assert api.take(job_connection, number, HOLDER, LEASE) is not None
    assert set(lease.live(job_connection, [record])) == {record}
    assert api.finish(job_connection, number, HOLDER, "succeeded")
    assert lease.live(job_connection, [record]) == {}
    for apply, alive in (
        ("pending", True),
        ("kept", True),
        ("applied", False),
        ("discarded", False),
    ):
        job_connection.execute(
            "UPDATE job.run SET apply = %s WHERE id = %s", (apply, number)
        )
        assert bool(lease.live(job_connection, [record])) is alive, apply


def test_lease_take_refuses_to_loop_on_a_winner_invisible_to_a_repeatable_read_snapshot(
    job_database: _fixtures._Database,
) -> None:
    with job_database.connect() as stale, job_database.connect() as winner:
        record = _owner(winner)
        winner.commit()
        stale.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        stale.execute("SELECT count(*) FROM job.lease")
        assert lease.take(
            winner, record, "session", "lane-a", "writer", until=FUTURE
        ).ok
        winner.commit()
        # 40001, not a spin until statement_timeout (QueryCanceled). Postgres
        # raises it on the insert itself; the function's own raise is the
        # backstop should a future server let DO NOTHING pass silently.
        with (
            pytest.raises(psycopg.errors.SerializationFailure),
            stale.transaction(),
        ):
            lease.take(stale, record, "session", "lane-b", "writer", until=FUTURE)
        stale.rollback()
        assert lease.live(stale, [record])[record].holder == "lane-a"


def test_renewing_a_run_lease_holds_whichever_unique_index_is_checked_first(
    job_database: _fixtures._Database,
) -> None:
    with job_database.connect() as connection:
        record = _owner(connection)
        number = _put(connection, parent=record)
        first = lease.take(connection, record, "run", "lane-a", "writer", run=number)
        assert first.ok
        connection.commit()
        before = connection.execute(
            "SELECT 'job.lease_pkey'::pg_catalog.regclass::oid"
            " > 'job.lease_run'::pg_catalog.regclass::oid"
        ).fetchone()
        connection.commit()
    # A concurrent rebuild gives the primary key a new, higher OID than lease_run.
    with job_database.connect() as admin:
        admin.autocommit = True
        admin.execute("REINDEX INDEX CONCURRENTLY job.lease_pkey")
    with job_database.connect() as connection:
        after = connection.execute(
            "SELECT 'job.lease_pkey'::pg_catalog.regclass::oid"
            " > 'job.lease_run'::pg_catalog.regclass::oid"
        ).fetchone()
        assert before == (False,) and after == (True,)
        renewed = lease.take(
            connection, record, "run", "lane-a", "writer", run=number, why="again"
        )
        assert renewed.ok and renewed.lease.why == "again"
        assert renewed.lease.taken_at == first.lease.taken_at


def test_a_run_holds_one_lease_and_drop_respects_run_and_holder(
    job_connection: psycopg.Connection[Any],
) -> None:
    first, second = _owner(job_connection), _owner(job_connection)
    number = _put(job_connection)
    assert lease.take(job_connection, first, "run", "lane-a", "writer", run=number).ok
    with (
        pytest.raises(psycopg.errors.UniqueViolation),
        job_connection.transaction(),
    ):
        lease.take(job_connection, second, "run", "lane-a", "writer", run=number)
    assert not lease.drop(job_connection, first, run=number + 1)
    assert not lease.drop(job_connection, first, holder="lane-b")
    assert lease.drop(job_connection, first, run=number, holder="lane-a")
    assert not lease.drop(job_connection, first)
    assert lease.live(job_connection, [first, second]) == {}


def test_a_deleted_run_or_record_takes_its_lease_and_hold_with_it(
    job_connection: psycopg.Connection[Any],
) -> None:
    record = _owner(job_connection)
    number = _put(job_connection)
    lease.take(job_connection, record, "run", "lane-a", "writer", run=number)
    owner_hold.hold(job_connection, [record], "paused", "writer")
    job_connection.execute("DELETE FROM job.run WHERE id = %s", (number,))
    assert job_connection.execute("SELECT count(*) FROM job.lease").fetchone() == (0,)
    job_connection.execute(
        "SELECT core.purge(ARRAY[%s]::bigint[], 'writer')", (record,)
    )
    assert job_connection.execute("SELECT count(*) FROM job.owner_hold").fetchone() == (
        0,
    )


@pytest.mark.parametrize(
    "kind, run, until, message",
    [
        ("lane", None, FUTURE, "run, session or person"),
        ("run", None, None, "names its run"),
        ("run", "run", FUTURE, "names its run"),
        ("session", None, None, "future end time"),
        ("session", "run", FUTURE, "future end time"),
        ("person", None, datetime(2000, 1, 1, tzinfo=UTC), "future end time"),
    ],
)
def test_lease_take_refuses_a_malformed_lease(
    job_connection: psycopg.Connection[Any],
    kind: Any,
    run: str | None,
    until: datetime | None,
    message: str,
) -> None:
    record = _owner(job_connection)
    number = _put(job_connection) if run else None
    with pytest.raises(psycopg.Error, match=message), job_connection.transaction():
        lease.take(job_connection, record, kind, "h", "writer", run=number, until=until)
    with (
        pytest.raises(psycopg.Error, match="nonempty lease holder"),
        job_connection.transaction(),
    ):
        lease.take(job_connection, record, "session", "", "writer", until=FUTURE)
    with (
        pytest.raises(psycopg.Error, match="Register the actor"),
        job_connection.transaction(),
    ):
        lease.take(job_connection, record, "session", "h", "nobody", until=FUTURE)


def test_concurrent_takers_of_a_free_record_get_one_lease(
    job_database: _fixtures._Database,
) -> None:
    with job_database.connect() as connection:
        record = _owner(connection)
        connection.commit()
    barrier = Barrier(2)

    def take(holder: str) -> lease.Taken:
        with job_database.connect(lock_timeout=5000) as connection:
            barrier.wait(timeout=5)
            return lease.take(
                connection, record, "session", holder, "writer", until=FUTURE
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(take, holder) for holder in ("lane-a", "lane-b")]
        results = [future.result(timeout=10) for future in futures]
    assert sorted(result.ok for result in results) == [False, True]
    assert results[0].lease == results[1].lease
    with job_database.connect() as connection:
        assert lease.live(connection, [record]) == {record: results[0].lease}


# -- the copied layout ----------------------------------------------------------


@pytest.fixture
def content(content_db: psycopg.Connection[Any]) -> Content:
    """Use the copied content tables without the old tick scheduler."""
    registered = registry_rows(content_db)
    for slug, code in (("todo", "td"), ("gripe", "gr")):
        if slug not in registered:
            register_type(content_db, type=slug, code=code)
    return Content(content_db, actor=ACTOR)


def test_on_the_copied_layout_a_held_todo_keeps_its_runs_and_a_served_wait_runs(
    job_store_connection: psycopg.Connection[Any], content: Content
) -> None:
    # The job module installs before the content fixture opens its transaction.
    conn = job_store_connection
    seed_actor(conn, jobapi.WORKER_ACTOR)
    todo = content.put("todo", title="build", tags=["STATUS:open"])
    gripe = content.put("gripe", title="problem")
    actor = jobapi.WORKER_ACTOR

    def queued(**data: Any) -> int:
        number, _ = api.put(
            conn, "run_slice", "odl_lane", actor, parent=todo.id, data=data
        )
        return number

    plain, served = queued(), queued(serves_parent_wait=WAIT)
    owner_hold.hold(conn, [todo.id], WAIT, actor, wait=WAIT)
    free = {r.id for r in api.candidates(conn, "odl_lane", "h", 50)}
    assert served in free and plain not in free
    assert owner_hold.cancel_queued(conn, [todo.id], "won't-do") == sorted(
        [plain, served]
    )
    taken = lease.take(conn, gripe.id, "session", "lane-a", actor, until=FUTURE)
    assert taken.ok and lease.live(conn, [gripe.id, todo.id]) == {gripe.id: taken.lease}

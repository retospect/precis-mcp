"""The job schema and typed writers against independently migrated scratch databases."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, fields
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Holder, Runner
from psycopg import sql

from precis import jobrun as api
from precis.testing import jobrun as _fixtures
from precis.testing.jobrun import _Database

job_database = _fixtures.job_database
job_connection = _fixtures.job_connection

HOLDER = Holder("maple", "worker", "first")
OTHER = Holder("cedar", "worker", "first")
RESTARTED = Holder("maple", "worker", "second")
LEASE = timedelta(minutes=5)
EXPIRED = timedelta(seconds=-1)
FUTURE = datetime(2099, 1, 1, tzinfo=UTC)
PAST = datetime(2000, 1, 1, tzinfo=UTC)
TERMINAL = ("succeeded", "failed", "cancelled", "timed-out")
WAITING = (
    "waiting_children",
    "waiting_time",
    "waiting_ask_user",
    "waiting_manual_kick",
    "parked",
)


def _put(connection: psycopg.Connection[Any], **kwargs: Any) -> int:
    job_type = kwargs.pop("job_type", "example")
    executor = kwargs.pop("executor", "lane")
    number, created = api.put(connection, job_type, executor, "writer", **kwargs)
    assert created
    return number


def _row(connection: psycopg.Connection[Any], number: int) -> dict[str, Any]:
    found = connection.execute(
        "SELECT pg_catalog.to_jsonb(r) FROM job.run AS r WHERE r.id = %s",
        (number,),
    ).fetchone()
    assert found is not None
    return found[0]


def _snapshot(connection: psycopg.Connection[Any]) -> list[list[tuple[Any, ...]]]:
    return [
        connection.execute(
            sql.SQL(
                "SELECT pg_catalog.to_jsonb(r) FROM {}.{} AS r "
                "ORDER BY pg_catalog.to_jsonb(r)::text"
            ).format(sql.Identifier(schema), sql.Identifier(table))
        ).fetchall()
        for schema, table in (
            ("job", "run"),
            ("job", "attachment"),
            ("job", "footprint"),
            ("core", "record"),
            ("core", "event"),
            ("core", "holder_seen"),
        )
    ]


def _running(
    connection: psycopg.Connection[Any],
    *,
    lease: timedelta = LEASE,
    **kwargs: Any,
) -> tuple[int, api.Run]:
    number = _put(connection, **kwargs)
    run = api.take(connection, number, HOLDER, lease)
    assert run is not None
    return number, run


def _terminal(connection: psycopg.Connection[Any], **kwargs: Any) -> int:
    number, _ = _running(connection, **kwargs)
    assert api.finish(connection, number, HOLDER, "succeeded")
    return number


def _ids(runs: list[api.Run]) -> list[int]:
    return [run.id for run in runs]


@pytest.mark.parametrize("cancel_requested", [False, True])
def test_deadline_holder_changes_only_the_deadline(
    job_connection: psycopg.Connection[Any], cancel_requested: bool
) -> None:
    number, _ = _running(job_connection)
    if cancel_requested:
        assert api.cancel(job_connection, number) == "cancel_requested"
    before = _row(job_connection, number)
    assert api.deadline(job_connection, number, FUTURE, HOLDER)
    run = api.get(job_connection, number)
    assert run is not None and run.deadline == FUTURE
    after = _row(job_connection, number)
    before["deadline"] = after["deadline"]
    assert after == before
    assert api.deadline(job_connection, number, PAST, HOLDER)
    run = api.get(job_connection, number)
    assert run is not None and run.deadline == PAST


@pytest.mark.parametrize("holder", [OTHER, RESTARTED])
def test_deadline_refuses_another_holder(
    job_connection: psycopg.Connection[Any], holder: Holder
) -> None:
    number, _ = _running(job_connection, deadline=FUTURE)
    before = _row(job_connection, number)
    assert not api.deadline(job_connection, number, PAST, holder)
    assert _row(job_connection, number) == before


def test_deadline_cannot_overwrite_the_next_holders_deadline(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert api.yield_run(job_connection, number, HOLDER)
    fresh = api.take(job_connection, number, OTHER, LEASE)
    assert fresh is not None and fresh.claim_generation == 2
    assert not api.deadline(job_connection, number, FUTURE, OTHER)
    assert api.deadline(job_connection, number, FUTURE, fresh.claim)
    before = _row(job_connection, number)
    assert not api.deadline(job_connection, number, PAST, HOLDER)
    assert _row(job_connection, number) == before


@pytest.mark.parametrize("state", api.LIVE)
def test_deadline_without_holder_accepts_every_live_state(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    number = _put(job_connection)
    if state != "queued":
        assert api.take(job_connection, number, HOLDER, LEASE) is not None
        if state == "yielded":
            assert api.yield_run(job_connection, number, HOLDER)
        elif state in WAITING:
            assert api.wait(job_connection, number, HOLDER, state)
        elif state == "cancel_requested":
            assert api.cancel(job_connection, number) == state
    assert api.deadline(job_connection, number, FUTURE)
    run = api.get(job_connection, number)
    assert run is not None and run.state == state and run.deadline == FUTURE
    if state not in ("running", "cancel_requested"):
        before = _row(job_connection, number)
        assert not api.deadline(job_connection, number, PAST, HOLDER)
        assert _row(job_connection, number) == before


@pytest.mark.parametrize("state", TERMINAL)
@pytest.mark.parametrize("holder", [None, HOLDER])
def test_deadline_leaves_terminal_and_missing_runs_unchanged(
    job_connection: psycopg.Connection[Any], state: str, holder: Holder | None
) -> None:
    number, _ = _running(job_connection, deadline=FUTURE)
    assert api.finish(job_connection, number, HOLDER, state)
    before = _row(job_connection, number)
    assert not api.deadline(job_connection, number, PAST, holder)
    assert _row(job_connection, number) == before
    assert not api.deadline(job_connection, -1, PAST, holder)


@pytest.mark.parametrize("holder", [None, HOLDER])
def test_deadline_requires_a_nonnull_timestamp(
    job_connection: psycopg.Connection[Any], holder: Holder | None
) -> None:
    number, _ = _running(job_connection, deadline=FUTURE)
    before = _row(job_connection, number)
    at: Any = None
    with (
        pytest.raises(psycopg.Error, match="Pass a nonnull timestamp with time zone"),
        job_connection.transaction(),
    ):
        api.deadline(job_connection, number, at, holder)
    assert _row(job_connection, number) == before


def test_the_module_applies_after_core_on_an_empty_database(
    job_database: _Database,
) -> None:
    first_job = job_database.applied.index("job")
    assert first_job > 0
    assert set(job_database.applied[:first_job]) == {"core"}
    assert set(job_database.applied[first_job:]) == {"job"}
    assert api.MODULE.name == "job"
    assert api.MODULE.requires == ("core",)


def test_a_second_migration_applies_nothing(job_database: _Database) -> None:
    assert Runner([api.MODULE]).migrate(job_database.address) == []


def test_the_migrations_register_the_record_types_and_only_a_summary_derives(
    job_connection: psycopg.Connection[Any],
) -> None:
    rows = job_connection.execute(
        "SELECT slug, purge, parents, derive FROM core.type "
        "WHERE module = 'job' ORDER BY slug"
    ).fetchall()
    assert {row[0] for row in rows} == {"job", "job_summary", "job_result"}
    types = {row[0]: row[1:] for row in rows}
    assert types["job"][0] is True
    assert types["job_summary"][1] == ["job"]
    assert types["job_result"][1] is None
    assert {slug: value[2] for slug, value in types.items()} == {
        "job": [],
        "job_result": [],
        "job_summary": ["vector"],
    }


def test_every_job_function_has_an_invoker_catalog_only_search_path(
    job_connection: psycopg.Connection[Any],
) -> None:
    rows = job_connection.execute(
        "SELECT p.proname, p.prosecdef, p.proconfig FROM pg_catalog.pg_proc AS p "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'job'"
    ).fetchall()
    assert rows
    for name, definer, config in rows:
        assert not definer, name
        assert config == ["search_path=pg_catalog"], name
    assert job_connection.execute("SHOW search_path").fetchone() == ("pg_catalog",)


def test_the_module_installs_no_triggers_rules_or_views(
    job_connection: psycopg.Connection[Any],
) -> None:
    assert job_connection.execute(
        "SELECT count(*) FROM pg_catalog.pg_trigger AS t "
        "JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'job' AND NOT t.tgisinternal"
    ).fetchone() == (0,)
    assert job_connection.execute(
        "SELECT count(*) FROM pg_catalog.pg_rewrite AS r "
        "JOIN pg_catalog.pg_class AS c ON c.oid = r.ev_class "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'job'"
    ).fetchone() == (0,)
    assert job_connection.execute(
        "SELECT count(*) FROM pg_catalog.pg_class AS c "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'job' AND c.relkind IN ('v', 'm')"
    ).fetchone() == (0,)


def test_a_run_without_a_thing_draws_a_number_and_has_no_record(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    row = _row(job_connection, number)
    assert row["id"] == number > 0
    assert row["record"] is None
    assert row["state"] == "queued"
    assert row["attempt"] == 1
    assert row["params"] == {}
    assert row["prio"] == 5
    assert row["created_by"] == "writer"
    assert (
        job_connection.execute(
            "SELECT id FROM core.record WHERE id = %s", (number,)
        ).fetchone()
        is None
    )


def test_a_thing_and_its_first_run_share_one_number(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection, thing=True, title="A job", text="Its body")
    assert _row(job_connection, number)["record"] == number
    assert job_connection.execute(
        "SELECT id, type, title, text FROM core.record WHERE id = %s", (number,)
    ).fetchone() == (number, "job", "A job", "Its body")


@pytest.mark.parametrize("field", ["title", "text"])
def test_put_refuses_record_content_without_a_thing(
    job_connection: psycopg.Connection[Any], field: str
) -> None:
    before = _snapshot(job_connection)
    with pytest.raises(psycopg.Error), job_connection.transaction():
        _put(job_connection, **{field: "content"})
    assert _snapshot(job_connection) == before


def test_put_names_the_missing_job_type_when_creating_a_thing(
    job_connection: psycopg.Connection[Any],
) -> None:
    job_connection.execute("DELETE FROM core.type WHERE slug = 'job'")
    with (
        pytest.raises(psycopg.Error, match="[Rr]egister.*core.type"),
        job_connection.transaction(),
    ):
        _put(job_connection, thing=True)


def test_put_keeps_all_supplied_queue_fields(
    job_connection: psycopg.Connection[Any],
) -> None:
    parent = _put(job_connection, thing=True)
    number = _put(
        job_connection,
        params={"command": "value"},
        origin="agent",
        prio=2,
        idem_key="one",
        parent=parent,
        due_at=FUTURE,
        target_host="maple",
        requires={"memory": 3},
        share_key="group",
        score=1.5,
        deadline=FUTURE,
        data={"progress": 1},
    )
    row = _row(job_connection, number)
    assert row["params"] == {"command": "value"}
    assert row["origin"] == "agent"
    assert row["prio"] == 2
    assert row["idem_key"] == "one"
    assert row["parent"] == parent
    assert row["target_host"] == "maple"
    assert row["requires"] == {"memory": 3}
    assert row["share_key"] == "group"
    assert row["score"] == 1.5
    assert row["data"] == {"progress": 1}
    assert job_connection.execute(
        "SELECT due_at, deadline FROM job.run WHERE id = %s", (number,)
    ).fetchone() == (FUTURE, FUTURE)
    due = api.candidates(job_connection, "lane", "maple", 10)
    assert [run.id for run in due] == [parent]


def test_a_live_idempotency_key_returns_the_existing_run_without_writes(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection, idem_key="same", thing=True)
    before = _snapshot(job_connection)
    assert api.put(
        job_connection, "different", "other", "writer", idem_key="same", thing=True
    ) == (number, False)
    assert _snapshot(job_connection) == before


def test_concurrent_puts_with_one_key_return_one_run_and_one_thing(
    job_database: _Database,
) -> None:
    barrier = Barrier(2)

    def put() -> tuple[int, bool]:
        with job_database.connect(lock_timeout=5000) as connection:
            barrier.wait(timeout=5)
            return api.put(
                connection, "example", "lane", "writer", idem_key="race", thing=True
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(put) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    assert results[0][0] == results[1][0]
    assert sorted(result[1] for result in results) == [False, True]
    with job_database.connect() as connection:
        assert connection.execute("SELECT count(*) FROM job.run").fetchone() == (1,)
        assert connection.execute(
            "SELECT count(*) FROM core.record WHERE type = 'job'"
        ).fetchone() == (1,)


@pytest.mark.parametrize("state", TERMINAL)
def test_a_terminal_run_releases_its_idempotency_key(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    old, _ = _running(job_connection, idem_key="reuse")
    assert api.finish(job_connection, old, HOLDER, state)
    assert _put(job_connection, idem_key="reuse") != old


def test_candidates_filter_lane_due_time_and_target_host(
    job_connection: psycopg.Connection[Any],
) -> None:
    unpinned = _put(job_connection)
    pinned = _put(job_connection, target_host="maple")
    _put(job_connection, target_host="cedar")
    _put(job_connection, executor="other")
    _put(job_connection, due_at=FUTURE)
    assert _ids(api.candidates(job_connection, "lane", "maple", 100)) == [
        unpinned,
        pinned,
    ]


def test_candidates_apply_both_type_filters(
    job_connection: psycopg.Connection[Any],
) -> None:
    one = _put(job_connection, job_type="one")
    _put(job_connection, job_type="two")
    _put(job_connection, job_type="three")
    assert _ids(
        api.candidates(
            job_connection,
            "lane",
            "maple",
            10,
            only_types=["one", "two"],
            not_types=["two"],
        )
    ) == [one]
    assert api.candidates(job_connection, "lane", "maple", 10, only_types=[]) == []


def test_candidates_order_reclaims_before_priority_then_queue_time_then_id(
    job_connection: psycopg.Connection[Any],
) -> None:
    low = _put(job_connection, prio=9)
    first = _put(job_connection, prio=1)
    second = _put(job_connection, prio=1)
    reclaim_one, _ = _running(job_connection, lease=EXPIRED, prio=9)
    reclaim_two, _ = _running(job_connection, lease=EXPIRED, prio=0)
    assert _ids(api.candidates(job_connection, "lane", "maple", 100)) == [
        reclaim_one,
        reclaim_two,
        first,
        second,
        low,
    ]


def test_candidates_return_at_most_the_requested_count(
    job_connection: psycopg.Connection[Any],
) -> None:
    for _ in range(3):
        _put(job_connection)
    assert len(api.candidates(job_connection, "lane", "maple", 2)) == 2
    assert api.candidates(job_connection, "lane", "maple", 0) == []


@pytest.mark.parametrize("state", WAITING + TERMINAL + ("cancel_requested",))
def test_candidates_never_return_waiting_terminal_or_cancel_requested_runs(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    # Only cancel keeps the old lease. Enter the other states while live.
    lease = EXPIRED if state == "cancel_requested" else LEASE
    number, _ = _running(job_connection, lease=lease)
    if state in WAITING:
        assert api.wait(job_connection, number, HOLDER, state)
    elif state in TERMINAL:
        assert api.finish(job_connection, number, HOLDER, state)
    else:
        assert api.cancel(job_connection, number) == state
    assert api.candidates(job_connection, "lane", "maple", 10) == []


def test_candidates_skip_a_running_run_with_a_live_lease(
    job_connection: psycopg.Connection[Any],
) -> None:
    _running(job_connection)
    assert api.candidates(job_connection, "lane", "maple", 10) == []


def test_candidates_reclaim_an_expired_running_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection, lease=EXPIRED)
    assert _ids(api.candidates(job_connection, "lane", "maple", 10)) == [number]


def test_candidates_reclaim_a_restarted_holder_before_the_lease_expires(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    job_connection.execute(
        "SELECT core.holder_beat(ROW(%s,%s,%s)::core.holder)",
        (RESTARTED.host, RESTARTED.process, RESTARTED.boot),
    )
    assert _ids(api.candidates(job_connection, "lane", "maple", 10)) == [number]


def test_candidates_can_disable_reclaims(
    job_connection: psycopg.Connection[Any],
) -> None:
    _running(job_connection, lease=EXPIRED)
    number = _put(job_connection)
    assert _ids(api.candidates(job_connection, "lane", "maple", 10, reclaim=False)) == [
        number
    ]


def test_two_candidate_readers_take_disjoint_locks_without_waiting(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        numbers = [_put(connection) for _ in range(4)]
    with job_database.connect() as one, job_database.connect() as two:
        first = _ids(api.candidates(one, "lane", "maple", 2))
        second = _ids(api.candidates(two, "lane", "maple", 2))
        assert first == numbers[:2]
        assert second == numbers[2:]
        assert set(first).isdisjoint(second)


def test_the_live_index_covers_lane_state_and_due_time_but_no_index_covers_the_lease(
    job_connection: psycopg.Connection[Any],
) -> None:
    index = job_connection.execute(
        "SELECT pg_catalog.pg_get_indexdef('job.run_live'::pg_catalog.regclass)"
    ).fetchone()
    assert index is not None
    assert "executor, state, due_at" in index[0]
    assert "WHERE" in index[0]
    assert job_connection.execute(
        "SELECT count(*) FROM pg_catalog.pg_index AS i "
        "JOIN pg_catalog.pg_attribute AS a ON a.attrelid = i.indrelid "
        "AND a.attnum = ANY(i.indkey) "
        "WHERE i.indrelid = 'job.run'::pg_catalog.regclass "
        "AND a.attname = 'lease_until'"
    ).fetchone() == (0,)


def test_lock_preserves_caller_order_and_skips_unknown_or_unclaimable_runs(
    job_connection: psycopg.Connection[Any],
) -> None:
    first = _put(job_connection)
    second = _put(job_connection)
    future = _put(job_connection, due_at=FUTURE)
    other_lane = _put(job_connection, executor="other")
    other_host = _put(job_connection, target_host="cedar")
    assert _ids(
        api.lock(
            job_connection,
            [second, -1, future, other_lane, other_host, first],
            "lane",
            "maple",
            9,
        )
    ) == [second, first]


def test_lock_skips_locked_rows_and_continues_to_its_limit(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        numbers = [_put(connection) for _ in range(4)]
    with job_database.connect() as one, job_database.connect() as two:
        assert _ids(api.lock(one, numbers[:1], "lane", "maple", 1)) == numbers[:1]
        assert _ids(api.lock(two, numbers, "lane", "maple", 2)) == numbers[1:3]


def test_lock_uses_the_same_reclaim_rules_as_candidates(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection, lease=EXPIRED)
    assert api.lock(job_connection, [number], "lane", "maple", 1, reclaim=False) == []
    assert _ids(api.lock(job_connection, [number], "lane", "maple", 1)) == [number]


@pytest.mark.parametrize(
    "holder",
    [None, (None, "worker", "boot"), ("maple", "", "boot"), ("maple", "worker", None)],
)
def test_take_refuses_an_incomplete_holder_without_stamping_anything(
    job_connection: psycopg.Connection[Any], holder: tuple[str | None, ...] | None
) -> None:
    number = _put(job_connection)
    before = _snapshot(job_connection)
    values = holder or (None, None, None)
    with pytest.raises(psycopg.Error, match="holder"), job_connection.transaction():
        job_connection.execute(
            "SELECT job.take(%s, ROW(%s,%s,%s)::core.holder, %s)",
            (number, *values, LEASE),
        )
    assert _snapshot(job_connection) == before


def test_take_refuses_a_sql_null_holder_without_stamping_anything(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    before = _snapshot(job_connection)
    with pytest.raises(psycopg.Error, match="holder"), job_connection.transaction():
        job_connection.execute(
            "SELECT job.take(%s, NULL::core.holder, %s)", (number, LEASE)
        )
    assert _snapshot(job_connection) == before


def test_take_records_the_holder_incarnation_in_the_same_call(
    job_connection: psycopg.Connection[Any],
) -> None:
    _running(job_connection)
    assert job_connection.execute(
        "SELECT host, process, boot FROM core.holder_seen"
    ).fetchall() == [(HOLDER.host, HOLDER.process, HOLDER.boot)]


def test_a_fresh_take_stamps_all_claim_columns_and_returns_a_frozen_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    run = api.take(
        job_connection, number, HOLDER, LEASE, reserved={"host": "maple"}, code="build"
    )
    assert run is not None
    assert run.id == number
    assert run.state == "running"
    assert run.claimed_by == HOLDER
    assert run.claimed_at is not None
    assert run.started_at == run.claimed_at
    assert run.lease_until == run.claimed_at + LEASE
    assert run.code == "build"
    assert run.reserved == {"host": "maple"}
    assert run.reclaims == 0
    with pytest.raises(FrozenInstanceError):
        setattr(run, "state", "failed")
    assert {field.name for field in fields(run)} == set(_row(job_connection, number))


@pytest.mark.parametrize("restart", [False, True])
def test_a_reclaim_preserves_start_time_counts_and_records_its_reason(
    job_connection: psycopg.Connection[Any], restart: bool
) -> None:
    number, old = _running(
        job_connection, lease=LEASE if restart else EXPIRED, thing=True
    )
    if restart:
        job_connection.execute(
            "SELECT core.holder_beat(ROW(%s,%s,%s)::core.holder)",
            (RESTARTED.host, RESTARTED.process, RESTARTED.boot),
        )
    new = api.take(job_connection, number, OTHER, LEASE)
    assert new is not None
    assert new.started_at == old.started_at
    assert new.reclaims == 1
    assert new.claimed_by == OTHER
    assert job_connection.execute(
        "SELECT run, record, actor, payload FROM core.event WHERE event = 'job.reclaimed'"
    ).fetchall() == [
        (
            number,
            number,
            "writer",
            {
                "from": {
                    "host": HOLDER.host,
                    "process": HOLDER.process,
                    "boot": HOLDER.boot,
                },
                "why": "holder-restarted" if restart else "lease-expired",
            },
        )
    ]


def test_take_returns_null_for_an_unclaimable_run_and_leaves_its_row_unchanged(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection, due_at=FUTURE)
    before = _row(job_connection, number)
    assert api.take(job_connection, number, HOLDER, LEASE) is None
    assert _row(job_connection, number) == before
    assert api.take(job_connection, -1, HOLDER, LEASE) is None


def test_take_after_candidates_succeeds_in_the_same_transaction(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    assert _ids(api.candidates(job_connection, "lane", "maple", 1)) == [number]
    run = api.take(job_connection, number, HOLDER, LEASE)
    assert run is not None and run.claimed_by == HOLDER


def test_take_after_lock_succeeds_in_the_same_transaction(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    assert _ids(api.lock(job_connection, [number], "lane", "maple", 1)) == [number]
    assert api.take(job_connection, number, HOLDER, LEASE) is not None


@pytest.mark.parametrize("state", WAITING + TERMINAL + ("running", "cancel_requested"))
def test_take_leaves_a_nonclaimable_state_and_holder_registry_unchanged(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    number, _ = _running(job_connection)
    if state in WAITING:
        assert api.wait(job_connection, number, HOLDER, state)
    elif state in TERMINAL:
        assert api.finish(job_connection, number, HOLDER, state)
    elif state == "cancel_requested":
        assert api.cancel(job_connection, number) == state
    before = _snapshot(job_connection)
    assert api.take(job_connection, number, OTHER, LEASE) is None
    assert _snapshot(job_connection) == before


@pytest.mark.parametrize(
    "holder", [OTHER, RESTARTED], ids=["another-holder", "another-boot"]
)
@pytest.mark.parametrize(
    "operation", ["renew", "finish", "yield", "wait", "result", "handle_set"]
)
def test_only_the_exact_holder_can_change_a_held_run(
    job_connection: psycopg.Connection[Any], holder: Holder, operation: str
) -> None:
    number, _ = _running(job_connection, thing=True)
    before = _snapshot(job_connection)
    result: bool | int | None
    if operation == "renew":
        result = api.renew(job_connection, number, holder, LEASE)
    elif operation == "finish":
        result = api.finish(
            job_connection, number, holder, "succeeded", footprint={"ru_maxrss_mb": 10}
        )
    elif operation == "yield":
        result = api.yield_run(job_connection, number, holder)
    elif operation == "wait":
        result = api.wait(job_connection, number, holder, "waiting_time")
    elif operation == "result":
        result = api.result(job_connection, number, holder, "job_result", "writer")
    else:
        result = api.handle_set(job_connection, number, holder, {"pid": 1})
    assert result is None if operation == "result" else result is False
    assert _snapshot(job_connection) == before


def test_renew_sets_the_lease_relative_to_its_statement_time(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert api.renew(job_connection, number, HOLDER, LEASE)
    assert job_connection.execute(
        "SELECT lease_until <= pg_catalog.statement_timestamp() + %s "
        "AND lease_until > pg_catalog.statement_timestamp() FROM job.run WHERE id = %s",
        (LEASE, number),
    ).fetchone() == (True,)


@pytest.mark.parametrize("state", ["queued", "running", "parked", None])
def test_finish_refuses_every_nonterminal_state(
    job_connection: psycopg.Connection[Any], state: Any
) -> None:
    number, _ = _running(job_connection)
    before = _snapshot(job_connection)
    with (
        pytest.raises(psycopg.Error, match="succeeded.*failed"),
        job_connection.transaction(),
    ):
        api.finish(job_connection, number, HOLDER, state)
    assert _snapshot(job_connection) == before


@pytest.mark.parametrize("state", TERMINAL)
def test_finish_keeps_claim_history_and_reservations_but_clears_the_lease(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    number = _put(job_connection)
    old = api.take(
        job_connection, number, HOLDER, LEASE, reserved={"memory": 5}, code="build"
    )
    assert old is not None
    assert api.finish(
        job_connection,
        number,
        HOLDER,
        state,
        error="detail",
        summary="done",
        footprint={"other": 1},
    )
    row = _row(job_connection, number)
    assert row["state"] == state
    assert row["finished_at"] is not None
    assert row["lease_until"] is None
    assert row["claimed_by"] == {
        "host": HOLDER.host,
        "process": HOLDER.process,
        "boot": HOLDER.boot,
    }
    assert row["claimed_at"] is not None
    assert row["code"] == "build"
    assert row["reserved"] == {"memory": 5}
    assert row["error"] == "detail"
    assert row["summary"] == "done"
    assert row["footprint"] == {"other": 1}
    assert not api.finish(job_connection, number, HOLDER, state)


def test_the_holder_can_finish_a_cancel_requested_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert api.cancel(job_connection, number) == "cancel_requested"
    assert api.finish(job_connection, number, HOLDER, "cancelled")


@pytest.mark.parametrize("operation", ["renew", "result", "handle_set"])
def test_a_cancel_requested_run_remains_held_for_the_other_holder_actions(
    job_connection: psycopg.Connection[Any], operation: str
) -> None:
    number, _ = _running(job_connection, thing=True)
    assert api.cancel(job_connection, number) == "cancel_requested"
    if operation == "renew":
        assert api.renew(job_connection, number, HOLDER, LEASE)
    elif operation == "result":
        assert (
            api.result(job_connection, number, HOLDER, "job_result", "writer")
            is not None
        )
    else:
        assert api.handle_set(job_connection, number, HOLDER, {"pid": 1})


def test_finish_counts_footprints_and_keeps_only_the_newest_two_hundred_samples(
    job_connection: psycopg.Connection[Any],
) -> None:
    for value in range(205):
        number, _ = _running(job_connection)
        assert api.finish(
            job_connection,
            number,
            HOLDER,
            "succeeded",
            footprint={"ru_maxrss_mb": value},
        )
    assert job_connection.execute(
        "SELECT n, samples FROM job.footprint WHERE job_type = 'example' AND size = ''"
    ).fetchone() == (205, list(range(5, 205)))
    assert api.rss_p95(job_connection, "example", min_samples=201) is None


def test_finish_keys_footprints_by_job_type_and_size(
    job_connection: psycopg.Connection[Any],
) -> None:
    for kind, size, value in [("one", "10", 1), ("one", "20", 2), ("two", "10", 3)]:
        number, _ = _running(
            job_connection,
            job_type=kind,
            data={"size": {"name": "rows", "value": size}},
        )
        assert api.finish(
            job_connection,
            number,
            HOLDER,
            "succeeded",
            footprint={"ru_maxrss_mb": value},
        )
    assert job_connection.execute(
        "SELECT job_type, size, n, samples FROM job.footprint ORDER BY job_type, size"
    ).fetchall() == [
        ("one", "rows=10", 1, [1.0]),
        ("one", "rows=20", 1, [2.0]),
        ("two", "rows=10", 1, [3.0]),
    ]


@pytest.mark.parametrize(
    "footprint", [None, {}, {"ru_maxrss_mb": "12"}, {"ru_maxrss_mb": None}]
)
def test_finish_ignores_a_footprint_without_a_numeric_memory_sample(
    job_connection: psycopg.Connection[Any], footprint: Any
) -> None:
    number, _ = _running(job_connection)
    assert api.finish(job_connection, number, HOLDER, "succeeded", footprint=footprint)
    assert job_connection.execute("SELECT count(*) FROM job.footprint").fetchone() == (
        0,
    )


@pytest.mark.parametrize(
    "size", [None, [], {}, "text", {"name": "rows"}, {"name": "rows", "value": 10}]
)
def test_finish_uses_the_empty_size_key_for_malformed_size_metadata(
    job_connection: psycopg.Connection[Any], size: Any
) -> None:
    number, _ = _running(job_connection, data={"size": size})
    assert api.finish(
        job_connection, number, HOLDER, "succeeded", footprint={"ru_maxrss_mb": 7}
    )
    assert job_connection.execute(
        "SELECT size, n, samples FROM job.footprint"
    ).fetchall() == [("", 1, [7.0])]


def test_a_result_defaults_to_the_runs_thing(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection, thing=True)
    result = api.result(
        job_connection,
        number,
        HOLDER,
        "job_summary",
        "writer",
        title="Outcome",
        text="Body",
        data={"count": 1},
    )
    assert result is not None
    assert job_connection.execute(
        "SELECT root, type, title, text, data FROM core.record WHERE id = %s", (result,)
    ).fetchone() == (number, "job_summary", "Outcome", "Body", {"count": 1})


def test_a_result_can_use_an_explicit_thing_for_a_run_without_one(
    job_connection: psycopg.Connection[Any],
) -> None:
    under = _put(job_connection, thing=True)
    number, _ = _running(job_connection)
    result = api.result(
        job_connection, number, HOLDER, "job_result", "writer", under=under
    )
    assert job_connection.execute(
        "SELECT root FROM core.record WHERE id = %s", (result,)
    ).fetchone() == (under,)


def test_an_explicit_result_root_overrides_the_runs_own_thing(
    job_connection: psycopg.Connection[Any],
) -> None:
    under = _put(job_connection, thing=True)
    number, _ = _running(job_connection, thing=True)
    result = api.result(
        job_connection, number, HOLDER, "job_result", "writer", under=under
    )
    assert job_connection.execute(
        "SELECT root FROM core.record WHERE id = %s", (result,)
    ).fetchone() == (under,)


def test_a_result_requires_an_explicit_thing_when_the_run_has_none(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    with (
        pytest.raises(psycopg.Error, match="[Pp]ass.*thing"),
        job_connection.transaction(),
    ):
        api.result(job_connection, number, HOLDER, "job_result", "writer")


def test_a_result_refuses_a_piece_or_retired_record_as_its_root(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection, thing=True)
    piece = api.result(job_connection, number, HOLDER, "job_result", "writer")
    with pytest.raises(psycopg.Error, match="live thing"), job_connection.transaction():
        api.result(job_connection, number, HOLDER, "job_result", "writer", under=piece)
    other = _put(job_connection, thing=True)
    job_connection.execute(
        "SELECT core.retire(ARRAY[%s]::bigint[], 'writer')", (other,)
    )
    with pytest.raises(psycopg.Error, match="live thing"), job_connection.transaction():
        api.result(job_connection, number, HOLDER, "job_result", "writer", under=other)


def test_a_result_obeys_the_types_allowed_parent_types(
    job_connection: psycopg.Connection[Any],
) -> None:
    root = job_connection.execute("SELECT core.put('job_result', 'writer')").fetchone()
    assert root is not None
    number, _ = _running(job_connection)
    with pytest.raises(psycopg.Error, match="parents"), job_connection.transaction():
        api.result(
            job_connection, number, HOLDER, "job_summary", "writer", under=root[0]
        )


def test_result_then_finish_both_succeed_in_one_transaction(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection, thing=True)
    with job_connection.transaction():
        assert (
            api.result(job_connection, number, HOLDER, "job_result", "writer")
            is not None
        )
        assert api.finish(job_connection, number, HOLDER, "succeeded")


def test_result_holds_the_row_lock_until_finish_so_a_competitor_cannot_reclaim(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        number, _ = _running(connection, thing=True)
    with job_database.connect() as one, job_database.connect() as two:
        # A live lease alone excludes candidates, so prove the lock directly.
        assert api.try_hold(two, number) is not None
        two.commit()
        assert api.result(one, number, HOLDER, "job_result", "writer") is not None
        assert api.try_hold(two, number) is None
        assert api.candidates(two, "lane", "maple", 1) == []
        assert api.finish(one, number, HOLDER, "succeeded")
        assert api.try_hold(two, number) is None
        one.commit()
        assert api.try_hold(two, number) is not None


def test_yield_returns_a_running_run_and_clears_its_claim(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert api.yield_run(job_connection, number, HOLDER, due_at=FUTURE)
    row = _row(job_connection, number)
    assert row["state"] == "yielded"
    assert row["claimed_by"] is row["claimed_at"] is row["lease_until"] is None
    assert row["queued_at"] is not None
    assert api.candidates(job_connection, "lane", "maple", 1) == []


def test_yield_defaults_to_a_due_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert api.yield_run(job_connection, number, HOLDER)
    assert _ids(api.candidates(job_connection, "lane", "maple", 1)) == [number]


def test_yield_refuses_a_cancel_requested_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert api.cancel(job_connection, number) == "cancel_requested"
    before = _row(job_connection, number)
    assert not api.yield_run(job_connection, number, HOLDER)
    assert _row(job_connection, number) == before


@pytest.mark.parametrize("state", WAITING)
def test_wait_stores_the_condition_and_clears_the_claim(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    number, _ = _running(job_connection)
    assert api.wait(
        job_connection, number, HOLDER, state, wake={"key": "value"}, due_at=FUTURE
    )
    row = _row(job_connection, number)
    assert row["state"] == state
    assert row["wake"] == {"key": "value"}
    assert row["claimed_by"] is row["claimed_at"] is row["lease_until"] is None
    assert job_connection.execute(
        "SELECT due_at FROM job.run WHERE id = %s", (number,)
    ).fetchone() == (FUTURE,)


def test_wait_keeps_the_due_time_when_none_is_supplied(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    before = _row(job_connection, number)["due_at"]
    assert api.wait(job_connection, number, HOLDER, "parked")
    assert _row(job_connection, number)["due_at"] == before


def test_wait_refuses_a_nonwaiting_state(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    with pytest.raises(psycopg.Error, match="waiting"), job_connection.transaction():
        api.wait(job_connection, number, HOLDER, "queued")


def test_wait_refuses_a_cancel_requested_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert api.cancel(job_connection, number) == "cancel_requested"
    before = _row(job_connection, number)
    assert not api.wait(job_connection, number, HOLDER, "parked")
    assert _row(job_connection, number) == before


@pytest.mark.parametrize("state", WAITING)
def test_wake_requeues_every_waiting_state_and_clears_the_condition(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    number, _ = _running(job_connection)
    assert api.wait(job_connection, number, HOLDER, state, wake={"key": "value"})
    assert api.wake(job_connection, number)
    row = _row(job_connection, number)
    assert row["state"] == "queued"
    assert row["wake"] is None
    assert _ids(api.candidates(job_connection, "lane", "maple", 1)) == [number]


def test_wake_uses_an_explicit_due_time_and_refuses_a_nonwaiting_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert not api.wake(job_connection, number)
    assert api.wait(job_connection, number, HOLDER, "parked")
    assert api.wake(job_connection, number, FUTURE)
    assert api.candidates(job_connection, "lane", "maple", 1) == []
    assert not api.wake(job_connection, -1)


@pytest.mark.parametrize("state", ("queued", "yielded") + WAITING)
def test_cancel_immediately_finishes_a_claimable_or_waiting_run(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    number = _put(job_connection)
    if state != "queued":
        assert api.take(job_connection, number, HOLDER, LEASE) is not None
        if state == "yielded":
            assert api.yield_run(job_connection, number, HOLDER)
        else:
            assert api.wait(job_connection, number, HOLDER, state)
    assert api.cancel(job_connection, number) == "cancelled"
    assert _row(job_connection, number)["finished_at"] is not None


def test_cancel_requests_cancellation_of_a_running_run_without_clearing_its_claim(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    before = _row(job_connection, number)
    assert api.cancel(job_connection, number) == "cancel_requested"
    after = _row(job_connection, number)
    for key in ("claimed_by", "claimed_at", "lease_until"):
        assert after[key] == before[key]
    assert after["finished_at"] is None
    assert api.cancel(job_connection, number) == "cancel_requested"
    assert _row(job_connection, number) == after


@pytest.mark.parametrize("state", TERMINAL)
def test_cancel_keeps_a_terminal_run_unchanged(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    number, _ = _running(job_connection)
    assert api.finish(job_connection, number, HOLDER, state)
    before = _row(job_connection, number)
    assert api.cancel(job_connection, number) == state
    assert _row(job_connection, number) == before
    assert api.cancel(job_connection, -1) is None


def test_close_refuses_a_nonterminal_destination(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    with (
        pytest.raises(psycopg.Error, match="succeeded.*failed"),
        job_connection.transaction(),
    ):
        api.close(job_connection, number, "running")


def test_close_finishes_an_unheld_run_when_its_expected_state_matches(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    assert not api.close(job_connection, number, "failed", expect=["parked"])
    assert api.close(
        job_connection, number, "failed", error="stopped", expect=["queued"]
    )
    row = _row(job_connection, number)
    assert row["state"] == "failed"
    assert row["error"] == "stopped"
    assert row["finished_at"] is not None
    assert row["lease_until"] is None
    assert not api.close(job_connection, number, "succeeded", force=True)
    assert not api.close(job_connection, -1, "failed")


def test_close_without_expect_accepts_any_nonterminal_unheld_state(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert api.wait(job_connection, number, HOLDER, "parked")
    assert api.close(job_connection, number, "timed-out")


def test_close_cannot_overwrite_a_live_claim_without_force(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    before = _row(job_connection, number)
    assert not api.close(job_connection, number, "failed")
    assert _row(job_connection, number) == before
    assert api.close(job_connection, number, "failed", force=True)


@pytest.mark.parametrize("cancel_requested", [False, True])
def test_close_can_finish_a_dead_held_run(
    job_connection: psycopg.Connection[Any], cancel_requested: bool
) -> None:
    number, _ = _running(job_connection, lease=EXPIRED)
    if cancel_requested:
        assert api.cancel(job_connection, number) == "cancel_requested"
    assert api.close(job_connection, number, "timed-out")


def test_retry_copies_queue_fields_but_has_its_own_number_and_attempt(
    job_connection: psycopg.Connection[Any],
) -> None:
    parent = _put(job_connection, thing=True)
    number, _ = _running(
        job_connection,
        thing=True,
        parent=parent,
        target_host="maple",
        params={"x": 1},
        requires={"y": 2},
        origin="human",
        share_key="shared",
        prio=2,
        score=3.5,
        idem_key="retry",
        deadline=FUTURE,
        data={"old": True},
    )
    assert api.finish(job_connection, number, HOLDER, "failed")
    retry = api.retry(job_connection, number, "editor", FUTURE)
    old = _row(job_connection, number)
    row = _row(job_connection, retry)
    assert retry != number
    assert row["record"] == number
    assert row["attempt"] == 2
    assert row["retry_of"] == number
    assert row["state"] == "queued"
    assert row["created_by"] == "editor"
    assert job_connection.execute(
        "SELECT due_at FROM job.run WHERE id = %s", (retry,)
    ).fetchone() == (FUTURE,)
    for key in (
        "record",
        "parent",
        "job_type",
        "executor",
        "target_host",
        "params",
        "requires",
        "origin",
        "share_key",
        "prio",
        "score",
        "idem_key",
        "deadline",
    ):
        assert row[key] == old[key], key
    assert row["claimed_by"] is row["finished_at"] is row["data"] is None
    assert api.retry(job_connection, number, "editor") == retry


def test_retry_refuses_a_nonterminal_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    with pytest.raises(psycopg.Error, match="terminal"), job_connection.transaction():
        api.retry(job_connection, number, "writer")


def test_retry_returns_the_live_holder_of_the_same_idempotency_key(
    job_connection: psycopg.Connection[Any],
) -> None:
    old = _terminal(job_connection, idem_key="shared")
    live = _put(job_connection, idem_key="shared")
    before = _snapshot(job_connection)
    assert api.retry(job_connection, old, "writer") == live
    assert _snapshot(job_connection) == before


def test_concurrent_retries_return_one_new_run(job_database: _Database) -> None:
    with job_database.connect() as connection:
        old = _terminal(connection, thing=True)
    barrier = Barrier(2)

    def retry() -> int:
        with job_database.connect(lock_timeout=5000) as connection:
            barrier.wait(timeout=5)
            return api.retry(connection, old, "writer")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(retry) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    assert results[0] == results[1]
    with job_database.connect() as connection:
        assert connection.execute(
            "SELECT count(*) FROM job.run WHERE retry_of = %s", (old,)
        ).fetchone() == (1,)


def test_unreserve_returns_and_clears_the_reserved_value_once(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    assert (
        api.take(job_connection, number, HOLDER, LEASE, reserved={"memory": 4})
        is not None
    )
    assert api.finish(job_connection, number, HOLDER, "succeeded")
    assert api.unreserve(job_connection, number) == {"memory": 4}
    assert _row(job_connection, number)["reserved"] is None
    assert api.unreserve(job_connection, number) is None
    assert api.unreserve(job_connection, -1) is None


def test_concurrent_unreservers_cannot_both_receive_the_reservation(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        number = _put(connection)
        assert (
            api.take(connection, number, HOLDER, LEASE, reserved={"memory": 4})
            is not None
        )
    barrier = Barrier(2)

    def unreserve() -> Any:
        with job_database.connect(lock_timeout=5000) as connection:
            barrier.wait(timeout=5)
            return api.unreserve(connection, number)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(unreserve) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    assert results.count(None) == 1
    assert {"memory": 4} in results


def test_data_put_merges_top_level_keys_and_removes_only_json_null_keys(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(
        job_connection,
        data={"keep": 1, "remove": 2, "nested": {"old": 1}, "untouched_null": None},
    )
    assert api.data_put(
        job_connection, number, {"remove": None, "nested": {"new": None}, "add": 3}
    )
    assert _row(job_connection, number)["data"] == {
        "keep": 1,
        "nested": {"new": None},
        "add": 3,
        "untouched_null": None,
    }
    assert not api.data_put(job_connection, -1, {})


def test_data_put_starts_from_an_empty_object_when_data_is_absent(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    assert api.data_put(job_connection, number, {"value": 1})
    assert _row(job_connection, number)["data"] == {"value": 1}


@pytest.mark.parametrize("patch", [None, [], "text", 1, True])
def test_data_put_refuses_a_patch_that_is_not_an_object(
    job_connection: psycopg.Connection[Any], patch: Any
) -> None:
    number = _put(job_connection)
    with pytest.raises(psycopg.Error, match="object"), job_connection.transaction():
        api.data_put(job_connection, number, patch)


def test_handle_set_opens_the_handle_and_handle_close_only_reports_an_open_handle(
    job_connection: psycopg.Connection[Any],
) -> None:
    number, _ = _running(job_connection)
    assert api.handle_set(job_connection, number, HOLDER, {"pid": 7})
    assert _row(job_connection, number)["handle"] == {"pid": 7}
    assert _row(job_connection, number)["handle_open"] is True
    assert api.handle_close(job_connection, number)
    assert _row(job_connection, number)["handle_open"] is False
    assert _row(job_connection, number)["handle"] == {"pid": 7}
    assert not api.handle_close(job_connection, number)
    assert not api.handle_close(job_connection, -1)


def test_attach_inserts_and_replaces_the_named_attachment(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    api.attach(job_connection, number, "transcript", "text/plain", b"old")
    api.attach(job_connection, number, "transcript", "application/octet-stream", b"new")
    row = job_connection.execute(
        "SELECT name, media, bytes FROM job.attachment WHERE run = %s", (number,)
    ).fetchone()
    assert row is not None
    assert row[:2] == ("transcript", "application/octet-stream")
    assert bytes(row[2]) == b"new"


def test_event_records_the_run_record_actor_and_payload(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection, thing=True)
    event = api.event(
        job_connection, number, "example.happened", "editor", {"value": 1}
    )
    assert job_connection.execute(
        "SELECT run, record, event, actor, payload FROM core.event WHERE id = %s",
        (event,),
    ).fetchone() == (number, number, "example.happened", "editor", {"value": 1})


def test_event_can_belong_to_a_run_without_a_record(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    event = api.event(job_connection, number, "example.happened", "writer")
    assert job_connection.execute(
        "SELECT run, record, payload FROM core.event WHERE id = %s", (event,)
    ).fetchone() == (number, None, None)


@pytest.mark.parametrize("missing_actor", [False, True])
def test_event_refuses_an_unknown_run_or_unregistered_actor(
    job_connection: psycopg.Connection[Any], missing_actor: bool
) -> None:
    number = _put(job_connection)
    with pytest.raises(psycopg.Error), job_connection.transaction():
        api.event(
            job_connection,
            number if missing_actor else -1,
            "example.happened",
            "unknown" if missing_actor else "writer",
        )


def test_every_writer_that_takes_an_actor_says_to_register_an_unknown_one(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _terminal(job_connection)
    calls = (
        lambda: api.put(job_connection, "example", "lane", "unknown"),
        lambda: api.retry(job_connection, number, "unknown"),
        lambda: api.event(job_connection, number, "example.happened", "unknown"),
        lambda: api.sweep(job_connection, FUTURE, "unknown"),
    )
    for call in calls:
        with (
            pytest.raises(psycopg.Error, match="Register the actor in core.actor"),
            job_connection.transaction(),
        ):
            call()
    assert api.retry(job_connection, number, "writer") > number


def test_rss_p95_interpolates_the_retained_samples_and_obeys_the_minimum_count(
    job_connection: psycopg.Connection[Any],
) -> None:
    assert api.rss_p95(job_connection, "example") is None
    for value in (0, 100):
        number, _ = _running(job_connection)
        assert api.finish(
            job_connection,
            number,
            HOLDER,
            "succeeded",
            footprint={"ru_maxrss_mb": value},
        )
    assert api.rss_p95(job_connection, "example") == pytest.approx(95)
    assert api.rss_p95(job_connection, "example", min_samples=3) is None
    assert api.rss_p95(job_connection, "example", size="other") is None


def test_sweep_removes_terminal_runs_oldest_first_up_to_its_limit(
    job_connection: psycopg.Connection[Any],
) -> None:
    first = _terminal(job_connection)
    second = _terminal(job_connection)
    live = _put(job_connection)
    assert api.sweep(job_connection, PAST, "writer") == 0
    assert api.sweep(job_connection, FUTURE, "writer", 1) == 1
    assert job_connection.execute("SELECT id FROM job.run ORDER BY id").fetchall() == [
        (second,),
        (live,),
    ]
    assert first != second


def test_sweep_removes_the_events_and_attachments_of_a_recordless_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _terminal(job_connection)
    api.event(job_connection, number, "example.happened", "writer")
    api.attach(job_connection, number, "transcript", "text/plain", b"content")
    assert api.sweep(job_connection, FUTURE, "writer") == 1
    assert job_connection.execute(
        "SELECT count(*) FROM core.event WHERE run = %s", (number,)
    ).fetchone() == (0,)
    assert job_connection.execute(
        "SELECT count(*) FROM job.attachment WHERE run = %s", (number,)
    ).fetchone() == (0,)


def test_sweep_purges_a_thing_only_when_all_its_runs_are_in_the_selected_set(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _terminal(job_connection, thing=True)
    retry = api.retry(job_connection, number, "writer")
    assert api.sweep(job_connection, FUTURE, "writer") == 0
    assert api.close(job_connection, retry, "failed")
    assert api.sweep(job_connection, FUTURE, "writer", 1) == 0
    assert api.sweep(job_connection, FUTURE, "writer", 2) == 2
    assert (
        job_connection.execute(
            "SELECT id FROM core.record WHERE id = %s", (number,)
        ).fetchone()
        is None
    )


def test_sweep_leaves_thing_runs_when_the_type_is_not_purge_enabled(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _terminal(job_connection, thing=True)
    job_connection.execute("UPDATE core.type SET purge = false WHERE slug = 'job'")
    assert api.sweep(job_connection, FUTURE, "writer") == 0
    assert _row(job_connection, number)["record"] == number


def test_sweep_skips_locked_terminal_runs(job_database: _Database) -> None:
    with job_database.connect() as connection:
        first = _terminal(connection)
        second = _terminal(connection)
    with job_database.connect() as one, job_database.connect() as two:
        one.execute("SELECT id FROM job.run WHERE id = %s FOR UPDATE", (first,))
        assert api.sweep(two, FUTURE, "writer", 1) == 1
        assert two.execute("SELECT id FROM job.run ORDER BY id").fetchall() == [
            (first,)
        ]
        assert second != first


def test_pin_sets_clears_and_compares_the_current_pin(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    assert api.pin(job_connection, number, "maple")
    assert _row(job_connection, number)["target_host"] == "maple"
    assert not api.pin(job_connection, number, "cedar")
    assert not api.pin(job_connection, number, None, was="cedar")
    assert api.pin(job_connection, number, None, was="maple")
    assert _row(job_connection, number)["target_host"] is None
    assert not api.pin(job_connection, -1, "maple")


def test_pin_leaves_terminal_runs_unchanged(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _terminal(job_connection)
    before = _row(job_connection, number)
    assert not api.pin(job_connection, number, "maple")
    assert _row(job_connection, number) == before


def test_core_purge_removes_thing_runs_and_nulls_other_runs_parent_pointers(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _terminal(job_connection, thing=True)
    retry = api.retry(job_connection, number, "writer")
    child = _put(job_connection, parent=number)
    job_connection.execute(
        "SELECT core.purge(ARRAY[%s]::bigint[], 'writer')", (number,)
    )
    assert (
        job_connection.execute(
            "SELECT id FROM job.run WHERE id = ANY(%s::bigint[])", ([number, retry],)
        ).fetchall()
        == []
    )
    assert _row(job_connection, child)["parent"] is None


def test_put_refuses_to_loop_on_a_winner_invisible_to_a_repeatable_read_snapshot(
    job_database: _Database,
) -> None:
    with job_database.connect() as stale, job_database.connect() as winner:
        stale.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        stale.execute("SELECT count(*) FROM job.run")
        _put(winner, idem_key="snapshot", thing=True)
        winner.commit()
        with (
            pytest.raises(psycopg.errors.SerializationFailure, match="READ COMMITTED"),
            stale.transaction(),
        ):
            api.put(stale, "example", "lane", "writer", idem_key="snapshot", thing=True)
        assert stale.execute("SELECT count(*) FROM core.record").fetchone() == (0,)


def test_retry_refuses_to_loop_on_a_successor_invisible_to_a_repeatable_read_snapshot(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        number = _terminal(connection, thing=True)
    with job_database.connect() as stale, job_database.connect() as winner:
        stale.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        stale.execute("SELECT count(*) FROM job.run")
        api.retry(winner, number, "writer")
        winner.commit()
        with (
            pytest.raises(psycopg.errors.SerializationFailure, match="READ COMMITTED"),
            stale.transaction(),
        ):
            api.retry(stale, number, "writer")


def test_wrappers_leave_rollback_to_the_caller(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection, thing=True)
    assert api.take(job_connection, number, HOLDER, LEASE) is not None
    assert (
        api.result(job_connection, number, HOLDER, "job_result", "writer") is not None
    )
    assert api.finish(job_connection, number, HOLDER, "succeeded")
    job_connection.rollback()
    assert job_connection.execute("SELECT count(*) FROM job.run").fetchone() == (0,)
    assert job_connection.execute(
        "SELECT count(*) FROM core.record WHERE type = 'job'"
    ).fetchone() == (0,)


def test_no_function_of_the_module_names_the_event_table(
    job_connection: psycopg.Connection[Any],
) -> None:
    rows = job_connection.execute(
        "SELECT p.proname FROM pg_catalog.pg_proc AS p"
        " WHERE p.pronamespace = 'job'::regnamespace"
        r" AND p.prosrc ~ 'core\.event\M(?!_)' ORDER BY 1"
    ).fetchall()
    assert rows == []

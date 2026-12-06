"""Run selection, row locks, aggregates and priority changes on scratch databases."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import FrozenInstanceError, asdict, fields
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any, get_args

import psycopg
import pytest
from mcp_dispatch_pg import Holder
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from precis import jobrun as api
from precis.testing import jobrun as _fixtures

_Database = _fixtures._Database
job_database = _fixtures.job_database
job_connection = _fixtures.job_connection

HOLDER = Holder("maple", "worker", "first")
LEASE = timedelta(minutes=5)
T0 = datetime(2000, 1, 1, tzinfo=UTC)
T1 = datetime(2001, 1, 1, tzinfo=UTC)
T2 = datetime(2002, 1, 1, tzinfo=UTC)
T3 = datetime(2003, 1, 1, tzinfo=UTC)


def _put(connection: psycopg.Connection[Any], **kwargs: Any) -> int:
    number, created = api.put(
        connection,
        kwargs.pop("job_type", "example"),
        kwargs.pop("executor", "lane"),
        "writer",
        **kwargs,
    )
    assert created
    return number


def _set(connection: psycopg.Connection[Any], number: int, **values: Any) -> None:
    assignments = sql.SQL(", ").join(
        sql.SQL("{} = %s").format(sql.Identifier(column)) for column in values
    )
    parameters = [
        Jsonb(value) if isinstance(value, dict) else value for value in values.values()
    ]
    connection.execute(
        sql.SQL("UPDATE job.run SET {} WHERE id = %s").format(assignments),
        (*parameters, number),
    )


def _set_holder(
    connection: psycopg.Connection[Any], number: int, holder: Holder
) -> None:
    connection.execute(
        "UPDATE job.run SET claimed_by = ROW(%s, %s, %s)::core.holder WHERE id = %s",
        (holder.host, holder.process, holder.boot, number),
    )


def _pair(
    connection: psycopg.Connection[Any], column: str, match: Any, other: Any
) -> tuple[int, int]:
    one, two = _put(connection), _put(connection)
    _set(connection, one, **{column: match})
    _set(connection, two, **{column: other})
    return one, two


def _ids(runs: list[api.Run]) -> list[int]:
    return [run.id for run in runs]


def _number(run: api.Run | None) -> int:
    assert run is not None
    return run.id


def test_for_host_includes_matching_pins_and_unpinned_runs(
    job_connection: psycopg.Connection[Any],
) -> None:
    here = _put(job_connection, target_host="maple")
    _put(job_connection, target_host="cedar")
    unpinned = _put(job_connection)
    assert _ids(
        api.runs(job_connection, api.Where(for_host="maple"), order="oldest")
    ) == [
        here,
        unpinned,
    ]


def test_priority_changes_all_live_runs_and_leaves_ended_runs_alone(
    job_connection: psycopg.Connection[Any],
) -> None:
    numbers = {state: _put(job_connection) for state in api.LIVE + api.TERMINAL}
    for state, number in numbers.items():
        _set(job_connection, number, state=state)
    assert api.prio(job_connection, tuple(numbers.values()), 2) == len(api.LIVE)
    rows = job_connection.execute("SELECT id, prio FROM job.run").fetchall()
    assert dict(rows) == {
        number: 2 if state in api.LIVE else 5 for state, number in numbers.items()
    }


def test_priority_counts_each_matching_number_once_and_skips_unknown_numbers(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    assert api.prio(job_connection, [number, number, -1], 2) == 1
    assert api.prio(job_connection, [number], 2) == 1
    assert api.prio(job_connection, [-1], 2) == 0
    assert api.prio(job_connection, [], 2) == 0


@pytest.mark.parametrize("numbers,priority", [(None, 2), ([None], 2), ([], None)])
def test_priority_refuses_nulls_with_an_instruction_to_pass_nonnull_values(
    job_connection: psycopg.Connection[Any], numbers: Any, priority: Any
) -> None:
    with (
        pytest.raises(psycopg.Error, match="Pass.*nonnull"),
        job_connection.transaction(),
    ):
        api.prio(job_connection, numbers, priority)


def test_raising_a_runs_priority_moves_it_before_older_candidates(
    job_connection: psycopg.Connection[Any],
) -> None:
    older, raised = _put(job_connection), _put(job_connection)
    assert api.prio(job_connection, [raised], 1) == 1
    assert _ids(api.candidates(job_connection, "lane", "maple", 2)) == [raised, older]


def test_get_returns_every_column_and_decodes_the_holder(
    job_connection: psycopg.Connection[Any],
) -> None:
    parent = _put(job_connection, thing=True)
    number = _put(
        job_connection,
        thing=True,
        parent=parent,
        params={"input": [1]},
        requires={"memory": 3},
        origin="human",
        target_host="maple",
        share_key="shared",
        prio=2,
        score=3.5,
        idem_key="every-column",
        deadline=T3,
        data={"scratch": True},
    )
    assert api.take(job_connection, number, HOLDER, LEASE, {"host": "maple"}, "exit")
    _set(
        job_connection,
        number,
        attempt=2,
        retry_of=parent,
        queued_at=T0,
        due_at=T1,
        wake={"kind": "signal"},
        claimed_at=T1,
        lease_until=T3,
        reclaims=3,
        handle={"pid": 7},
        handle_open=True,
        started_at=T1,
        finished_at=T2,
        error="detail",
        footprint={"ru_maxrss_mb": 7},
        summary="done",
        created_at=T0,
    )
    run = api.get(job_connection, number)
    assert run is not None
    assert run.claimed_by == HOLDER
    with job_connection.cursor(row_factory=dict_row) as cursor:
        expected = cursor.execute(
            "SELECT r.* FROM job.run AS r WHERE id = %s", (number,)
        ).fetchone()
    assert expected is not None
    actual = asdict(run)
    actual.pop("claimed_by")
    expected.pop("claimed_by")
    assert actual == expected
    assert {field.name for field in fields(api.Run)} == set(actual) | {"claimed_by"}


def test_get_returns_none_for_an_unknown_number(
    job_connection: psycopg.Connection[Any],
) -> None:
    assert api.get(job_connection, -1) is None


def test_get_reads_a_run_while_another_transaction_holds_its_row(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        number = _put(connection)
    with job_database.connect() as one, job_database.connect(lock_timeout=100) as two:
        assert api.hold(one, number) is not None
        assert api.get(two, number) is not None


@pytest.mark.parametrize("read", [api.hold, api.try_hold], ids=["hold", "try_hold"])
@pytest.mark.parametrize("end", ["commit", "rollback"])
def test_holding_reads_keep_the_row_locked_until_the_callers_transaction_ends(
    job_database: _Database, read: Callable[..., Any], end: str
) -> None:
    with job_database.connect() as connection:
        number = _put(connection)
    with job_database.connect() as one, job_database.connect(lock_timeout=100) as two:
        assert read(one, number).id == number
        assert api.try_hold(two, number) is None
        assert _number(api.get(two, number)) == number
        getattr(one, end)()
        assert _number(api.try_hold(two, number)) == number


def test_hold_waits_for_another_transactions_lock_and_then_returns_the_run(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        number = _put(connection)
    barrier = Barrier(2)

    def wait_for_row() -> api.Run | None:
        with job_database.connect(lock_timeout=3000) as connection:
            barrier.wait(timeout=5)
            return api.hold(connection, number)

    with job_database.connect() as one, ThreadPoolExecutor(max_workers=1) as executor:
        assert api.hold(one, number) is not None
        future = executor.submit(wait_for_row)
        try:
            barrier.wait(timeout=5)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)
        finally:
            one.commit()
        assert _number(future.result(timeout=5)) == number


def test_holding_reads_return_none_for_an_unknown_number(
    job_connection: psycopg.Connection[Any],
) -> None:
    assert api.hold(job_connection, -1) is None
    assert api.try_hold(job_connection, -1) is None


def test_runs_filters_by_ids(job_connection: psycopg.Connection[Any]) -> None:
    match, _ = _put(job_connection), _put(job_connection)
    assert _ids(api.runs(job_connection, api.Where(ids=(match,)))) == [match]


def test_runs_filters_after_an_id_exclusively(
    job_connection: psycopg.Connection[Any],
) -> None:
    numbers = [_put(job_connection) for _ in range(3)]
    assert _ids(api.runs(job_connection, api.Where(after=numbers[1]))) == numbers[2:]
    assert _ids(api.runs(job_connection, api.Where(after=0), order="oldest")) == numbers


@pytest.mark.parametrize("sequence", [False, True], ids=["scalar", "sequence"])
def test_runs_filters_by_record(
    job_connection: psycopg.Connection[Any], sequence: bool
) -> None:
    match, _ = _put(job_connection, thing=True), _put(job_connection, thing=True)
    value: Any = (match,) if sequence else match
    assert _ids(api.runs(job_connection, api.Where(record=value))) == [match]


@pytest.mark.parametrize("sequence", [False, True], ids=["scalar", "sequence"])
def test_runs_filters_by_parent(
    job_connection: psycopg.Connection[Any], sequence: bool
) -> None:
    parent, other = _put(job_connection, thing=True), _put(job_connection, thing=True)
    match, _ = _pair(job_connection, "parent", parent, other)
    value: Any = [parent] if sequence else parent
    assert _ids(api.runs(job_connection, api.Where(parent=value))) == [match]


@pytest.mark.parametrize("sequence", [False, True], ids=["scalar", "sequence"])
def test_runs_filters_by_job_type(
    job_connection: psycopg.Connection[Any], sequence: bool
) -> None:
    match, _ = _pair(job_connection, "job_type", "chosen", "other")
    value: Any = ["chosen"] if sequence else "chosen"
    assert _ids(api.runs(job_connection, api.Where(job_type=value))) == [match]


def test_runs_filters_by_executor(job_connection: psycopg.Connection[Any]) -> None:
    match, _ = _pair(job_connection, "executor", "chosen", "other")
    assert _ids(api.runs(job_connection, api.Where(executor="chosen"))) == [match]


def test_runs_filters_by_target_host(job_connection: psycopg.Connection[Any]) -> None:
    match, _ = _pair(job_connection, "target_host", "maple", "cedar")
    assert _ids(api.runs(job_connection, api.Where(target_host="maple"))) == [match]


def test_runs_filters_by_states(job_connection: psycopg.Connection[Any]) -> None:
    match, _ = _pair(job_connection, "state", "queued", "yielded")
    assert _ids(api.runs(job_connection, api.Where(states=["queued"]))) == [match]


def test_runs_filters_by_idempotency_key(
    job_connection: psycopg.Connection[Any],
) -> None:
    match, _ = _pair(job_connection, "idem_key", "chosen", "other")
    assert _ids(api.runs(job_connection, api.Where(idem_key="chosen"))) == [match]


def test_runs_filters_by_idempotency_prefix(
    job_connection: psycopg.Connection[Any],
) -> None:
    match, _ = _pair(job_connection, "idem_key", "prefix:child", "other:child")
    assert _ids(api.runs(job_connection, api.Where(idem_prefix="prefix:"))) == [match]


@pytest.mark.parametrize(
    "prefix,other", [("a%", "anything"), ("a_", "ab"), ("a!", "a"), ("a\\", "a")]
)
def test_idempotency_prefix_treats_pattern_and_escape_characters_as_letters(
    job_connection: psycopg.Connection[Any], prefix: str, other: str
) -> None:
    match, _ = _pair(job_connection, "idem_key", prefix + "child", other + "child")
    assert _ids(api.runs(job_connection, api.Where(idem_prefix=prefix))) == [match]


def test_runs_filters_by_origin(job_connection: psycopg.Connection[Any]) -> None:
    match, _ = _pair(job_connection, "origin", "human", "agent")
    assert _ids(api.runs(job_connection, api.Where(origin="human"))) == [match]


def test_runs_filters_by_share_key(job_connection: psycopg.Connection[Any]) -> None:
    match, _ = _pair(job_connection, "share_key", "chosen", "other")
    assert _ids(api.runs(job_connection, api.Where(share_key="chosen"))) == [match]


@pytest.mark.parametrize("sequence", [False, True], ids=["scalar", "sequence"])
def test_runs_filters_by_holder_host(
    job_connection: psycopg.Connection[Any], sequence: bool
) -> None:
    match, other = _put(job_connection), _put(job_connection)
    _set_holder(job_connection, match, HOLDER)
    _set_holder(job_connection, other, Holder("cedar", HOLDER.process, HOLDER.boot))
    value: Any = [HOLDER.host] if sequence else HOLDER.host
    assert _ids(api.runs(job_connection, api.Where(holder_host=value))) == [match]


def test_runs_filters_by_holder_process(
    job_connection: psycopg.Connection[Any],
) -> None:
    match, other = _put(job_connection), _put(job_connection)
    _set_holder(job_connection, match, HOLDER)
    _set_holder(job_connection, other, Holder(HOLDER.host, "other", HOLDER.boot))
    assert _ids(api.runs(job_connection, api.Where(holder_process=HOLDER.process))) == [
        match
    ]


@pytest.mark.parametrize("state", ["running", "cancel_requested"])
def test_dead_leases_include_expired_and_restarted_holders_and_live_leases_include_neither(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    expired, restarted, live, unheld, terminal = [
        _put(job_connection) for _ in range(5)
    ]
    assert api.take(job_connection, expired, HOLDER, timedelta(seconds=-1))
    old = Holder("cedar", "worker", "first")
    assert api.take(job_connection, restarted, old, LEASE)
    job_connection.execute(
        "SELECT core.holder_beat(ROW(%s, %s, %s)::core.holder)",
        (old.host, old.process, "second"),
    )
    assert api.take(job_connection, live, HOLDER, LEASE)
    for number in (expired, restarted, live):
        _set(job_connection, number, state=state)
    _set(job_connection, unheld, state=state, lease_until=T0)
    _set_holder(job_connection, terminal, HOLDER)
    _set(job_connection, terminal, state="succeeded", lease_until=T0)
    assert _ids(api.runs(job_connection, api.Where(lease="dead"), order="oldest")) == [
        expired,
        restarted,
    ]
    assert _ids(api.runs(job_connection, api.Where(lease="live"))) == [live]


@pytest.mark.parametrize("value", [False, True])
def test_runs_filters_by_handle_open_including_false(
    job_connection: psycopg.Connection[Any], value: bool
) -> None:
    match, _ = _pair(job_connection, "handle_open", value, not value)
    assert _ids(api.runs(job_connection, api.Where(handle_open=value))) == [match]


def test_runs_filters_by_reserved_host(job_connection: psycopg.Connection[Any]) -> None:
    match, _ = _pair(job_connection, "reserved", {"host": "maple"}, {"host": "cedar"})
    assert _ids(api.runs(job_connection, api.Where(reserved_host="maple"))) == [match]


def test_runs_filters_by_wake_kind(job_connection: psycopg.Connection[Any]) -> None:
    match, _ = _pair(job_connection, "wake", {"kind": "signal"}, {"kind": "time"})
    assert _ids(api.runs(job_connection, api.Where(wake_kind="signal"))) == [match]


def test_runs_filters_by_params_containment(
    job_connection: psycopg.Connection[Any],
) -> None:
    match, _ = _pair(
        job_connection,
        "params",
        {"nested": {"x": 1, "y": 2}},
        {"nested": {"x": 2, "y": 2}},
    )
    assert _ids(api.runs(job_connection, api.Where(params={"nested": {"x": 1}}))) == [
        match
    ]


def test_runs_filters_by_data_containment(
    job_connection: psycopg.Connection[Any],
) -> None:
    match, _ = _pair(
        job_connection,
        "data",
        {"nested": {"x": 1, "y": 2}},
        {"nested": {"x": 2, "y": 2}},
    )
    assert _ids(api.runs(job_connection, api.Where(data={"nested": {"x": 1}}))) == [
        match
    ]


@pytest.mark.parametrize("column", get_args(api.Time))
def test_since_includes_its_boundary_on_the_named_time_column(
    job_connection: psycopg.Connection[Any], column: Any
) -> None:
    match, other = _put(job_connection), _put(job_connection)
    for number in (match, other):
        _set(job_connection, number, **dict.fromkeys(get_args(api.Time), T0))
    _set(job_connection, match, **{column: T1})
    assert _ids(api.runs(job_connection, api.Where(time=column, since=T1))) == [match]


@pytest.mark.parametrize("column", get_args(api.Time))
def test_until_excludes_its_boundary_on_the_named_time_column(
    job_connection: psycopg.Connection[Any], column: Any
) -> None:
    match, other = _put(job_connection), _put(job_connection)
    for number in (match, other):
        _set(job_connection, number, **dict.fromkeys(get_args(api.Time), T2))
    _set(job_connection, match, **{column: T0})
    _set(job_connection, other, **{column: T1})
    assert _ids(api.runs(job_connection, api.Where(time=column, until=T1))) == [match]


def test_two_where_fields_combine_with_and(
    job_connection: psycopg.Connection[Any],
) -> None:
    match = _put(job_connection, job_type="chosen", executor="chosen")
    _put(job_connection, job_type="other", executor="chosen")
    _put(job_connection, job_type="chosen", executor="other")
    assert _ids(
        api.runs(job_connection, api.Where(job_type="chosen", executor="chosen"))
    ) == [match]


@pytest.mark.parametrize(
    "field", ["ids", "record", "parent", "job_type", "states", "holder_host"]
)
def test_an_empty_where_sequence_matches_nothing(
    job_connection: psycopg.Connection[Any], field: str
) -> None:
    _put(job_connection)
    filters: dict[str, Any] = {field: []}
    assert api.runs(job_connection, api.Where(**filters)) == []


@pytest.mark.parametrize("order", get_args(api.Order))
def test_runs_uses_each_enumerated_order(
    job_connection: psycopg.Connection[Any], order: Any
) -> None:
    a, b, c, d = [_put(job_connection) for _ in range(4)]
    for number, priority, queued, finished in (
        (a, 2, T0, T1),
        (b, 1, T1, T2),
        (c, 1, T0, T2),
        (d, 1, T0, None),
    ):
        _set(
            job_connection,
            number,
            prio=priority,
            queued_at=queued,
            finished_at=finished,
        )
    expected = {
        "newest": [d, c, b, a],
        "oldest": [a, b, c, d],
        "queue": [c, d, b, a],
        "finished": [c, b, a, d],
    }
    assert (
        _ids(api.runs(job_connection, api.Where(executor="lane"), order=order))
        == expected[order]
    )


def test_runs_limits_the_result_and_accepts_an_unfiltered_listing_with_a_limit(
    job_connection: psycopg.Connection[Any],
) -> None:
    a, b, c = [_put(job_connection) for _ in range(3)]
    assert _ids(api.runs(job_connection, api.Where(), limit=2)) == [c, b]
    assert _ids(
        api.runs(job_connection, api.Where(executor="lane"), order="oldest", limit=1)
    ) == [a]
    assert api.runs(job_connection, api.Where(), limit=0) == []


def test_pick_returns_the_oldest_matching_runs_first(
    job_connection: psycopg.Connection[Any],
) -> None:
    a, b, _ = [_put(job_connection) for _ in range(3)]
    assert _ids(api.pick(job_connection, api.Where(executor="lane"), limit=2)) == [a, b]
    assert api.pick(job_connection, api.Where(executor="lane"), limit=0) == []


def test_pick_skips_another_transactions_rows_and_counts_only_the_rows_returned(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        a, b, c, d, e = [_put(connection) for _ in range(5)]
    where = api.Where(executor="lane")
    with (
        job_database.connect(lock_timeout=100) as one,
        job_database.connect(lock_timeout=100) as two,
    ):
        assert _ids(api.pick(one, where, limit=2)) == [a, b]
        assert _ids(api.pick(two, where, limit=2)) == [c, d]
        assert _ids(api.pick(one, where, limit=5)) == [a, b, e]
        two.commit()
        assert _ids(api.pick(one, where, limit=5)) == [a, b, c, d, e]


def test_count_without_grouping_returns_exactly_one_row_on_an_empty_table(
    job_connection: psycopg.Connection[Any],
) -> None:
    assert api.count(job_connection, api.Where()) == [
        api.Count((), 0, None, None, None)
    ]


def test_count_without_grouping_counts_every_match_in_one_row(
    job_connection: psycopg.Connection[Any],
) -> None:
    _put(job_connection)
    _put(job_connection)
    rows = api.count(job_connection, api.Where())
    assert len(rows) == 1
    assert rows[0].key == ()
    assert rows[0].n == 2
    assert api.count(job_connection, api.Where(ids=[])) == [
        api.Count((), 0, None, None, None)
    ]


@pytest.mark.parametrize("column", get_args(api.By))
def test_count_groups_by_each_enumerated_column(
    job_connection: psycopg.Connection[Any], column: Any
) -> None:
    a, b, c = [_put(job_connection, thing=True) for _ in range(3)]
    if column in ("parent", "record"):
        first: Any = a
        second: Any = c
        if column == "record":
            _set(job_connection, b, attempt=2)
    elif column == "state":
        first, second = "queued", "yielded"
    elif column == "origin":
        first, second = "human", "agent"
    else:
        first, second = "chosen", "other"
    for number, value in ((a, first), (b, first), (c, second)):
        if column == "holder_host":
            _set_holder(job_connection, number, Holder(value, "worker", "first"))
        elif column == "holder_process":
            _set_holder(job_connection, number, Holder("maple", value, "first"))
        else:
            _set(job_connection, number, **{column: value})
    rows = api.count(job_connection, api.Where(ids=[a, b, c]), by=(column,))
    assert {row.key: row.n for row in rows} == {(first,): 2, (second,): 1}


def test_count_preserves_the_requested_order_of_two_grouping_columns(
    job_connection: psycopg.Connection[Any],
) -> None:
    _put(job_connection, executor="one", job_type="alpha")
    _put(job_connection, executor="one", job_type="alpha")
    _put(job_connection, executor="two", job_type="alpha")
    _put(job_connection, executor="one", job_type="beta")
    rows = api.count(job_connection, api.Where(), by=("job_type", "executor"))
    assert {row.key: row.n for row in rows} == {
        ("alpha", "one"): 2,
        ("alpha", "two"): 1,
        ("beta", "one"): 1,
    }


def test_count_reports_the_oldest_queue_time_and_newest_claim_and_finish_times_in_each_group(
    job_connection: psycopg.Connection[Any],
) -> None:
    a, b, c = [_put(job_connection) for _ in range(3)]
    _set(job_connection, a, queued_at=T2, claimed_at=T1, finished_at=T2)
    _set(job_connection, b, queued_at=T1, claimed_at=T3, finished_at=T1)
    _set(job_connection, c, queued_at=T3, claimed_at=None, finished_at=None)
    assert api.count(job_connection, api.Where(), by=("executor",)) == [
        api.Count(("lane",), 3, T1, T3, T2)
    ]


def test_count_keeps_null_group_keys_and_returns_no_groups_when_nothing_matches(
    job_connection: psycopg.Connection[Any],
) -> None:
    _put(job_connection)
    _put(job_connection, target_host="maple")
    assert [
        row.key for row in api.count(job_connection, api.Where(), by=("target_host",))
    ] == [(None,), ("maple",)]
    assert api.count(job_connection, api.Where(ids=[]), by=("executor",)) == []


def test_history_returns_only_the_given_runs_with_all_event_fields_in_id_order(
    job_connection: psycopg.Connection[Any],
) -> None:
    one, two, other = (
        _put(job_connection, thing=True),
        _put(job_connection),
        _put(job_connection),
    )
    a = api.event(job_connection, two, "example.first", "writer", {"value": 1})
    api.event(job_connection, other, "example.other", "writer")
    b = api.event(job_connection, one, "example.second", "editor")
    rows = api.history(job_connection, (one, two, one, -1))
    assert [row.id for row in rows] == [a, b]
    assert [row.run for row in rows] == [two, one]
    assert [row.record for row in rows] == [None, one]
    assert [row.event for row in rows] == ["example.first", "example.second"]
    assert [row.actor for row in rows] == ["writer", "editor"]
    assert [row.payload for row in rows] == [{"value": 1}, None]
    assert all(row.at.tzinfo is not None for row in rows)


def test_history_filters_event_names(job_connection: psycopg.Connection[Any]) -> None:
    number = _put(job_connection)
    chosen = api.event(job_connection, number, "chosen", "writer")
    api.event(job_connection, number, "other", "writer")
    assert [
        row.id for row in api.history(job_connection, [number], names=["chosen"])
    ] == [chosen]
    assert api.history(job_connection, [number], names=[]) == []
    assert api.history(job_connection, []) == []


def test_history_keeps_the_newest_events_per_run_and_returns_them_oldest_first(
    job_connection: psycopg.Connection[Any],
) -> None:
    one, two = _put(job_connection), _put(job_connection)
    api.event(job_connection, one, "example", "writer")
    a = api.event(job_connection, two, "example", "writer")
    b = api.event(job_connection, one, "example", "writer")
    c = api.event(job_connection, two, "example", "writer")
    d = api.event(job_connection, one, "example", "writer")
    assert [row.id for row in api.history(job_connection, [one, two], newest=2)] == [
        a,
        b,
        c,
        d,
    ]
    assert api.history(job_connection, [one, two], newest=0) == []


def test_history_filters_names_before_taking_the_newest_events(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    chosen = api.event(job_connection, number, "chosen", "writer")
    api.event(job_connection, number, "other", "writer")
    assert [
        row.id
        for row in api.history(job_connection, [number], names=["chosen"], newest=1)
    ] == [chosen]


def _finish_sample(
    connection: psycopg.Connection[Any], job_type: str, size: str | None, sample: int
) -> None:
    number = _put(
        connection,
        job_type=job_type,
        data=None if size is None else {"size": {"name": "batch", "value": size}},
    )
    assert api.take(connection, number, HOLDER, LEASE)
    assert api.finish(
        connection, number, HOLDER, "succeeded", footprint={"ru_maxrss_mb": sample}
    )


def test_footprints_returns_each_type_and_size_with_percentiles_of_finish_samples(
    job_connection: psycopg.Connection[Any],
) -> None:
    assert api.footprints(job_connection) == []
    for job_type, size, samples in (
        ("alpha", None, (0, 100)),
        ("alpha", "small", (20, 40)),
        ("beta", "small", (7,)),
    ):
        for sample in samples:
            _finish_sample(job_connection, job_type, size, sample)
    rows = api.footprints(job_connection)
    assert [(row.job_type, row.size, row.n, row.kept) for row in rows] == [
        ("alpha", "", 2, 2),
        ("alpha", "batch=small", 2, 2),
        ("beta", "batch=small", 1, 1),
    ]
    for row, expected in zip(rows, ((50, 95), (30, 39), (7, 7)), strict=True):
        assert (row.p50, row.p95) == pytest.approx(expected)
    assert api.footprints(job_connection, "alpha") == rows[:2]
    assert api.footprints(job_connection, "missing") == []


def test_footprints_distinguishes_all_observations_from_the_retained_samples(
    job_connection: psycopg.Connection[Any],
) -> None:
    for sample in range(205):
        _finish_sample(job_connection, "alpha", None, sample)
    (row,) = api.footprints(job_connection)
    assert (row.n, row.kept) == (205, 200)
    assert row.p50 == pytest.approx(104.5)
    assert row.p95 == pytest.approx(194.05)


def test_footprints_keeps_rows_with_no_retained_samples_and_null_percentiles(
    job_connection: psycopg.Connection[Any],
) -> None:
    job_connection.execute("INSERT INTO job.footprint (job_type) VALUES ('empty')")
    assert api.footprints(job_connection) == [
        api.Footprint("empty", "", 0, 0, None, None)
    ]


def test_every_read_works_with_only_pg_catalog_on_the_session_search_path(
    job_connection: psycopg.Connection[Any],
) -> None:
    assert job_connection.execute("SHOW search_path").fetchone() == ("pg_catalog",)
    number = _put(job_connection)
    event = api.event(job_connection, number, "example", "writer")
    _finish_sample(job_connection, "alpha", None, 7)
    assert _number(api.get(job_connection, number)) == number
    assert _number(api.hold(job_connection, number)) == number
    assert _number(api.try_hold(job_connection, number)) == number
    assert _ids(api.runs(job_connection, api.Where(ids=[number]))) == [number]
    assert _ids(api.pick(job_connection, api.Where(ids=[number]), limit=1)) == [number]
    assert api.count(job_connection, api.Where(ids=[number]))[0].n == 1
    assert [row.id for row in api.history(job_connection, [number])] == [event]
    assert api.footprints(job_connection)[0].job_type == "alpha"


class _NoStatements:
    def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("validation must refuse before sending a statement")


def _select(read: Callable[..., Any], connection: Any, where: api.Where) -> Any:
    if read is api.pick:
        return read(connection, where, limit=1)
    return read(connection, where)


@pytest.mark.parametrize("read", [api.runs, api.pick, api.count])
@pytest.mark.parametrize(
    "field,allowed",
    [
        ("states", api.LIVE + api.TERMINAL),
        ("lease", ("live", "dead")),
        ("time", get_args(api.Time)),
    ],
)
def test_invalid_where_enumerations_name_the_allowed_values_without_sending_a_statement(
    read: Callable[..., Any], field: str, allowed: tuple[str, ...]
) -> None:
    value: Any = ["unknown"] if field == "states" else "unknown"
    with pytest.raises(ValueError) as error:
        _select(read, _NoStatements(), api.Where(**{field: value}))
    assert all(option in str(error.value) for option in allowed)


def test_invalid_orders_name_the_allowed_values_without_sending_a_statement() -> None:
    bad: Any = "unknown"
    with pytest.raises(ValueError) as error:
        api.runs(_NoStatements(), api.Where(), order=bad, limit=1)  # type: ignore[arg-type]
    assert all(option in str(error.value) for option in get_args(api.Order))


def test_invalid_group_columns_name_the_allowed_values_without_sending_a_statement() -> (
    None
):
    bad: Any = ["unknown"]
    with pytest.raises(ValueError) as error:
        api.count(_NoStatements(), api.Where(), by=bad)  # type: ignore[arg-type]
    assert all(option in str(error.value) for option in get_args(api.By))


def test_runs_refuses_an_unset_where_without_a_limit_before_sending_a_statement() -> (
    None
):
    with pytest.raises(ValueError, match="filter.*limit"):
        api.runs(_NoStatements(), api.Where())  # type: ignore[arg-type]


def test_pick_refuses_an_unset_where_before_sending_a_statement() -> None:
    with pytest.raises(ValueError, match="filter"):
        api.pick(_NoStatements(), api.Where(), limit=1)  # type: ignore[arg-type]


def test_selecting_a_time_column_without_a_bound_does_not_make_an_unset_where_filtered() -> (
    None
):
    with pytest.raises(ValueError, match="filter"):
        api.pick(_NoStatements(), api.Where(time="finished_at"), limit=1)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "call",
    [
        lambda c: api.runs(c, api.Where(), limit=-1),
        lambda c: api.pick(c, api.Where(ids=[1]), limit=-1),
        lambda c: api.history(c, [1], newest=-1),
    ],
)
def test_negative_limits_are_refused_before_sending_a_statement(
    call: Callable[[Any], Any],
) -> None:
    with pytest.raises(ValueError, match="nonnegative"):
        call(_NoStatements())


class _Statements:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, query: str, values: tuple[Any, ...]) -> _Statements:
        self.calls.append((query, values))
        return self

    def fetchall(self) -> list[Any]:
        return []


@pytest.mark.parametrize(
    "call",
    [
        lambda c: api.get(c, 1),
        lambda c: api.hold(c, 1),
        lambda c: api.try_hold(c, 1),
        lambda c: api.runs(c, api.Where(ids=[1])),
        lambda c: api.pick(c, api.Where(ids=[1]), limit=1),
        lambda c: api.count(c, api.Where()),
        lambda c: api.history(c, [1]),
        lambda c: api.footprints(c),
    ],
)
def test_each_read_sends_exactly_one_statement_and_needs_no_transaction_api(
    call: Callable[[Any], Any],
) -> None:
    connection = _Statements()
    call(connection)
    assert len(connection.calls) == 1


def test_filter_values_are_parameters_and_never_part_of_the_statement_text() -> None:
    connection: Any = _Statements()
    literal = "literal'_; SELECT anything --"
    api.runs(
        connection,
        api.Where(
            job_type=literal, executor=literal, params={"key": literal}, since=T0
        ),
    )
    query, values = connection.calls[0]
    assert literal not in query
    assert [literal] in values
    assert literal in values
    assert T0 in values


def test_history_can_use_the_existing_run_index_without_an_additional_index(
    job_connection: psycopg.Connection[Any],
) -> None:
    number = _put(job_connection)
    api.event(job_connection, number, "example", "writer")
    other = _put(job_connection)
    job_connection.execute(
        "INSERT INTO core.event (run, event, actor) "
        "SELECT %s, 'other', 'writer' FROM pg_catalog.generate_series(1, 1000)",
        (other,),
    )
    job_connection.execute("ANALYZE core.event")
    captured: Any = _Statements()
    api.history(captured, [number], newest=1)
    query, values = captured.calls[0]
    job_connection.execute("SET LOCAL enable_seqscan = off")
    plan = job_connection.execute("EXPLAIN " + query, values).fetchall()
    assert "event_run_idx" in "\n".join(row[0] for row in plan)


def test_where_is_frozen_and_the_state_sets_cover_the_thirteen_schema_states() -> None:
    where = api.Where()
    with pytest.raises(FrozenInstanceError):
        setattr(where, "executor", "changed")
    assert len(api.LIVE) == 9
    assert len(api.TERMINAL) == 4
    assert set(api.LIVE).isdisjoint(api.TERMINAL)

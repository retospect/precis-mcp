"""Claim passes over real job.run rows in caller-owned transactions."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Holder
from psycopg.pq import TransactionStatus

import precis_jobrun as native
from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.workers.claim_order import Policy
from precis.workers.claim_runs import Admission, Claimed, Limits, claim_runs

job_database = fixtures.job_database
job_connection = fixtures.job_connection
NOW = datetime(2020, 1, 1, tzinfo=UTC)
PAST = datetime(2000, 1, 1, tzinfo=UTC)
FUTURE = datetime(2099, 1, 1, tzinfo=UTC)
HOLDER = Holder("maple", "worker", "first")
LEASE = timedelta(minutes=5)


def _policy(**changes: Any) -> Policy:
    return replace(
        Policy(
            class_rank=True,
            age_step_s=0,
            class_age_s=3600,
            factory_types=frozenset(),
            release_types=frozenset(),
            lane_weights={},
            eligible_lanes=frozenset(),
            host_count={},
            warm_model={},
            default_host="maple",
            background_every=100,
            charge_s=1,
            requires=lambda run: {},
            model=lambda run: None,
        ),
        **changes,
    )


@dataclass
class _Calls:
    paused: list[list[int]] = field(default_factory=list)
    rechecked: list[list[int]] = field(default_factory=list)
    admitted: list[tuple[jobrun.Run, bool]] = field(default_factory=list)
    refunded: list[tuple[jobrun.Run, Any]] = field(default_factory=list)
    serialized: list[str] = field(default_factory=list)


def _claim(
    connection: psycopg.Connection[Any], calls: _Calls | None = None, **changes: Any
) -> Claimed:
    calls = calls if calls is not None else _Calls()
    paused_callback = changes.pop("paused", lambda runs: ())
    admit_callback = changes.pop("admit", lambda run, reclaimed: Admission())
    refund_callback = changes.pop("refund", lambda run, reserved: None)
    serialize_callback = changes.pop("serialize", lambda name: True)

    def paused(runs: Sequence[jobrun.Run]) -> Any:
        calls.paused.append([run.id for run in runs])
        return paused_callback(runs)

    def recheck(runs: Sequence[jobrun.Run]) -> Any:
        calls.rechecked.append([run.id for run in runs])
        return paused_callback(runs)

    def admit(run: jobrun.Run, reclaimed: bool) -> Any:
        calls.admitted.append((run, reclaimed))
        return admit_callback(run, reclaimed)

    def refund(run: jobrun.Run, reserved: Any) -> None:
        calls.refunded.append((run, reserved))
        refund_callback(run, reserved)

    def serialize(name: str) -> Any:
        calls.serialized.append(name)
        return serialize_callback(name)

    arguments: dict[str, Any] = dict(
        executor="lane",
        host="maple",
        target="maple",
        holder=HOLDER,
        lease=LEASE,
        code="example",
        limit=1,
        now=NOW,
        policy=_policy(),
        usage={},
        ticks=0,
        limits=Limits({}, None, {}),
        types={"alpha", "beta", "gamma"},
        paused=paused,
        recheck=recheck,
        admit=admit,
        refund=refund,
        serialize=serialize,
    )
    arguments.update(changes)
    return claim_runs(connection, **arguments)


def _put(connection: psycopg.Connection[Any], **values: Any) -> int:
    number, created = jobrun.put(
        connection,
        values.pop("job_type", "alpha"),
        values.pop("executor", "lane"),
        "writer",
        due_at=values.pop("due_at", PAST),
        **values,
    )
    assert created
    fixtures.seed_run_fields(connection, number, queued_at=NOW)
    return number


def _running(
    connection: psycopg.Connection[Any], *, dead: bool = False, **values: Any
) -> int:
    holder = values.pop("holder", HOLDER)
    reserved = values.pop("reserved", None)
    number = _put(connection, **values)
    assert jobrun.take(connection, number, holder, LEASE, reserved=reserved)
    if dead:
        fixtures.seed_run_fields(connection, number, lease_until=PAST)
    return number


def _get(connection: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(connection, number)
    assert run is not None
    return run


def _ids(result: Claimed) -> list[int]:
    return [run.id for run in result.runs]


@pytest.mark.parametrize("limit", [0, -1])
def test_nonpositive_limit_raises_even_with_no_types(
    job_connection: psycopg.Connection[Any], limit: int
) -> None:
    with pytest.raises(ValueError, match="positive"):
        _claim(job_connection, limit=limit, types=())


def test_empty_types_claims_nothing_and_preserves_ticks(
    job_connection: psycopg.Connection[Any],
) -> None:
    _put(job_connection)
    _running(job_connection, dead=True)
    calls = _Calls()
    assert _claim(job_connection, calls, types=(), ticks=7) == Claimed([], 7, ())
    assert calls == _Calls()


def test_dead_claims_precede_waiting_work_oldest_first_at_most_two(
    job_connection: psycopg.Connection[Any],
) -> None:
    waiting = _put(job_connection, origin="human", prio=1)
    dead = [_running(job_connection, dead=True) for _ in range(3)]
    live = _running(job_connection)
    calls = _Calls()
    result = _claim(job_connection, calls, limit=3)
    assert _ids(result) == [*dead[:2], waiting]
    assert [run.reclaims for run in result.runs] == [1, 1, 0]
    assert [(run.id, reclaimed) for run, reclaimed in calls.admitted] == [
        (dead[0], True),
        (dead[1], True),
        (waiting, False),
    ]
    assert _get(job_connection, dead[2]).reclaims == 0
    assert _get(job_connection, live).reclaims == 0
    assert _get(job_connection, live).claimed_by == HOLDER


def test_reclaim_false_leaves_dead_claims_alone(
    job_connection: psycopg.Connection[Any],
) -> None:
    dead = _running(job_connection, dead=True)
    waiting = _put(job_connection)
    assert _ids(_claim(job_connection, reclaim=False)) == [waiting]
    assert _get(job_connection, dead).reclaims == 0


@pytest.mark.parametrize("refused", [False, True])
def test_reclaim_refunds_and_clears_the_reservation_before_admission_even_on_refusal(
    job_connection: psycopg.Connection[Any], refused: bool
) -> None:
    reserved = {"host": "maple", "slots": {"gpu": 1}}
    number = _running(job_connection, dead=True, reserved=reserved)
    events: list[str] = []
    calls = _Calls()

    def refund(run: jobrun.Run, value: Any) -> None:
        assert run.id == number and value == reserved
        assert _get(job_connection, number).reserved is None
        events.append("refund")

    def admit(run: jobrun.Run, reclaimed: bool) -> Admission | None:
        assert run.id == number and reclaimed
        assert run.reserved is None
        assert events == ["refund"]
        events.append("admit")
        return None if refused else Admission()

    result = _claim(job_connection, calls, refund=refund, admit=admit)
    assert events == ["refund", "admit"]
    assert _ids(result) == ([] if refused else [number])
    assert len(calls.refunded) == 1
    assert _get(job_connection, number).reserved is None


@pytest.mark.parametrize("reclaim", [True, False])
def test_a_waiting_run_with_a_left_reservation_is_refunded_only_when_reclaiming(
    job_connection: psycopg.Connection[Any], reclaim: bool
) -> None:
    reserved = {"host": "maple", "slots": {"gpu": 1}}
    number = _put(job_connection)
    fixtures.seed_run_fields(job_connection, number, reserved=reserved)
    calls = _Calls()

    before = _get(job_connection, number)
    result = _claim(job_connection, calls, reclaim=reclaim)
    if not reclaim:
        # Without refund authority the old debit cannot be replaced by a take.
        assert _ids(result) == []
        assert not calls.refunded and not calls.admitted
        assert _get(job_connection, number) == before
        return
    assert _ids(result) == [number]
    assert [(run.id, value) for run, value in calls.refunded] == [(number, reserved)]
    [(seen, reclaimed)] = calls.admitted
    assert not reclaimed and seen.reserved is None
    assert _get(job_connection, number).reserved is None


def test_three_paused_malformed_rows_do_not_starve_refunds(
    job_connection: psycopg.Connection[Any],
) -> None:
    """Only unpaused rows should consume the bounded refund window."""
    numbers = [_put(job_connection) for _ in range(4)]
    reserved = {"host": "maple", "slots": {"gpu": 1}}
    for number in numbers:
        fixtures.seed_run_fields(job_connection, number, reserved=reserved, params=[])
    calls = _Calls()
    result = _claim(job_connection, calls, paused=lambda runs: numbers[:3])
    assert _ids(result) == [] and not calls.admitted
    assert [(r.id, v) for r, v in calls.refunded] == [(numbers[3], reserved)]
    for number in numbers[:3]:
        assert _get(job_connection, number).reserved == reserved


@pytest.mark.parametrize("counts", [False, True])
def test_reclaims_are_additive_unless_reclaim_counts_is_set(
    job_connection: psycopg.Connection[Any], counts: bool
) -> None:
    dead = _running(job_connection, dead=True)
    waiting = _put(job_connection)
    result = _claim(job_connection, reclaim_counts=counts, ticks=4)
    assert _ids(result) == ([dead] if counts else [dead, waiting])
    assert result.ticks == (4 if counts else 5)


def test_reclaim_bypasses_caps_and_does_not_charge_its_lane(
    job_connection: psycopg.Connection[Any],
) -> None:
    dead = _running(job_connection, dead=True)
    alpha = _put(job_connection)
    _put(job_connection, job_type="beta")
    assert _ids(_claim(job_connection)) == [dead, alpha]
    fixtures.seed_run_fields(job_connection, dead, lease_until=PAST)
    result = _claim(job_connection, limits=Limits({"alpha": 0}, 0, {}), ticks=5)
    assert _ids(result) == [dead]
    assert result.ticks == 5


def test_class_order_precedes_priority_across_classes(
    job_connection: psycopg.Connection[Any],
) -> None:
    recurring = _put(job_connection, origin="recurring", prio=2)
    human = _put(job_connection, origin="human", prio=5)
    assert _ids(_claim(job_connection, limit=2)) == [human, recurring]


@pytest.mark.parametrize("target", ["maple", None])
def test_eligibility_filters_due_executor_target_and_allowed_types(
    job_connection: psycopg.Connection[Any], target: str | None
) -> None:
    _put(job_connection, due_at=FUTURE)
    _put(job_connection, executor="other")
    _put(job_connection, target_host="cedar")
    _put(job_connection, job_type="excluded")
    pinned = _put(job_connection, target_host="maple")
    unpinned = _put(job_connection)
    yielded = _put(job_connection)
    fixtures.seed_run_fields(job_connection, yielded, state="yielded")
    assert _ids(_claim(job_connection, limit=10, target=target)) == (
        [pinned, unpinned, yielded] if target else [unpinned, yielded]
    )


@pytest.mark.parametrize("origin", ["human", "background"])
def test_foreign_pins_never_consume_an_unpinned_search_window(
    job_connection: psycopg.Connection[Any], origin: str
) -> None:
    """An unpinned pass with a window of one skips earlier pinned jobs."""
    c = job_connection
    first = _put(c, origin=origin, target_host="cedar", prio=1)
    second = _put(c, origin=origin, target_host="maple", prio=1)
    eligible = _put(c, origin=origin, prio=5)
    fixtures.seed_run_fields(c, first, queued_at=NOW - timedelta(days=1))
    seen = _Calls()
    assert _ids(_claim(c, seen, target=None, window=1)) == [eligible]
    assert [r.id for r, _ in seen.admitted] == [eligible]
    assert [_get(c, n).state for n in (first, second)] == ["queued", "queued"]
    assert _ids(_claim(c, target="maple", window=1)) == [second]
    assert _ids(
        _claim(
            c,
            target="cedar",
            host="cedar",
            holder=Holder("cedar", "worker", "first"),
            window=1,
        )
    ) == [first]


def test_reclaim_obeys_target_executor_and_allowed_types(
    job_connection: psycopg.Connection[Any],
) -> None:
    excluded = [
        _running(job_connection, dead=True, target_host="cedar"),
        _running(job_connection, dead=True, executor="other"),
        _running(job_connection, dead=True, job_type="excluded"),
        _running(job_connection, dead=True, target_host="maple"),
    ]
    unpinned = _running(job_connection, dead=True)
    assert _ids(_claim(job_connection, target=None)) == [unpinned]
    assert all(_get(job_connection, n).reclaims == 0 for n in excluded)


def test_paused_runs_never_reach_admission_in_either_pass(
    job_connection: psycopg.Connection[Any],
) -> None:
    dead = _running(job_connection, dead=True, reserved={"gpu": 1})
    waiting = _put(job_connection)
    next_run = _put(job_connection)
    calls = _Calls()
    result = _claim(job_connection, calls, paused=lambda runs: {dead, waiting})
    assert _ids(result) == [next_run]
    assert [run.id for run, _ in calls.admitted] == [next_run]
    assert calls.refunded == []
    assert calls.paused == [[waiting, next_run]]
    assert calls.rechecked == [[dead], [next_run]]


def test_admission_refusal_leaves_work_waiting_and_continues_to_next_run(
    job_connection: psycopg.Connection[Any],
) -> None:
    refused, accepted = _put(job_connection), _put(job_connection)
    calls = _Calls()
    result = _claim(
        job_connection,
        calls,
        admit=lambda run, reclaimed: None if run.id == refused else Admission(),
    )
    assert _ids(result) == [accepted]
    assert [run.id for run, _ in calls.admitted] == [refused, accepted]
    assert _get(job_connection, refused).state == "queued"


@pytest.mark.parametrize("reclaimed", [False, True])
def test_take_refusal_skips_the_data_patch_and_continues(
    job_connection: psycopg.Connection[Any], reclaimed: bool
) -> None:
    refused = _running(job_connection, dead=True) if reclaimed else _put(job_connection)
    accepted = _put(job_connection)

    def admit(run: jobrun.Run, is_reclaim: bool) -> Admission:
        if run.id == refused:
            assert is_reclaim == reclaimed
            jobrun.cancel(job_connection, run.id)
        return Admission(data={"new": 1})

    result = _claim(job_connection, admit=admit)
    assert _ids(result) == [accepted]
    assert _get(job_connection, refused).data is None
    assert _get(job_connection, refused).reclaims == 0
    assert _get(job_connection, accepted).data == {"new": 1}


@pytest.mark.parametrize("reclaimed", [False, True])
def test_admission_reservation_and_data_patch_are_persisted(
    job_connection: psycopg.Connection[Any], reclaimed: bool
) -> None:
    number = (
        _running(job_connection, dead=True, data={"keep": 1, "drop": 2})
        if reclaimed
        else _put(job_connection, data={"keep": 1, "drop": 2})
    )
    reserved = {"host": "maple", "slots": {"gpu": 1}}
    result = _claim(
        job_connection,
        admit=lambda run, reclaimed: Admission(reserved, {"drop": None, "new": 3}),
    )
    assert _ids(result) == [number]
    taken = result.runs[0]
    stored = _get(job_connection, number)
    assert taken.reserved == stored.reserved == reserved
    assert taken.data == {"keep": 1, "drop": 2}
    assert stored.data == {"keep": 1, "new": 3}
    assert stored.state == "running" and stored.claimed_by == HOLDER
    assert stored.code == "example"
    assert stored.started_at is not None and stored.claimed_at is not None
    assert stored.lease_until == stored.claimed_at + LEASE


def test_per_type_limit_counts_existing_runs_and_claims_in_this_pass(
    job_connection: psycopg.Connection[Any],
) -> None:
    _running(job_connection)
    _running(job_connection, holder=Holder("cedar", "worker", "first"))
    _running(job_connection, executor="other")
    first, blocked = _put(job_connection), _put(job_connection)
    beta = _put(job_connection, job_type="beta")
    result = _claim(job_connection, limit=10, limits=Limits({"alpha": 2}, None, {}))
    assert _ids(result) == [first, beta]
    assert _get(job_connection, blocked).state == "queued"


def test_type_already_at_cap_does_not_fill_a_window(
    job_connection: psycopg.Connection[Any],
) -> None:
    _running(job_connection)
    for _ in range(4):
        _put(job_connection)
    beta = _put(job_connection, job_type="beta")
    assert _ids(
        _claim(job_connection, window=1, limits=Limits({"alpha": 1}, None, {}))
    ) == [beta]


def test_refused_type_lock_closes_only_that_type_in_sorted_lock_order(
    job_connection: psycopg.Connection[Any],
) -> None:
    alpha = _put(job_connection)
    beta = _put(job_connection, job_type="beta")
    calls = _Calls()
    assert _ids(
        _claim(
            job_connection,
            calls,
            limits=Limits({"beta": 2, "excluded": 1, "alpha": 2}, None, {}),
            serialize=lambda name: name != "claim-cap:alpha:maple",
        )
    ) == [beta]
    assert calls.serialized == ["claim-cap:alpha:maple", "claim-cap:beta:maple"]
    assert _get(job_connection, alpha).state == "queued"


def test_refused_executor_lock_keeps_reclaims_and_claims_no_waiting_work(
    job_connection: psycopg.Connection[Any],
) -> None:
    dead = _running(job_connection, dead=True)
    waiting = _put(job_connection)
    calls = _Calls()
    result = _claim(
        job_connection,
        calls,
        limits=Limits({"alpha": 5}, 10, {}),
        serialize=lambda name: False,
        ticks=7,
    )
    assert result == Claimed([_get(job_connection, dead)], 7, ())
    assert calls.serialized == ["claim-exec-cap:lane:maple"]
    assert _get(job_connection, waiting).state == "queued"


def test_counts_are_repeated_under_cap_locks(
    job_connection: psycopg.Connection[Any],
) -> None:
    waiting = _put(job_connection)
    calls = _Calls()

    def serialize(name: str) -> bool:
        if name == "claim-exec-cap:lane:maple":
            _running(job_connection)
        return True

    result = _claim(
        job_connection, calls, serialize=serialize, limits=Limits({}, 1, {}), ticks=5
    )
    assert result == Claimed([], 5, ())
    assert _get(job_connection, waiting).state == "queued"


def test_executor_cap_stops_new_claims_as_the_pass_fills_it(
    job_connection: psycopg.Connection[Any],
) -> None:
    _running(job_connection)
    first, blocked = _put(job_connection), _put(job_connection)
    assert _ids(_claim(job_connection, limit=10, limits=Limits({}, 2, {}))) == [first]
    calls = _Calls()
    assert _claim(job_connection, calls, limits=Limits({}, 2, {}), ticks=8) == Claimed(
        [], 8, ()
    )
    assert calls.serialized == []
    assert _get(job_connection, blocked).state == "queued"


def test_reserved_types_get_the_last_slots_without_borrowing_anothers_share(
    job_connection: psycopg.Connection[Any],
) -> None:
    _running(job_connection)
    alpha = _put(job_connection)
    beta = _put(job_connection, job_type="beta")
    beta_extra = _put(job_connection, job_type="beta")
    gamma = _put(job_connection, job_type="gamma")
    result = _claim(
        job_connection,
        limit=10,
        limits=Limits({}, 3, {"beta": 1, "gamma": 1}),
    )
    assert _ids(result) == [beta, gamma]
    assert _get(job_connection, alpha).state == "queued"
    assert _get(job_connection, beta_extra).state == "queued"


def test_reserve_rule_is_rechecked_after_each_fresh_claim(
    job_connection: psycopg.Connection[Any],
) -> None:
    alpha = [_put(job_connection) for _ in range(3)]
    beta = _put(job_connection, job_type="beta")
    result = _claim(
        job_connection,
        limit=10,
        limits=Limits({}, 3, {"beta": 1}),
        policy=_policy(class_rank=False),
    )
    assert _ids(result) == [*alpha[:2], beta]
    assert _get(job_connection, alpha[2]).state == "queued"


def test_reserved_type_can_use_shared_slots_before_its_own_share(
    job_connection: psycopg.Connection[Any],
) -> None:
    beta = [_put(job_connection, job_type="beta") for _ in range(3)]
    gamma = _put(job_connection, job_type="gamma")
    result = _claim(
        job_connection,
        limit=10,
        limits=Limits({}, 4, {"beta": 1, "gamma": 1}),
        policy=_policy(class_rank=False),
    )
    assert _ids(result) == [*beta, gamma]


def test_full_and_paused_classes_are_logged_once_with_counts(
    job_connection: psycopg.Connection[Any], caplog: pytest.LogCaptureFixture
) -> None:
    _put(job_connection, origin="human")
    _put(job_connection, origin="human")
    paused = _put(job_connection, origin="agent")
    _put(job_connection, origin="recurring")
    with caplog.at_level(logging.INFO, logger="precis.workers.claim_runs"):
        result = _claim(job_connection, window=2, paused=lambda runs: {paused})
    assert result.full == ("human",)
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "precis.workers.claim_runs"
    ]
    assert messages == [
        "claim window executor=lane class=human rows=2 full=True paused=0",
        "claim window executor=lane class=agent rows=1 full=False paused=1",
    ]


def test_oldest_background_enters_even_a_full_better_priority_window(
    job_connection: psycopg.Connection[Any],
) -> None:
    oldest = _put(job_connection, prio=5)
    fixtures.seed_run_fields(job_connection, oldest, queued_at=NOW - timedelta(days=1))
    _put(job_connection, prio=2)
    _put(job_connection, prio=2)
    calls = _Calls()
    result = _claim(job_connection, calls, window=2, policy=_policy(background_every=1))
    assert _ids(result) == [oldest]
    assert result.full == ("background",)
    assert len(calls.paused) == 1 and len(calls.paused[0]) == 3
    assert calls.rechecked == [[oldest]]


def test_oldest_background_is_not_duplicated_when_already_in_window(
    job_connection: psycopg.Connection[Any],
) -> None:
    oldest = _put(job_connection)
    calls = _Calls()
    _claim(job_connection, calls)
    assert calls.paused == [[oldest]]
    assert calls.rechecked == [[oldest]]


def test_concurrent_passes_skip_a_locked_pick_and_take_distinct_runs(
    job_database: fixtures._Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    with job_database.connect() as connection:
        first, second = _put(connection), _put(connection)
    with (
        job_database.connect(lock_timeout=100) as one,
        job_database.connect(lock_timeout=100) as two,
    ):
        real_lock = native.lock
        locks: list[tuple[int, list[int]]] = []
        other: list[Claimed] = []

        def lock(connection: Any, runs: list[int], *args: Any, **kwargs: Any) -> Any:
            result = real_lock(connection, runs, *args, **kwargs)
            if connection is two:
                locks.append((runs[0], [run.id for run in result]))
            return result

        def admit(run: jobrun.Run, reclaimed: bool) -> Admission:
            assert run.id == first
            other.append(
                _claim(
                    two,
                    holder=Holder("cedar", "worker", "first"),
                    host="cedar",
                    reclaim=False,
                )
            )
            return Admission()

        monkeypatch.setattr(native, "lock", lock)
        result = _claim(one, reclaim=False, admit=admit)
        assert _ids(result) == [first]
        assert _ids(other[0]) == [second]
        assert locks == [(first, []), (second, [second])]
        assert other[0].ticks == 2


def test_admission_refusals_are_bounded_by_three_times_fresh(
    job_connection: psycopg.Connection[Any],
) -> None:
    for _ in range(10):
        _put(job_connection)
    calls = _Calls()
    result = _claim(job_connection, calls, limit=2, admit=lambda run, reclaimed: None)
    assert result.runs == []
    assert len(calls.admitted) == 6
    assert result.ticks == 6
    assert all(run.state == "queued" for run, _ in calls.admitted)


def test_ticks_count_picks_and_stay_unchanged_when_nothing_is_read(
    job_connection: psycopg.Connection[Any],
) -> None:
    assert _claim(job_connection, ticks=9) == Claimed([], 9, ())
    _put(job_connection)
    _put(job_connection)
    result = _claim(job_connection, limit=2, ticks=9)
    assert len(result.runs) == 2 and result.ticks == 11


def test_caller_rollback_undoes_fresh_takes_reclaims_refunds_and_data_patches(
    job_database: fixtures._Database,
) -> None:
    reserved = {"host": "maple", "slots": {"gpu": 1}}
    with job_database.connect() as connection:
        dead = _running(connection, dead=True, reserved=reserved)
        waiting = _put(connection)
    with job_database.connect() as connection:
        result = _claim(
            connection, admit=lambda run, reclaimed: Admission(data={"new": 1})
        )
        assert _ids(result) == [dead, waiting]
        assert connection.info.transaction_status == TransactionStatus.INTRANS
        connection.rollback()
        assert _get(connection, dead).reclaims == 0
        assert _get(connection, dead).reserved == reserved
        assert _get(connection, waiting).state == "queued"
        assert _get(connection, dead).data is None
        assert _get(connection, waiting).data is None

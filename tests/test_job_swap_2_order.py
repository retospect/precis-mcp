"""Check the exact claim sequence under priority, fairness and capacity settings."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from precis import jobrun
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.workers._mint import mint_background_job
from precis.workers.executors import _common as common
from tests.test_job_swap_2 import HOLDER, worker_setup  # noqa: F401 — fixture

job_store_connection = fixtures.job_store_connection
job_run_enabled = fixtures.job_run_enabled


@dataclass(frozen=True)
class Work:
    name: str
    lane: str | None = None
    origin: str = "background"
    age: int = 0
    prio: int = 5
    score: float | None = None
    model: str | None = None


@dataclass(frozen=True)
class Case:
    name: str
    work: tuple[Work, ...]
    expected: tuple[int, ...]
    weights: tuple[tuple[str, float], ...] = ()
    usage: tuple[tuple[str, int], ...] = ()
    caps: tuple[tuple[str, int], ...] = ()
    executor_cap: int | None = None
    reserve: tuple[tuple[str, int], ...] = ()
    ticks: int = 0
    limit: int = 10
    warm: str | None = None
    age_step: int = 0


CASES = (
    Case(
        "weighted-used-lanes",
        (
            Work("lane-work", "a"),
            Work("lane-work", "a"),
            Work("lane-work", "b"),
            Work("lane-work", "b"),
        ),
        (2, 3, 0, 1),
        weights=(("lane-work:a", 1), ("lane-work:b", 3)),
        usage=(("a", 300), ("b", 100)),
    ),
    Case("origin-classes", (Work("bulk"), Work("agent", origin="agent")), (1, 0)),
    Case(
        "three-ages",
        (
            Work("fresh", age=10, score=4),
            Work("middle", age=900, score=4),
            Work("old", age=4000, score=4),
        ),
        (2, 1, 0),
        age_step=600,
    ),
    Case(
        "background-share",
        (Work("agent", origin="agent"), Work("bulk", age=10)),
        (1,),
        ticks=9,
        limit=1,
    ),
    Case(
        "per-type-cap",
        (Work("capped"), Work("capped"), Work("other")),
        (0, 2),
        caps=(("capped", 1),),
    ),
    Case(
        "executor-reserve",
        (Work("plain"), Work("plain"), Work("reserved")),
        (0, 2),
        executor_cap=2,
        reserve=(("reserved", 1),),
    ),
    Case(
        "prio-one",
        (Work("agent", origin="agent"), Work("preempt", prio=1), Work("bulk")),
        (1, 0, 2),
    ),
    Case(
        "warm-model-tie",
        (Work("cold", model="cold-model"), Work("warm", model="warm-model")),
        (1, 0),
        warm="warm-model",
    ),
)


def _mint(
    store: Store, conn: psycopg.Connection[Any], work: Work, now: datetime
) -> int:
    params: dict[str, Any] = {}
    if work.lane is not None:
        params["pass"] = work.lane
    if work.model is not None:
        params["model"] = work.model
    extra = {"score": work.score}
    minted = mint_background_job(
        store,
        conn=conn,
        job_type=work.name,
        executor="job_inproc",
        title=work.name,
        params=params,
        origin=work.origin,
        prio=work.prio,
        meta_extra=extra,
    )
    queued = now - timedelta(seconds=work.age + 1)
    fixtures.seed_run_fields(conn, minted.id, queued_at=queued, due_at=queued)
    return minted.id


def _usage(
    store: Store, conn: psycopg.Connection[Any], lane: str, seconds: int, now: datetime
) -> None:
    number = _mint(store, conn, Work("lane-work", lane), now)
    start = now - timedelta(seconds=seconds + 10)
    stop = now - timedelta(seconds=10)
    assert jobrun.take(conn, number, HOLDER, timedelta(minutes=5))
    assert jobrun.finish(conn, number, HOLDER, "succeeded")
    fixtures.seed_run_fields(
        conn, number, started_at=start, finished_at=stop, served_until=stop
    )


@pytest.mark.db
@pytest.mark.usefixtures("worker_setup", "job_run_enabled")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_claim_sequence(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    case: Case,
) -> None:
    conn = job_store_connection
    monkeypatch.setenv("PRECIS_CLAIM_AGE_STEP_S", str(case.age_step))
    monkeypatch.setenv("PRECIS_CLAIM_CLASS_AGE_S", "1800")
    monkeypatch.setenv("PRECIS_CLAIM_SHARE_WINDOW_S", "3600")
    monkeypatch.setattr(common, "installed_job_types", lambda: None)
    for lane, weight in case.weights:
        store.set_setting(f"claim.share.{lane}", str(weight))
    for name, cap in case.caps:
        store.set_setting(f"claim.max_running.{name}", str(cap))
    if case.executor_cap is not None:
        store.set_setting("claim.executor_cap.job_inproc", str(case.executor_cap))
        store.set_setting("claim.reserve.job_inproc", json.dumps(dict(case.reserve)))
    if case.warm:
        store.set_setting(f"claim.last_model.{HOLDER.host}", case.warm)
        store.set_setting(
            f"claim.last_model_at.{HOLDER.host}", str(datetime.now(UTC).timestamp())
        )
    now = datetime.now(UTC)
    for lane, seconds in case.usage:
        _usage(store, conn, lane, seconds, now)
    run_ids = [_mint(store, conn, work, now) for work in case.work]
    monkeypatch.setitem(common._bg_share_ticks, "job_inproc", case.ticks)
    run_rows = common.claim_executor_jobs(
        conn, executor="job_inproc", limit=case.limit, node=HOLDER.host
    )
    assert [n for n, _, _ in run_rows] == [run_ids[i] for i in case.expected], case.name


@pytest.mark.db
@pytest.mark.usefixtures("worker_setup", "job_run_enabled")
@pytest.mark.parametrize(
    ("setting", "interval"),
    [
        (common.CLAIM_CLASS_AGE_ENV, "0"),
        (common.CLAIM_CLASS_AGE_ENV, "-1"),
        (common.CLAIM_CLASS_AGE_ENV, "1e-312"),
        (common.CLAIM_AGE_STEP_ENV, "1e-312"),
    ],
)
def test_unusable_interval_keeps_claim_running(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    interval: str,
) -> None:
    conn = job_store_connection
    monkeypatch.setenv(setting, interval)
    monkeypatch.setattr(common, "installed_job_types", lambda: None)
    now = datetime.now(UTC)
    first = _mint(store, conn, Work("first", age=200), now)
    _mint(store, conn, Work("second", age=10), now)

    rows = common.claim_executor_jobs(
        conn, executor="job_inproc", limit=1, node=HOLDER.host
    )
    assert [row[0] for row in rows] == [first]


@pytest.mark.parametrize(
    "interval", ["-inf", "inf", "nan", "mistyped", "1e-312", "9.99e-7", "1e308", ""]
)
def test_ageing_rejects_nonfinite_and_unrepresentable_intervals(
    monkeypatch: pytest.MonkeyPatch,
    interval: str,
) -> None:
    """Bad input uses the same policy as unset values."""
    monkeypatch.setenv(common.CLAIM_CLASS_AGE_ENV, interval)
    monkeypatch.setenv(common.CLAIM_AGE_STEP_ENV, interval)
    assert common.claim_class_age_s() == common.DEFAULT_CLAIM_CLASS_AGE_S
    assert common.claim_age_step_s() == common.DEFAULT_CLAIM_AGE_STEP_S


@pytest.mark.parametrize(
    "interval",
    ["0", "-1", "0.000001", "0.5", "1800", str(timedelta.max.total_seconds())],
)
def test_only_priority_ageing_accepts_an_off_switch(
    monkeypatch: pytest.MonkeyPatch,
    interval: str,
) -> None:
    """The class interval is a divisor even when in-class priority stays fixed."""
    monkeypatch.setenv(common.CLAIM_CLASS_AGE_ENV, interval)
    monkeypatch.setenv(common.CLAIM_AGE_STEP_ENV, interval)
    seconds = float(interval)
    assert common.claim_class_age_s() == (
        seconds if seconds > 0 else common.DEFAULT_CLAIM_CLASS_AGE_S
    )
    assert common.claim_age_step_s() == max(seconds, 0)


@pytest.mark.db
@pytest.mark.usefixtures("worker_setup", "job_run_enabled")
def test_scored_background_rank_with_a_large_class_interval(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    monkeypatch.setenv(common.CLAIM_CLASS_AGE_ENV, "1e308")
    monkeypatch.setattr(common, "installed_job_types", lambda: None)
    now = datetime.now(UTC)
    _mint(store, conn, Work("bulk", age=900, score=4), now)
    top = _mint(store, conn, Work("regular", origin="recurring", score=3), now)
    rows = common.claim_executor_jobs(
        conn, executor="job_inproc", limit=1, node=HOLDER.host
    )
    assert [row[0] for row in rows] == [top]

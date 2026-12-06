"""Compare application claim sequences on equivalent legacy rows and runs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from precis import jobapi, jobrun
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

    @property
    def key(self) -> tuple[str, str]:
        return (
            self.name,
            f"{self.name}:{self.lane}" if self.lane is not None else self.name,
        )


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
    # A deliberate ordering change requires both a reason and a separate sequence.
    difference: str | None = None
    run_expected: tuple[int, ...] | None = None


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
    extra = {"score": work.score} if jobapi.on_run() else {"dispatch_score": work.score}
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
    if jobapi.on_run():
        fixtures.seed_run_fields(conn, minted.id, queued_at=queued, due_at=queued)
    else:
        fixtures.seed_legacy_times(conn, minted.id, created_at=queued, status_at=queued)
    return minted.id


def _usage(
    store: Store, conn: psycopg.Connection[Any], lane: str, seconds: int, now: datetime
) -> None:
    number = _mint(store, conn, Work("lane-work", lane), now)
    start = now - timedelta(seconds=seconds + 10)
    stop = now - timedelta(seconds=10)
    if jobapi.on_run():
        assert jobrun.take(conn, number, HOLDER, timedelta(minutes=5))
        assert jobrun.finish(conn, number, HOLDER, "succeeded")
        fixtures.seed_run_fields(
            conn, number, started_at=start, finished_at=stop, served_until=stop
        )
    else:
        common.set_meta(
            conn, number, started_at=start.isoformat(), lease_host=HOLDER.host
        )
        fixtures.seed_legacy_state(store, conn, number, "succeeded")
        fixtures.seed_legacy_times(conn, number, status_at=stop)


@pytest.mark.db
@pytest.mark.usefixtures("worker_setup")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_claim_sequences_match(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    case: Case,
) -> None:
    conn = job_store_connection
    monkeypatch.setenv("PRECIS_JOB_RUN", "")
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
    old_ids = [_mint(store, conn, work, now) for work in case.work]
    monkeypatch.setitem(common._bg_share_ticks, "job_inproc", case.ticks)
    old_rows = common.claim_executor_jobs(
        conn, executor="job_inproc", limit=case.limit, node=HOLDER.host
    )
    old_keys = [(meta["job_type"], common._share_key(meta)) for _, _, meta in old_rows]
    assert old_keys == [case.work[i].key for i in case.expected], case.name
    old_ticks = common._bg_share_ticks["job_inproc"]
    # Commit old work before enabling the trigger; the second pass must never
    # mutate it, even when old ids collide with the new layout's ids.
    conn.commit()
    request.getfixturevalue("job_run_enabled")
    for lane, seconds in case.usage:
        _usage(store, conn, lane, seconds, now)
    run_ids = [_mint(store, conn, work, now) for work in case.work]
    if case.warm:
        store.set_setting(f"claim.last_model.{HOLDER.host}", case.warm)
        store.set_setting(
            f"claim.last_model_at.{HOLDER.host}", str(datetime.now(UTC).timestamp())
        )
    monkeypatch.setitem(common._bg_share_ticks, "job_inproc", case.ticks)
    run_rows = common._claim_on_run(
        conn, executor="job_inproc", limit=case.limit, node=HOLDER.host
    )
    run_keys = [(meta["job_type"], common._share_key(meta)) for _, _, meta in run_rows]
    if case.difference is None:
        assert case.run_expected is None
        assert run_keys == old_keys, case.name
        assert common._bg_share_ticks["job_inproc"] == old_ticks
    else:
        assert case.run_expected is not None and case.difference
        assert run_keys == [case.work[i].key for i in case.run_expected], (
            case.difference
        )
        assert run_keys != old_keys
    assert all(number in run_ids for number, _, _ in run_rows)
    assert all(number in old_ids for number, _, _ in old_rows)

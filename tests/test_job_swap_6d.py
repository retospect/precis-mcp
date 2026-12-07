"""Slice-boundary yield decisions use the run claim ranking."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import psycopg
import pytest

from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.workers.claim_order import Ranking
from precis.workers.executors import _common as common

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
HOLDER = jobrun.Holder("host-a", "test-worker", "test-boot")
pytestmark = [
    pytest.mark.db,
    pytest.mark.usefixtures("job_run_enabled", "worker_setup"),
]


@pytest.fixture
def worker_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "reserve_host", lambda: HOLDER.host)
    monkeypatch.setenv(common.CLAIM_CLASS_RANK_ENV, "1")
    monkeypatch.setenv(common.CLAIM_AGE_STEP_ENV, "600")
    monkeypatch.setenv(common.CLAIM_CLASS_AGE_ENV, "1800")
    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES", raising=False)
    monkeypatch.setattr(common, "_advertised_by_host", lambda conn: {})
    monkeypatch.setattr(common, "lane_share_weights", lambda conn: {})
    monkeypatch.setattr(
        common._footprint_admission, "last_models", lambda conn, hosts: {}
    )

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("yield checks must compare keys without a legacy read or a pick")

    monkeypatch.setattr(common.jobrow_live, "lane_waiter", forbidden)
    monkeypatch.setattr(Ranking, "next", forbidden)


def _put(conn: psycopg.Connection[Any], *, running: bool = False, **values: Any) -> int:
    number, _ = jobrun.put(
        conn,
        values.pop("job_type", "bulk"),
        values.pop("executor", "job_inproc"),
        "worker",
        **values,
    )
    if running:
        assert jobrun.take(conn, number, HOLDER, timedelta(minutes=5)) is not None
    now = datetime.now(UTC)
    fixtures.seed_run_fields(
        conn,
        number,
        queued_at=now - timedelta(days=1) if running else now - timedelta(seconds=30),
        due_at=now - timedelta(seconds=30),
    )
    return number


def _has_waiters(
    conn: psycopg.Connection[Any], number: int | None, *, node: str | None = HOLDER.host
) -> bool:
    return common.lane_has_waiters(
        conn,
        executor="job_inproc",
        node=node,
        exclude_ref_id=cast(int, number),
    )


@pytest.mark.parametrize(
    "me_origin,me_prio,me_type,waiter_origin,waiter_type,expected",
    [
        ("background", 5, "bulk", "human", "bulk", True),
        ("human", 5, "bulk", "background", "bulk", False),
        ("background", 5, "bulk", "background", "bulk", True),
        ("background", 1, "bulk", "human", "bulk", False),
        ("background", 5, "bulk", "background", "run_slice", True),
        ("background", 5, "run_slice", "background", "bulk", False),
    ],
    ids=["better-class", "worse-class", "older-waiter", "prio-one", "factory", "bulk"],
)
def test_waiter_order(
    job_store_connection: psycopg.Connection[Any],
    me_origin: str,
    me_prio: int,
    me_type: str,
    waiter_origin: str,
    waiter_type: str,
    expected: bool,
) -> None:
    conn = job_store_connection
    me = _put(conn, running=True, origin=me_origin, prio=me_prio, job_type=me_type)
    _put(conn, origin=waiter_origin, job_type=waiter_type)
    assert _has_waiters(conn, me) is expected
    unchanged = jobrun.get(conn, me)
    assert unchanged is not None and unchanged.state == "running"


@pytest.mark.parametrize(
    "excluded",
    ["executor", "other-host", "suspended", "future", "self", "pinned-without-node"],
)
def test_ineligible_waiters(
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    excluded: str,
) -> None:
    conn = job_store_connection
    me = _put(conn, running=True)
    node: str | None = HOLDER.host
    if excluded != "self":
        values: dict[str, Any] = {"origin": "human"}
        if excluded == "executor":
            values["executor"] = "coordinator"
        elif excluded == "other-host":
            values["target_host"] = "host-b"
        elif excluded == "suspended":
            values["job_type"] = "suspended"
            monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", "suspended")
        elif excluded == "pinned-without-node":
            values["target_host"] = HOLDER.host
            node = None
        waiter = _put(conn, **values)
        if excluded == "future":
            fixtures.seed_run_fields(
                conn, waiter, due_at=datetime.now(UTC) + timedelta(days=1)
            )
    assert _has_waiters(conn, me, node=node) is False


@pytest.mark.parametrize("number", [None, 9_000_000_000])
def test_missing_running_run(
    job_store_connection: psycopg.Connection[Any], number: int | None
) -> None:
    conn = job_store_connection
    _put(conn, running=True)
    _put(conn, origin="human")
    assert _has_waiters(conn, number) is False


@pytest.mark.parametrize("node", [None, HOLDER.host])
@pytest.mark.parametrize("yielded", [False, True])
def test_claimable_waiter(
    job_store_connection: psycopg.Connection[Any], node: str | None, yielded: bool
) -> None:
    conn = job_store_connection
    me = _put(conn, running=True)
    waiter = _put(conn, origin="human", target_host=node)
    if yielded:
        assert jobrun.take(conn, waiter, HOLDER, timedelta(minutes=5)) is not None
        assert jobrun.yield_run(conn, waiter, HOLDER)
    assert _has_waiters(conn, me, node=node) is True


@pytest.mark.parametrize("term", ["scarcity", "deficit", "warm-model"])
def test_real_claim_key_terms(
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    term: str,
) -> None:
    conn = job_store_connection
    values: dict[str, Any] = {"share_key": "running"}
    if term == "scarcity":
        values["requires"] = {"gpu": 1}
        monkeypatch.setattr(
            common, "_advertised_by_host", lambda conn: {HOLDER.host: {"gpu"}}
        )
    elif term == "deficit":
        values["share_key"] = "waiter"
    else:
        values["params"] = {"model": "warm"}
        monkeypatch.setattr(
            common._footprint_admission,
            "last_models",
            lambda conn, hosts: {HOLDER.host: "warm"},
        )
    me = _put(conn, running=True, share_key="running")
    waiter = _put(conn, **values)
    # A later queue stamp leaves the waiter behind under FIFO.
    # Only the selected claim-key term can put it first.
    fixtures.seed_run_fields(
        conn, waiter, queued_at=datetime.now(UTC) + timedelta(seconds=30)
    )
    monkeypatch.setattr(
        jobrun, "lane_seconds", lambda conn, executor, host, window: {"running": 60.0}
    )
    assert _has_waiters(conn, me) is True

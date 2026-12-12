"""The compare-and-set port of a job's meta (gr8888659, 7a-3p round 6).

``land_owned`` moves every job-meta transition through ONE conditional write
of ONE key (``DispatchContext.cas_meta``). These are REAL two-connection
races on the test database, for both layouts: ``job.run`` data
(:func:`precis.jobrun.data_cas`) and the legacy ``refs.meta`` row
(:func:`precis.workers.executors._common.cas_meta`, one transaction holding
the row lock across compare and write).
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import psycopg
import pytest

from precis import jobrun as api
from precis.testing import jobrun as _fixtures
from precis.testing.jobrun import _Database
from precis.workers.executors import _common

job_database = _fixtures.job_database

KEY = "land_attempt"


def _rec(nonce: str) -> dict[str, Any]:
    return {"todo_id": 42, "job_id": 901, "nonce": nonce}


def _put(connection: psycopg.Connection[Any]) -> int:
    number, created = api.put(connection, "example", "lane", "writer")
    assert created
    return number


def _data(db: _Database, number: int) -> Any:
    with db.connect() as connection:
        run = api.get(connection, number)
        assert run is not None
        return run.data


# ------------------------------------------------------------------ job.run


def test_two_connections_from_absent_exactly_one_applies(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        number = _put(connection)
        assert api.data_put(connection, number, {"sibling": {"keep": 1}})
        connection.commit()
    barrier = Barrier(2)

    def cas(nonce: str) -> bool:
        with job_database.connect(lock_timeout=5000) as connection:
            barrier.wait(timeout=5)
            got = api.data_cas(connection, number, KEY, None, _rec(nonce))
            connection.commit()
            return got

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {n: pool.submit(cas, n) for n in ("a" * 32, "b" * 32)}
        results = {n: f.result(timeout=15) for n, f in futures.items()}
    assert sorted(results.values()) == [False, True]
    (winner,) = [n for n, ok in results.items() if ok]
    data = _data(job_database, number)
    # the loser re-reads and sees the winner; the sibling key is untouched
    assert data[KEY] == _rec(winner)
    assert data["sibling"] == {"keep": 1}


def test_data_cas_compares_the_one_key_and_keeps_the_rest(
    job_database: _Database,
) -> None:
    with job_database.connect() as connection:
        number = _put(connection)
        assert api.data_cas(connection, number, KEY, None, _rec("a" * 32))
        assert api.data_put(connection, number, {"other": 1})
        # absent expected, but present: refused
        assert not api.data_cas(connection, number, KEY, None, _rec("b" * 32))
        # a wrong prior value: refused
        assert not api.data_cas(connection, number, KEY, _rec("c" * 32), _rec("b" * 32))
        # 1 is not true (JSON compare, not Python ==)
        assert api.data_cas(connection, number, "flag", None, 1)
        assert not api.data_cas(connection, number, "flag", True, 2)
        assert api.data_cas(connection, number, KEY, _rec("a" * 32), _rec("b" * 32))
        connection.commit()
        assert not api.data_cas(connection, number + 999, KEY, None, _rec("d" * 32))
        with pytest.raises(ValueError):
            api.data_cas(connection, number, KEY, None, None)
    data = _data(job_database, number)
    assert data == {KEY: _rec("b" * 32), "other": 1, "flag": 1}


# ------------------------------------------------------------ legacy refs.meta


def _legacy_meta(store: Any, job: int) -> dict[str, Any]:
    with store.pool.connection() as conn:
        row = conn.execute("SELECT meta FROM refs WHERE ref_id = %s", (job,)).fetchone()
    assert row is not None
    return dict(row[0] or {})


def test_legacy_two_connections_from_absent_exactly_one_applies(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    job = store.insert_ref(kind="job", slug=None, title="land").id
    with store.pool.connection() as conn:
        _common.set_meta(conn, job, sibling={"keep": 1})
    barrier = Barrier(2)

    def cas(nonce: str) -> bool:
        with store.pool.connection() as conn:
            barrier.wait(timeout=5)
            return _common.cas_meta(conn, job, KEY, None, _rec(nonce))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {n: pool.submit(cas, n) for n in ("a" * 32, "b" * 32)}
        results = {n: f.result(timeout=15) for n, f in futures.items()}
    assert sorted(results.values()) == [False, True]
    (winner,) = [n for n, ok in results.items() if ok]
    meta = _legacy_meta(store, job)
    assert meta[KEY] == _rec(winner) and meta["sibling"] == {"keep": 1}


def test_legacy_lock_and_write_share_one_transaction(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # FLEET (1): the second writer BLOCKS until the first commits, then sees
    # the winner and refuses
    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    job = store.insert_ref(kind="job", slug=None, title="land").id
    done = threading.Event()
    second: list[bool] = []
    with store.pool.connection() as first:
        with first.transaction():
            assert _common.cas_meta(first, job, KEY, None, _rec("a" * 32))

            def contender() -> None:
                with store.pool.connection() as conn:
                    second.append(
                        _common.cas_meta(conn, job, KEY, None, _rec("b" * 32))
                    )
                done.set()

            t = threading.Thread(target=contender, daemon=True)
            t.start()
            # the first transaction is open: the contender waits on the row lock
            assert not done.wait(1.0)
        # committed: the contender proceeds, compares against the winner
        t.join(10)
    assert done.is_set() and second == [False]
    assert _legacy_meta(store, job)[KEY] == _rec("a" * 32)


def test_legacy_cas_compares_one_key_as_json(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    job = store.insert_ref(kind="job", slug=None, title="land").id
    with store.pool.connection() as conn:
        assert _common.cas_meta(conn, job, "flag", None, 1)
        assert not _common.cas_meta(conn, job, "flag", True, 2)
        assert not _common.cas_meta(conn, job, "flag", None, 2)
        assert _common.cas_meta(conn, job, "flag", 1, 2)
        assert not _common.cas_meta(conn, job + 99999, "flag", None, 1)
    assert _legacy_meta(store, job)["flag"] == 2


def test_the_dispatch_context_port_commits_one_key(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers.executors._context import DispatchContext

    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    job = store.insert_ref(kind="job", slug=None, title="land").id

    def nop(*a: Any, **k: Any) -> None:
        return None

    ctx = DispatchContext(
        store=store,
        ref_id=job,
        title="land",
        meta={},
        set_status=nop,
        append_chunk=nop,
        set_meta=nop,
        record_failure=nop,
        is_cancel_requested=lambda: False,
    )
    assert ctx.cas_meta(KEY, None, _rec("a" * 32)) is True
    assert ctx.cas_meta(KEY, None, _rec("b" * 32)) is False
    assert _legacy_meta(store, job)[KEY] == _rec("a" * 32)
    # the loser's re-read: the committed row, not the claim-time snapshot
    now = ctx.meta_now()
    assert now is not None and now[KEY] == _rec("a" * 32)
    assert KEY not in ctx.meta

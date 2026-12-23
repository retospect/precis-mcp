"""Two-connection compare-and-set races on a single key of a run."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import psycopg
import pytest

from precis import jobrun as api
from precis.testing import jobrun as _fixtures
from precis.testing.jobrun import _Database
from tests import test_claim_callbacks as callbacks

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


job_store_connection = _fixtures.job_store_connection
node = callbacks.node


def test_the_dispatch_context_port_commits_one_key(store: Any, node: Any) -> None:
    conn, _ = node
    lost, ctx = callbacks._pair(node, store)
    with pytest.raises(RuntimeError, match="lost its claim"):
        lost.cas_meta(KEY, None, _rec("0" * 32))
    job = ctx.ref_id
    assert ctx.cas_meta(KEY, None, _rec("a" * 32)) is True
    assert ctx.cas_meta(KEY, None, _rec("b" * 32)) is False
    run = api.get(conn, job)
    assert run and run.data[KEY] == _rec("a" * 32)
    # the loser's re-read: the committed row, not the claim-time snapshot
    now = ctx.meta_now()
    assert now is not None and now[KEY] == _rec("a" * 32)
    assert KEY not in ctx.meta

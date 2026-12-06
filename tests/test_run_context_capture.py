"""A planner tick keeps its assembled prompt input on its run under the switch."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from precis import jobapi, jobrun
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.utils.prompt import Block, Layer, capture
from precis.workers.job_types import plan_tick
from precis_web import env_context

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
pytestmark = [pytest.mark.db, pytest.mark.usefixtures("job_run_enabled")]
BLOCKS = [
    Block(id="a.cached", layer=Layer.CACHED, text="cached body"),
    Block(id="b.variable", layer=Layer.VARIABLE, text="variable body"),
]


@pytest.fixture
def old_writes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Every id the old capture would have written into ``refs``."""
    seen: list[int] = []
    monkeypatch.setattr(
        capture, "_write", lambda _conn, ref_id, _meta: seen.append(ref_id)
    )
    return seen


def _run(conn: psycopg.Connection[Any]) -> int:
    number, created = jobrun.put(
        conn, "plan_tick", "claude_inproc", jobapi.WORKER_ACTOR
    )
    assert created
    conn.commit()
    return number


def test_capture_lands_on_the_run_and_the_context_page_finds_it(
    store: Store, job_store_connection: psycopg.Connection[Any], old_writes: list[int]
) -> None:
    conn = job_store_connection
    run = _run(conn)
    plan_tick._capture_context(store, run, BLOCKS)

    assert old_writes == []
    current = jobrun.get(conn, run)
    assert current is not None
    assert current.data["assembled_context"] == [
        {"id": "a.cached", "layer": "cached", "text": "cached body"},
        {"id": "b.variable", "layer": "variable", "text": "variable body"},
    ]
    assert "assembled_context_at" in current.data
    found = env_context._last_context_capture(conn, "plan_tick")
    assert found is not None
    assert found[0] == run
    assert found[1]["assembled_context"] == current.data["assembled_context"]


def test_empty_blocks_write_nothing(
    store: Store, job_store_connection: psycopg.Connection[Any], old_writes: list[int]
) -> None:
    conn = job_store_connection
    run = _run(conn)
    plan_tick._capture_context(store, run, [])
    current = jobrun.get(conn, run)
    assert current is not None and "assembled_context" not in (current.data or {})
    assert old_writes == []
    assert env_context._last_context_capture(conn, "plan_tick") is None


def test_a_failed_capture_is_logged_not_raised(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    old_writes: list[int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    run = _run(job_store_connection)
    plan_tick._capture_context(store, run, ["not", "a", "block"])
    assert "failed to capture assembled context" in caplog.text
    assert old_writes == []


def test_switch_off_keeps_the_old_capture(
    store: Store, monkeypatch: pytest.MonkeyPatch, old_writes: list[int]
) -> None:
    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    plan_tick._capture_context(store, 12345, BLOCKS)
    assert old_writes == [12345]

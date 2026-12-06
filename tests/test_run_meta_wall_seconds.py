"""A finished run's rebuilt metadata carries ``wall_s`` as the old stamp wrote it."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any

from precis import jobapi

FINISHED = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def _run(**fields: Any) -> jobapi.Run:
    blank: dict[str, Any] = {f.name: None for f in dataclasses.fields(jobapi.Run)}
    blank.update(
        id=1,
        attempt=1,
        job_type="reader_test",
        executor="job_inproc",
        origin="background",
        prio=5,
        state="queued",
        reclaims=0,
        handle_open=False,
        created_by=jobapi.WORKER_ACTOR,
    )
    blank.update(fields)
    return jobapi.Run(**blank)


def test_finished_run_has_seconds_from_first_start_rounded() -> None:
    run = _run(
        state="succeeded",
        started_at=FINISHED - timedelta(seconds=83, milliseconds=460),
        finished_at=FINISHED,
    )
    assert jobapi.run_meta(run)["wall_s"] == 83.5


def test_finished_run_that_never_started_has_zero() -> None:
    run = _run(state="cancelled", started_at=None, finished_at=FINISHED)
    assert jobapi.run_meta(run)["wall_s"] == 0.0


def test_live_run_has_no_wall_seconds() -> None:
    run = _run(state="running", started_at=FINISHED, finished_at=None)
    assert "wall_s" not in jobapi.run_meta(run)

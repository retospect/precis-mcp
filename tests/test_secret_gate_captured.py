"""Captured output (job transcripts, agentlog, alerts, doctor reports) is
masked on store -- the record is kept, the credential is not."""

from __future__ import annotations

import logging
from typing import Any

import psycopg
import pytest

from precis import agentlog, jobrun
from precis.alerts import raise_alert
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.utils.secret_scan import mask_secrets_deep
from precis.workers.executors._common import append_chunk, set_meta

# Runtime-assembled so the source holds no literal credential.
SECRET = "gh" + "p_" + ("aB3dE5fG7hJ9kL1mN3pQ" + "5rS7tU9vW1xY3zA5")


def test_mask_deep_walks_containers_and_keeps_clean_values() -> None:
    val = {"a": ["x " + SECRET, 3, {"b": "fine"}], "n": None, "t": ("ok",)}
    out = mask_secrets_deep(val)
    assert SECRET not in repr(out)
    assert "<redacted:github token>" in out["a"][0]
    assert out["a"][1:] == [3, {"b": "fine"}]
    assert out["n"] is None
    clean = {"k": "plain"}
    assert mask_secrets_deep(clean) == clean


job_store_connection = fixtures.job_store_connection
job_run_enabled = fixtures.job_run_enabled


@pytest.fixture
def job(job_store_connection: psycopg.Connection[Any], job_run_enabled: None) -> int:
    number, created = jobrun.put(
        job_store_connection, "capture", "job_inproc", "worker", thing=True
    )
    assert created
    return number


def test_set_meta_masks_transcript(
    job_store_connection: psycopg.Connection[Any],
    job: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn = job_store_connection
    with caplog.at_level(logging.WARNING, logger="precis.utils.secret_scan"):
        set_meta(
            conn,
            job,
            transcript='{"type":"assistant","text":"export T=' + SECRET + '"}',
            wall_seconds=3,
        )
    run = jobrun.get(conn, job)
    assert run is not None
    assert SECRET not in str(run.data)
    assert "<redacted:" in run.data["transcript"]
    assert run.data["wall_seconds"] == 3
    assert SECRET not in caplog.text


def test_set_meta_clean_transcript_unchanged(
    job_store_connection: psycopg.Connection[Any], job: int
) -> None:
    conn = job_store_connection
    set_meta(conn, job, transcript="did the thing, 12 tools")
    run = jobrun.get(conn, job)
    assert run is not None and run.data["transcript"] == "did the thing, 12 tools"


@pytest.mark.parametrize(
    "kind", ["job_event", "job_summary", "job_result", "job_failure_detail"]
)
def test_append_chunk_masks_job_event_text(
    store: Store, job_store_connection: psycopg.Connection[Any], job: int, kind: str
) -> None:
    conn = job_store_connection
    append_chunk(store, job, kind, "token " + SECRET, conn=conn)
    [event] = jobrun.history(conn, [job], names=[kind.replace("_", ".", 1)])
    assert SECRET not in str(event.payload)
    assert event.payload == {"text": "token <redacted:github token>"}


def test_closed_run_masks_failure_text(
    job_store_connection: psycopg.Connection[Any], job: int
) -> None:
    from precis.workers import state_runs

    conn = job_store_connection
    stopped = state_runs.close(conn, job, "failed", error="failed " + SECRET)
    assert stopped is not None
    assert stopped.error == "failed <redacted:github token>"


def test_agentlog_prompt_and_result_masked(store: Store) -> None:
    lid = agentlog.open_log(
        store, source="plan_tick", title="t", prompt="env " + SECRET
    )
    agentlog.finalize_log(store, log_id=lid, status="ok", result="leaked " + SECRET)
    agentlog.stash_checkpoint(store, log_id=lid, checkpoint={"raw": SECRET})
    ref = store.get_ref(kind="agentlog", id=lid)
    assert ref is not None
    assert SECRET not in str(ref.meta)
    assert ref.meta["status"] == "ok"


def test_alert_title_detail_and_extra_masked(store: Store) -> None:
    aid, _ = raise_alert(
        store,
        source="nursery:spin-loop",
        fingerprint="spin-loop:77",
        title="boom " + SECRET,
        detail="argv: --token " + SECRET,
        extra_meta={"cmd": SECRET},
    )
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT title, meta FROM refs WHERE ref_id = %s", (aid,)
        ).fetchone()
    assert row is not None
    title, meta = row
    assert SECRET not in title + str(meta)
    assert "<redacted:" in meta["detail"]

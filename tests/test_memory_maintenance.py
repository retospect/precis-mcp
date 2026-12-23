"""Disposable backlog and garden tests with local model substitutes only."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Pool

from precis import jobrun
from precis.content.kinds.seal import SealHandler
from precis.derive import loop, maintenance
from precis.flow import garden
from precis.testing import jobrun as fixtures
from precis.testing.content import ACTOR, derive_result_rows, derive_work_rows
from tests.test_derive_worker import TEXT, BorrowedPool, FakeEmbedder, FakeModel

job_store_connection = fixtures.job_store_connection


@pytest.mark.db
def test_top_up(job_store_connection: psycopg.Connection[Any]) -> None:
    db = job_store_connection
    from precis.testing.content import expire_claims, reset_derive_backlog

    reset_derive_backlog(db)
    assert maintenance.top_up(db) == {"derive_vector": 0, "derive_summary": 0}
    writer = Content(db, actor=ACTOR)
    short = writer.put("memory", text="é" * 1024)
    db.execute("SELECT core._work_put(%s,'summary_vector')", (short.id,))
    assert maintenance.top_up(db) == {"derive_vector": 1, "derive_summary": 0}
    assert [w[0] for w in derive_work_rows(db, short.id)] == ["vector"]
    expire_claims(db)
    assert maintenance.top_up(db)["derive_vector"] == 1
    db.execute(
        "SELECT core.put('todo',%s,text=>'tiny') FROM generate_series(1,425)",
        (ACTOR,),
    )
    assert maintenance.top_up(db) == {"derive_vector": 5, "derive_summary": 0}
    db.execute(
        "SELECT core.put('memory',%s,text=>repeat('x',2049)) FROM generate_series(1,10000)",
        (ACTOR,),
    )
    assert maintenance.top_up(db) == {"derive_vector": 5, "derive_summary": 5}
    for _ in range(5):
        jobrun.put(db, "derive_vector", "job_inproc", ACTOR, prio=8)
    assert maintenance.top_up(db) == {"derive_vector": 0, "derive_summary": 5}


def test_consume_chunks_stop_on_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    calls = []

    def drain(
        pool: Pool, *, artifacts: tuple[str], batch: int, **kw: Any
    ) -> dict[str, dict[str, int]]:
        calls.append((artifacts[0], batch))
        return {artifacts[0]: {"ok": 0, "claimed": 0}}

    monkeypatch.setattr(loop, "drain_once", drain)
    for job in maintenance.POOLS:
        maintenance.consume(
            cast(Pool, Mock()),
            job,
            now,
            alive=lambda: True,
            clock=lambda: now,
            backend=FakeEmbedder,
        )
        maintenance.consume(
            cast(Pool, Mock()),
            job,
            now - timedelta(minutes=8),
            alive=lambda: True,
            clock=lambda: now,
            backend=FakeEmbedder,
        )
    assert calls == [("vector", 100), ("summary_vector", 100), ("summary", 10)]


@pytest.mark.db
def test_worker_stops_within_a_claimed_batch(
    content_db: psycopg.Connection[Any], content: Content
) -> None:
    from precis.testing.content import reset_derive_backlog

    reset_derive_backlog(content_db)
    writer = Content(content_db, actor=ACTOR)
    for n in range(3):
        writer.put("memory", text=f"Batch item {n}")
    started = datetime.now(UTC)
    now = started

    def advance() -> None:
        nonlocal now
        now = started + maintenance.WALL

    embedder = FakeEmbedder(advance)
    result = maintenance.consume(
        BorrowedPool(content_db),
        "derive_vector",
        started,
        alive=lambda: True,
        clock=lambda: now,
        backend=lambda: embedder,
    )
    assert result == 1
    assert len(embedder.calls) == 1


@pytest.mark.db
def test_long_and_shrunk_sealed_memory(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = content_db
    writer = Content(db, actor=ACTOR)
    row = writer.put("memory", text=TEXT * 10)
    handler = SealHandler(
        SimpleNamespace(connection=lambda: nullcontext(db)), actor=ACTOR
    )
    monkeypatch.setattr("precis.content._configured_embedder", lambda conn: None)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,seal")
    key = handler.put(id=row.id, level="human", expect=row.hash.hex()).ref_id
    assert key
    pool = BorrowedPool(db)
    loop.drain_once(pool, artifacts=("summary",), model=FakeModel())
    assert {w[0] for w in derive_work_rows(db, row.id)} == {"vector", "summary_vector"}
    loop.drain_once(pool, artifacts=("vector", "summary_vector"), embed=FakeEmbedder())
    assert {v[1] for v in derive_result_rows(db, row.id)["vectors"]} == {
        "body",
        "summary",
    }
    assert content.get(row.id)[0].hash == row.hash
    assert handler.get(id=key, view="full").ref_id == key
    writer.edit(row.id, text="short")
    saved = derive_result_rows(db, row.id)
    assert not saved["summaries"] and not saved["vectors"]
    counts = loop.drain_once(pool, artifacts=("summary",), model=FakeModel())
    assert counts["summary"]["skipped"] == 1


@pytest.mark.db
def test_garden_rechecks_each_note_and_dedups_review(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = content_db
    rows = [
        content.put("memory", title="Working", text=f"Before {n}") for n in range(5)
    ]
    notes = garden.candidates(db)
    assert [n["id"] for n in notes] == [r.id for r in rows]
    assert "OUTCOMES OK BLOCK" in garden.propose(notes)
    assert "OUTCOMES OK RETRY BLOCK" in garden.review(notes, {"actions": []})
    content.edit(rows[0].id, text="Edited independently")
    monkeypatch.setattr("precis.content._configured_embedder", lambda conn: None)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,seal")
    seal = SealHandler(SimpleNamespace(connection=lambda: nullcontext(db)), actor=ACTOR)
    seal.put(id=rows[1].id, level="human", expect=rows[1].hash.hex())
    assert notes[1] not in garden.candidates(db)
    actions = [
        {**note, "op": "edit", "old": "Before", "new": "After"} for note in notes[:3]
    ]
    actions.extend(
        [
            {**notes[3], "op": "review", "text": "Review this."},
            {**notes[4], "op": "link", "target": notes[3]["id"]},
        ]
    )
    proposal = {"actions": actions}
    verdict = {"outcome": "OK", "decision": "apply"}
    assert garden.apply(db, notes, proposal, verdict) == 3
    garden.apply(db, notes, proposal, verdict)
    assert content.find(types="todo", count=True) == 1
    assert len(content.links(rows[4].id, types="related-to")) == 1
    assert [r.text for r in content.get([r.id for r in rows[:3]])] == [
        "Edited independently",
        "Before 1",
        "After 2",
    ]
    assert db.execute(
        "SELECT count(*) FROM core.attention WHERE dreamt_at IS NOT NULL"
    ).fetchone() == (3,)
    assert garden.apply(db, [notes[0]], {}, {"outcome": "RETRY"}) == 0
    assert db.execute(
        "SELECT count(*) FROM core.attention WHERE dreamt_at IS NOT NULL"
    ).fetchone() == (3,)
    fresh = garden.candidates(db)
    for verdict in [{"outcome": "BLOCK"}, {"outcome": "OK", "decision": "discard"}]:
        garden.apply(db, fresh, {}, verdict)
    assert db.execute(
        "SELECT count(*) FROM core.attention WHERE dreamt_at IS NOT NULL"
    ).fetchone() == (4,)

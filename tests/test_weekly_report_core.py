"""Weekly report gripe tables read core records; the draft write skips on core."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis.reports import gripes, weekly
from precis.testing.content import (
    register_type,
    registry_rows,
    seed_created_at,
    seed_tag_set_at,
)
from precis.workers.job_types import weekly_report

LO = datetime(2026, 11, 1, tzinfo=UTC)
HI = LO + timedelta(days=7)
NOW = HI + timedelta(days=3)


@pytest.fixture
def core(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> Content:
    if "gripe" not in registry_rows(content_db):
        register_type(content_db, type="gripe", code="gr")
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    return content


def _gripe(
    db: psycopg.Connection[Any],
    content: Content,
    when: datetime,
    *tags: str,
    closed_at: datetime | None = None,
) -> int:
    row = content.put("gripe", title="g", text="body", tags=["STATUS:open", *tags])
    seed_created_at(db, row.id, when)
    if closed_at is not None:
        content.tag(row.id, add=["STATUS:done"])
        seed_tag_set_at(db, record=row.id, tag="STATUS:done", at=closed_at)
    return row.id


def test_counts_match_seeded_core_fixture(
    core: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gripes, "_PAGE", 2)
    inside = LO + timedelta(days=1)
    _gripe(content_db, core, inside, "origin-class:agent", "goal:ship")
    _gripe(content_db, core, inside, closed_at=inside)
    _gripe(content_db, core, LO - timedelta(days=9), closed_at=inside)
    _gripe(content_db, core, HI + timedelta(days=1), closed_at=HI + timedelta(days=1))
    _gripe(content_db, core, LO - timedelta(days=2))
    out = gripes.tables(content_db, LO, HI, now=NOW)
    assert out["Gripes filed and closed"] == [
        {"event": "filed", "count": 2},
        {"event": "closed", "count": 2},
    ]
    assert out["Gripes by origin and goal"] == [
        {"event": "filed", "axis": "goal", "value": "ship", "count": 1},
        {"event": "filed", "axis": "origin-class", "value": "agent", "count": 1},
    ]
    assert len(out["Open gripes"]) == 2
    assert max(r["age_days"] for r in out["Open gripes"]) == 12


def test_collect_uses_core_tables_on_copied_db_without_core_kinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    store = MagicMock()
    copied = MagicMock(return_value=True)
    monkeypatch.setattr(api, "is_copied", copied)
    conn = store.pool.connection.return_value.__enter__.return_value
    tables = {
        "Gripes filed and closed": [{"event": "filed", "count": 7}],
        "Gripes by origin and goal": [],
        "Open gripes": [{"gripe": 1, "created_UTC": LO, "age_days": 3}],
    }

    def fake(connection: Any, since: datetime, until: datetime) -> dict[str, Any]:
        assert (connection, since, until) == (conn, LO, HI)
        conn.execute.assert_called_once_with(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
        )
        return tables

    monkeypatch.setattr(gripes, "tables", fake)
    monkeypatch.setattr(weekly, "_job_counts", lambda *a: [])
    monkeypatch.setattr(weekly, "_releases", lambda *a: [])
    monkeypatch.setattr(weekly, "_land_success", lambda *a: [])
    monkeypatch.setattr(
        weekly.job_history_outside, "weekly_active_quests", lambda *a, **k: []
    )
    monkeypatch.setattr(weekly, "git_rows", lambda *a: [])
    data = weekly.collect(store, LO, HI)
    copied.assert_called_once_with(store)
    assert data["Gripes filed and closed"] == [{"event": "filed", "count": 7}]
    assert data["Gripes by origin and goal"] == [
        {"note": "origin/goal not stamped yet"}
    ]
    assert data["Open gripes"] == tables["Open gripes"]
    assert data["Open gripe ages (current snapshot)"][1] == {"age": "1-7d", "count": 1}


@pytest.mark.parametrize(("copied", "kinds"), [(True, ""), (False, "gripe")])
def test_draft_step_follows_copy_ledger(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    copied: bool,
    kinds: str,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", kinds)
    copy_check = MagicMock(return_value=copied)
    monkeypatch.setattr(weekly_report, "is_copied", copy_check)
    wrote = MagicMock()
    data: weekly.Rows = {"T": []}
    monkeypatch.setattr(weekly_report, "write_tables", wrote)
    monkeypatch.setattr(weekly_report, "collect", lambda *a: data)
    ctx = MagicMock()
    ctx.meta = {"params": {"draft": "d1", "section": "s1"}}
    with caplog.at_level("INFO"):
        weekly_report._dispatch(ctx, weekly_report.SPEC)
    copy_check.assert_called_once_with(ctx.store)
    if copied:
        wrote.assert_not_called()
    else:
        wrote.assert_called_once_with(ctx.store, "d1", "s1", data)
    ctx.record_failure.assert_not_called()
    ctx.append_chunk.assert_called_once_with(
        "job_summary", weekly.render_markdown(data)
    )
    assert caplog.text.count("draft write skipped on core") == int(copied)

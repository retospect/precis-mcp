"""The weekly report on a copied database: one layout read, nothing frozen read.

Runs on a real database: the copy ledger is complete, the old content tables
are renamed away for the test's transaction, and each old ``Store`` door
fails the test, so a section that still reads a frozen table fails here
instead of printing the numbers of the copy day. Nothing in ``weekly`` is
mocked.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis import jobapi, jobrun
from precis.port.runner import Runner
from precis.reports import weekly
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.testing.content import register_type, registry_rows
from precis.workers.job_types import weekly_report

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
pytestmark = [pytest.mark.db, pytest.mark.usefixtures("job_run_enabled")]

NOW = datetime.now(UTC)
LO = NOW - timedelta(days=7)
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")


class Ctx:
    """The job context the dispatcher reads and writes."""

    def __init__(self, store: Any, params: dict[str, str]) -> None:
        self.store = store
        self.meta: dict[str, Any] = {"params": params}
        self.chunks: list[tuple[str, str]] = []
        self.failures: list[tuple[str, dict[str, Any]]] = []
        self.set: dict[str, Any] = {}

    def append_chunk(self, kind: str, text: str) -> None:
        self.chunks.append((kind, text))

    def set_meta(self, **values: Any) -> None:
        self.set.update(values)

    def record_failure(self, reason: str, **kwargs: Any) -> None:
        self.failures.append((reason, kwargs))


class _SharedConnection:
    """The test's one open transaction, standing in for a fresh pool connection.

    The report starts its gripe snapshot with ``SET TRANSACTION ISOLATION
    LEVEL``, which a connection that already ran a statement refuses; the
    fixture's connection has, so that one statement is swallowed here.
    """

    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self._connection = connection

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(query, str) and query.startswith("SET TRANSACTION"):
            return None
        return self._connection.execute(query, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


def _ledger(connection: psycopg.Connection[Any]) -> None:
    connection.execute("CREATE SCHEMA IF NOT EXISTS port")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS port.step (step integer PRIMARY KEY, "
        "started timestamptz NOT NULL, finished timestamptz, rows_written bigint, "
        "checksum text NOT NULL)"
    )
    for step in Runner().steps:
        connection.execute(
            "INSERT INTO port.step(step, checksum, started, finished, rows_written) "
            "VALUES (%s, %s, clock_timestamp(), clock_timestamp(), 0)",
            (step.step, step.checksum),
        )


@pytest.fixture
def copied_store(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> Store:
    """A store whose database is copied: complete ledger, old tables gone."""
    connection = job_store_connection
    if "gripe" not in registry_rows(connection):
        register_type(connection, type="gripe", code="gr")
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,gripe")
    monkeypatch.setattr(api, "bind", lambda conn, **kw: content)
    monkeypatch.setattr(
        store.pool, "connection", lambda: nullcontext(_SharedConnection(connection))
    )
    for name in ("tx", "get_ref", "insert_ref", "add_tag", "tags_for", "atomic"):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    monkeypatch.setattr(
        store, "drafts", Mock(side_effect=AssertionError("old draft store"))
    )
    _ledger(connection)
    connection.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        connection.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    return store


def _quest_tick(connection: psycopg.Connection[Any]) -> int:
    number, created = jobrun.put(
        connection,
        "quest_tick",
        "job_inproc",
        jobapi.WORKER_ACTOR,
        params={"quest_id": "7"},
        origin="background",
    )
    assert created
    then = NOW - timedelta(days=1)
    fixtures.seed_run_fields(connection, number, created_at=then, queued_at=then)
    return number


def _count_ledger_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    reads: list[int] = []
    real = Runner.copied

    def counted(self: Runner, connection: psycopg.Connection[Any]) -> bool:
        reads.append(1)
        return real(self, connection)

    monkeypatch.setattr(Runner, "copied", counted)
    return reads


def test_collect_reads_no_frozen_table_and_active_quests_stands_down(
    copied_store: Store, job_store_connection: psycopg.Connection[Any]
) -> None:
    _quest_tick(job_store_connection)
    data = weekly.collect(copied_store, LO, NOW)
    quests = data["Active quests"]
    assert len(quests) == 1 and "note" in quests[0]
    assert "stood down" in quests[0]["note"]
    assert all("ticks" not in row for row in quests)
    jobs = {(r["job_type"], r["state"]): r["count"] for r in data["Jobs"]}
    assert jobs[("quest_tick", "queued")] == 1


def test_a_skipped_draft_write_is_in_the_summary_and_the_meta(
    copied_store: Store,
) -> None:
    ctx = Ctx(copied_store, {"draft": "dr1", "section": "s1"})
    weekly_report._dispatch(ctx, weekly_report.SPEC)
    assert ctx.failures == []
    ((kind, summary),) = ctx.chunks
    assert kind == "job_summary"
    assert "Draft write" in summary and "skipped" in summary
    report = ctx.set["weekly_report"]
    assert report["draft_write"].startswith("skipped")
    assert report["layout"] == "copied"


def test_write_tables_refuses_by_name_on_a_copied_database(
    copied_store: Store,
) -> None:
    with pytest.raises(weekly.FrozenLayout, match="write_tables"):
        weekly.write_tables(copied_store, "dr1", "s1", {"T": []})
    # Inside an operation's decision it refuses without reading the ledger
    # again or touching the store at all.
    store = Mock()
    with weekly.decided(store, True), pytest.raises(weekly.FrozenLayout):
        weekly.write_tables(store, "dr1", "s1", {"T": []})
    assert store.mock_calls == []


def test_a_decision_about_another_database_does_not_vouch_for_the_destination(
    copied_store: Store,
) -> None:
    """Review 1 repro: rows collected on an uncopied database, written to a
    copied one, are refused before any draft access (the poisoned store
    fails with AssertionError, not FrozenLayout, if the writer reaches it)."""
    elsewhere = Mock()
    with weekly.decided(elsewhere, False), pytest.raises(weekly.FrozenLayout):
        weekly.write_tables(copied_store, "dr1", "s1", {"T": []})
    assert elsewhere.mock_calls == []


def _on_shared_connection(
    store: Store, connection: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        store.pool, "connection", lambda: nullcontext(_SharedConnection(connection))
    )


def test_rows_collected_before_the_copy_do_not_vouch_after_it(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 2 repro: a report collected while the copy was incomplete, then
    written through the same store once the ledger is complete, is refused
    by the destination's ledger before any draft access."""
    _on_shared_connection(store, job_store_connection, monkeypatch)
    ledger = {"copied": False, "reads": 0}

    def is_copied(_store: Any) -> bool:
        ledger["reads"] += 1
        return bool(ledger["copied"])

    monkeypatch.setattr(api, "is_copied", is_copied)
    data = weekly.collect(store, LO, NOW)
    ledger["copied"] = True
    for name in ("get_ref", "atomic"):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    monkeypatch.setattr(
        store, "drafts", Mock(side_effect=AssertionError("old draft store"))
    )
    with pytest.raises(weekly.FrozenLayout, match="write_tables"):
        weekly.write_tables(store, "dr1", "s1", data)
    assert ledger["reads"] == 2


def test_active_quests_stands_down_when_quests_are_old_and_jobs_are_runs(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review repro: an uncopied database with job.run selected. A simulation
    recorded only in job.run must not read as zero in Active quests."""
    _on_shared_connection(store, job_store_connection, monkeypatch)
    monkeypatch.setattr(
        weekly.job_history_outside,
        "weekly_active_quests",
        Mock(side_effect=AssertionError("legacy quest statement")),
    )
    number, _ = jobrun.put(
        job_store_connection,
        "pourbaix_bulk",
        "job_inproc",
        jobapi.WORKER_ACTOR,
        params={"quest_id": "7"},
        origin="background",
    )
    then = NOW - timedelta(days=1)
    fixtures.seed_run_fields(
        job_store_connection, number, created_at=then, queued_at=then
    )
    with weekly.decided(store, False):
        data = weekly.collect(store, LO, NOW)
    (row,) = data["Active quests"]
    assert "stood down" in row["note"] and "job.run" in row["note"]
    jobs = {(r["job_type"], r["class"]): r["count"] for r in data["Jobs"]}
    assert jobs[("pourbaix_bulk", "simulation")] == 1


def test_an_unreadable_ledger_is_an_infra_failure_with_its_own_message(
    copied_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(self: Runner, connection: psycopg.Connection[Any]) -> bool:
        raise psycopg.errors.InsufficientPrivilege("permission denied for schema port")

    monkeypatch.setattr(Runner, "copied", denied)
    ctx = Ctx(copied_store, {})
    weekly_report._dispatch(ctx, weekly_report.SPEC)
    ((reason, kwargs),) = ctx.failures
    assert "copy ledger port.step" in reason and "precis migrate" in reason
    assert "check params" not in reason
    assert kwargs.get("failure_class") == "infra"
    assert ctx.chunks == []


def test_bad_parameters_keep_the_params_hint(copied_store: Store) -> None:
    ctx = Ctx(copied_store, {"draft": "dr1"})
    weekly_report._dispatch(ctx, weekly_report.SPEC)
    ((reason, kwargs),) = ctx.failures
    assert "draft and section must be supplied together" in reason
    assert "check params" in reason
    assert kwargs.get("failure_class") is None


def test_a_configuration_error_is_infra_not_a_params_error(
    copied_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review repro: valid parameters, PRECIS_JOB_RUN=0."""
    monkeypatch.setenv("PRECIS_JOB_RUN", "0")
    ctx = Ctx(copied_store, {})
    weekly_report._dispatch(ctx, weekly_report.SPEC)
    ((reason, kwargs),) = ctx.failures
    assert "PRECIS_JOB_RUN accepts only" in reason
    assert "check params" not in reason
    assert kwargs.get("failure_class") == "infra"


def test_a_draft_that_names_no_heading_keeps_the_params_hint(
    copied_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(weekly_report, "is_copied", lambda store: False)
    monkeypatch.setattr(weekly_report, "collect", lambda *a: {})

    def refuse(*args: Any) -> None:
        raise weekly.NoDraftHeading(
            "draft and section must identify a live draft heading"
        )

    monkeypatch.setattr(weekly_report, "write_tables", refuse)
    ctx = Ctx(copied_store, {"draft": "dr1", "section": "s1"})
    weekly_report._dispatch(ctx, weekly_report.SPEC)
    ((reason, kwargs),) = ctx.failures
    assert "live draft heading" in reason and "check params" in reason
    assert kwargs.get("failure_class") is None


@pytest.mark.parametrize("params", [{}, {"draft": "dr1", "section": "s1"}])
def test_the_ledger_is_read_once_per_job(
    copied_store: Store, monkeypatch: pytest.MonkeyPatch, params: dict[str, str]
) -> None:
    reads = _count_ledger_reads(monkeypatch)
    ctx = Ctx(copied_store, params)
    weekly_report._dispatch(ctx, weekly_report.SPEC)
    assert ctx.failures == []
    assert len(reads) == 1


def test_a_render_failure_in_the_draft_write_is_not_a_params_error(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 2 repro: a valid draft and heading, and a collected cell the
    table renderer refuses (an escape character in a Git scope). That is a
    ValueError subclass, but not a bad parameter."""
    project = store.insert_ref(kind="todo", slug=None, title="weekly project")
    ref, title = store.drafts.create_draft(
        name="weekly-copied-test", title="Weekly", project_ref_id=project.id
    )
    heading = store.drafts.add_chunks(
        ref_id=ref.id, chunk_kind="heading", text="Numbers", at={"after": title.dc}
    )[0]
    monkeypatch.setattr(weekly_report, "is_copied", lambda store: False)
    # The job's one read vouches for the write: a second read fails here.
    monkeypatch.setattr(
        api, "is_copied", Mock(side_effect=AssertionError("second ledger read"))
    )
    rows = {"Commits on main": [{"type": "fix", "scope": "a\x1bb", "count": 1}]}
    monkeypatch.setattr(weekly_report, "collect", lambda *a: rows)
    ctx = Ctx(store, {"draft": "weekly-copied-test", "section": heading.dc})
    weekly_report._dispatch(ctx, weekly_report.SPEC)
    ((reason, kwargs),) = ctx.failures
    assert "check params" not in reason
    assert kwargs.get("failure_class") == "infra"
    assert "second ledger read" not in reason


def test_a_bound_at_the_calendar_edge_is_a_params_error() -> None:
    """Review 2 repro: until=0001-01-01 and no since overflows the default
    window; it is recorded with the params hint, not raised out of the job."""
    ctx = Ctx(Mock(), {"until": "0001-01-01"})
    weekly_report._dispatch(ctx, weekly_report.SPEC)
    ((reason, kwargs),) = ctx.failures
    assert "check params" in reason
    assert kwargs.get("failure_class") is None
    assert ctx.chunks == []

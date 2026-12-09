"""The tool-call ledger on a copied database (gr8887526).

On a copied database the content kinds live in schema ``core`` and the old
content tables are frozen. ``tool_calls`` is operational, not content: it has
no foreign key to ``refs`` and is not one of the frozen tables. These tests
dispatch core kinds through the runtime with the old content tables renamed
away for the test's transaction and the old Store doors poisoned, then check
the four scope questions of the gripe:

1. a core call writes its ledger row;
2. its columns are right on core (``agentlog_id`` without an agentlog kind,
   ``result_ids`` naming core record ids, ``session_id``/``seq``);
3. every reader answers without an old content table;
4. a failed write is seen: one throttled WARNING, never a raise.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

import precis.content as api
from precis import serve_ledger, tool_ledger
from precis.config import PrecisConfig
from precis.content.kinds.gripe import GripeHandler
from precis.content.kinds.memory import MemoryHandler
from precis.default_tags import parse
from precis.dispatch import Hub, _try
from precis.handlers.gripe import GripeHandler as OldGripeHandler
from precis.handlers.memory import MemoryHandler as OldMemoryHandler
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, register_type, registry_rows

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")


class _Session:
    """A weakrefable stand-in for the MCP ``ctx.session``."""


def _forbid_old(store: Store, rt: PrecisRuntime, mp: pytest.MonkeyPatch) -> Mock:
    forbidden = Mock(side_effect=AssertionError("old store call"))
    for name in (
        "tx",
        "get_ref",
        "insert_ref",
        "stamp_ref_meta",
        "retire_ref",
        "add_tag",
        "remove_tag",
        "add_link",
        "tags_for",
        "resolve_handle",
        "fetch_refs_by_ids",
        "kind_for_slug",
    ):
        mp.setattr(store, name, forbidden)
    for name in ("_bump_ref_read", "_stamp_recalled", "_append_trust_line"):
        mp.setattr(rt, name, forbidden)
    return forbidden


@pytest.fixture
def copied(
    store: Store,
    content_db: psycopg.Connection[Any],
    content: Content,
) -> Iterator[tuple[PrecisRuntime, psycopg.Connection[Any]]]:
    """A runtime serving memory and gripe from core, old tables renamed away.

    Every pool connection is the fixture's one uncommitted transaction, so
    ``commit`` is a no-op here: the ledger's own commit would otherwise
    make the renames permanent on the shared test database.
    """
    # One context for setup and teardown: a failed rename still restores
    # the env, the embedder and the store's real pool.
    with pytest.MonkeyPatch.context() as mp:
        types = registry_rows(content_db)
        for slug, code in (("gripe", "gr"), ("gripe_comment", "gcm")):
            if slug not in types:
                register_type(content_db, type=slug, code=code)
        if "related-to" not in registry_rows(content_db, links=True):
            link_type_put(content_db, slug="related-to")
        mp.setenv("PRECIS_CORE_KINDS", "memory,gripe")
        mp.setenv("PRECIS_DEFAULT_TAGS", "project:ledger")
        mp.delenv("PRECIS_CURRENT_AGENTLOG", raising=False)
        mp.delenv("PRECIS_CURRENT_SOURCE", raising=False)
        mp.setattr(
            store, "pool", SimpleNamespace(connection=lambda: nullcontext(content_db))
        )
        mp.setattr(content_db, "commit", lambda: None)
        mp.setattr(api, "_configured_embedder", lambda connection: None)
        hub = Hub(store=store, copied_database=True)
        assert isinstance(_try(OldMemoryHandler, hub=hub), MemoryHandler)
        assert isinstance(_try(OldGripeHandler, hub=hub), GripeHandler)
        rt = PrecisRuntime(
            config=PrecisConfig(),
            hub=hub,
            default_tags_resolved=parse("project:ledger"),
        )
        assert rt.hub.copied_database
        forbidden = _forbid_old(store, rt, mp)
        content_db.execute("SET LOCAL lock_timeout = '5s'")
        for table in OLD_TABLES:
            content_db.execute(
                f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test"
            )
        with revision_context(actor=ACTOR):
            yield rt, content_db
        forbidden.assert_not_called()


def _rows(conn: psycopg.Connection[Any], where: str, *params: Any) -> list[Any]:
    return conn.execute(
        "SELECT verb, kind, outcome, agentlog_id, result_ids, session_id, seq, "
        "source, error_type FROM tool_calls WHERE " + where + " ORDER BY call_id",
        params,
    ).fetchall()


def _call(rt: PrecisRuntime, verb: str, **args: Any) -> str:
    body, failed = rt.dispatch_with_status(verb, args)
    assert not failed, body
    return body


# ── 1: a core call writes its row ────────────────────────────────────────


@pytest.mark.db
def test_core_calls_write_ledger_rows_with_old_tables_gone(
    copied: tuple[PrecisRuntime, psycopg.Connection[Any]], content: Content
) -> None:
    rt, conn = copied
    content.put("memory", title="Saffron", text="Saffron ledger probe")
    with serve_ledger.session_scope(_Session()):
        _call(rt, "put", kind="gripe", text="ledger probe gripe\nbody")
        _call(rt, "search", kind="memory", q="saffron", mode="words")
    rows = _rows(conn, "kind = ANY(%s)", ["gripe", "memory"])
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("put", "gripe", "ok"),
        ("search", "memory", "ok"),
    ]
    for table in OLD_TABLES:
        assert conn.execute("SELECT to_regclass(%s)", (table,)).fetchone() == (None,)


# ── 2: columns on core ───────────────────────────────────────────────────


@pytest.mark.db
def test_core_rows_carry_core_ids_session_seq_and_agentlog(
    copied: tuple[PrecisRuntime, psycopg.Connection[Any]],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``result_ids`` are core record ids, ``session_id``/``seq`` bind the
    session in order, and ``agentlog_id`` is stored verbatim: the column has
    no foreign key, so the agentlog kind being off core does not refuse it."""
    rt, conn = copied
    hits = {
        content.put("memory", title=t, text="Cardamom ledger probe").id
        for t in ("First", "Second")
    }
    monkeypatch.setenv("PRECIS_CURRENT_AGENTLOG", "987654321")
    monkeypatch.setenv("PRECIS_CURRENT_SOURCE", "ledger_probe")
    with serve_ledger.session_scope(_Session()):
        _call(rt, "search", kind="memory", q="cardamom", mode="words")
        put = _call(rt, "put", kind="gripe", text="ledger column probe")
    rows = _rows(conn, "source = %s", "ledger_probe")
    assert [(r[0], r[1]) for r in rows] == [("search", "memory"), ("put", "gripe")]
    search, put_row = rows
    assert set(search[4]) == hits
    found = conn.execute(
        "SELECT count(*) FROM core.record WHERE id = ANY(%s)", (search[4],)
    ).fetchone()
    assert found == (len(hits),)
    assert {r[3] for r in rows} == {987654321}
    assert search[5] is not None and put_row[5] == search[5]
    assert put_row[6] == search[6] + 1
    assert "gr" in put


# ── 3: the readers answer without an old table ───────────────────────────


@pytest.mark.db
def test_every_reader_answers_on_core(
    copied: tuple[PrecisRuntime, psycopg.Connection[Any]],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, conn = copied
    content.put("memory", title="Nutmeg", text="Nutmeg ledger probe")
    store = cast(Store, rt.store)
    monkeypatch.setenv("PRECIS_CURRENT_AGENTLOG", "987654322")
    session = _Session()
    with serve_ledger.session_scope(session):
        _call(rt, "search", kind="memory", q="nutmeg", mode="words")
        _call(rt, "get", kind="gripe", id="/open")
        route = tool_ledger.memory_route(store)
        sid, _ = tool_ledger.current_session_key()
    assert sid is not None
    assert route is not None
    assert [(r["verb"], r["kind"]) for r in route] == [("search", "memory")]

    total, runs = tool_ledger.calls_for_agentlog(store, 987654322)
    assert total == 2 and [r["kind"] for r in runs] == ["memory", "gripe"]

    mined = tool_ledger.calls_mining(store, agentlog=987654322, since_hours=1)
    assert mined["total"] == 2
    assert {(g["verb"], g["kind"]) for g in mined["groups"]} == {
        ("search", "memory"),
        ("get", "gripe"),
    }

    rolled = tool_ledger.sessions_rollup(store, session=sid, since_hours=1)
    (row,) = rolled["rows"]
    assert row["hops"] == 2 and row["calls_by_verb"] == {"search": 1, "get": 1}

    conn.execute(
        "UPDATE tool_calls SET ts = %s WHERE agentlog_id = %s AND verb = 'get'",
        (datetime(2000, 1, 1, tzinfo=UTC), 987654322),
    )
    assert tool_ledger.gc(store, retention_days=30) >= 1
    assert tool_ledger.calls_for_agentlog(store, 987654322)[0] == 1


# ── 4: a failed write is seen ────────────────────────────────────────────


class _BrokenPool:
    def connection(self) -> Any:
        raise psycopg.errors.InsufficientPrivilege("permission denied for tool_calls")


def _broken_store() -> Store:
    return cast(Store, SimpleNamespace(pool=_BrokenPool()))


def _record() -> tool_ledger.ToolCallRecord:
    return tool_ledger.ToolCallRecord(
        verb="get", kind="memory", input_keys=["id", "kind"], outcome="ok"
    )


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == tool_ledger.log.name and r.levelno >= logging.WARNING
    ]


def test_a_failed_write_warns_once_per_window_and_never_raises(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``record_call`` used to log a refused write at DEBUG only, so a dead
    ledger was silent. It warns once per window, then counts the rest."""
    clock = [1000.0]
    monkeypatch.setattr(tool_ledger.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        tool_ledger, "_WRITE_WARN", {"at": None, "quiet": 0}, raising=False
    )
    caplog.set_level(logging.DEBUG, logger=tool_ledger.log.name)

    for _ in range(3):
        tool_ledger.record_call(_broken_store(), _record())
    (first,) = _warnings(caplog)
    assert "InsufficientPrivilege" in first.getMessage()

    clock[0] += getattr(tool_ledger, "WRITE_WARN_INTERVAL_S", 300.0) + 1
    tool_ledger.record_call(_broken_store(), _record())
    first_again, second = _warnings(caplog)
    assert first_again is first
    # The next warning counts the failures the window kept quiet.
    assert "2 more" in second.getMessage()


def test_a_failing_warning_is_logged_at_debug_and_never_raises(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review repro: the reporter itself failing used to vanish in a bare
    ``pass``; it now leaves a DEBUG record with its traceback."""

    def broken(exc: Exception) -> None:
        raise RuntimeError("warning path broke")

    monkeypatch.setattr(tool_ledger, "_warn_write_failed", broken)
    caplog.set_level(logging.DEBUG, logger=tool_ledger.log.name)
    tool_ledger.record_call(_broken_store(), _record())
    reports = [
        r
        for r in caplog.records
        if r.name == tool_ledger.log.name
        and "write-failure warning failed" in r.getMessage()
    ]
    (report,) = reports
    assert report.levelno == logging.DEBUG and report.exc_info is not None

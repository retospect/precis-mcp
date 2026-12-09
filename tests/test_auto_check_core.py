"""``auto_check`` with todos on core content.

The old todo tables are frozen once the kind moves, so the pass must read
its candidates from core and flip, wake and park them there, never through
the old store doors or the old tables: each Store door fails the test, and
the old content tables are renamed away for the test's transaction, so raw
SQL on them fails too. The evaluators are not ported here; these tests use
``time_past``, which reads only the database clock.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.store import Store
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import read, status, write
from precis.workers.auto_check import run_auto_check_pass

pytestmark = pytest.mark.db

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")


def _forbid_old(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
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
        "append_event",
        "events_for",
    ):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(
            insert_chunks=Mock(side_effect=AssertionError("old chunks")),
            list_chunks_for_ref=Mock(side_effect=AssertionError("old chunks")),
        ),
    )


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    if "todo" not in registry_rows(content_db):
        register_type(content_db, type="todo", code="td")
    # The copy registered every old event source as a core actor.
    content_db.execute(
        "INSERT INTO core.actor (slug) VALUES ('auto-check') ON CONFLICT DO NOTHING"
    )
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo")
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    _forbid_old(store, monkeypatch)
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    return Content(content_db, actor=ACTOR)


def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).isoformat()


def _todo(
    content: Content,
    spec: dict[str, Any],
    *,
    state: str = "open",
    tags: tuple[str, ...] = (),
) -> int:
    row = content.put(
        "todo", title="probe", text="probe", tags=[f"STATUS:{state}", *tags]
    )
    write.stamp(content, row.id, {"auto_check": spec})
    return row.id


def _status(content: Content, id: int) -> str | None:
    return status.status(content.get(id)[0])


def _events(db: psycopg.Connection[Any], id: int) -> list[tuple[str, str]]:
    return [
        (str(event), str(actor))
        for event, actor in db.execute(
            "SELECT event, actor FROM core.event "
            "WHERE record = %s AND actor = 'auto-check' ORDER BY id",
            (id,),
        ).fetchall()
    ]


def _past() -> dict[str, Any]:
    return {"type": "time_past", "at": _iso(-timedelta(minutes=1))}


def test_a_passing_check_flips_the_core_todo_to_done(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    done = _todo(content, _past())
    waiting = _todo(content, {"type": "time_past", "at": _iso(timedelta(days=30))})
    closed = _todo(content, _past(), state="done")

    result = run_auto_check_pass(store, limit=50)

    assert (result.claimed, result.ok, result.failed) == (2, 1, 0)
    assert _status(content, done) == "done"
    assert _events(content_db, done) == [("auto-resolved", "auto-check")]
    assert _status(content, waiting) == "open"
    assert _events(content_db, waiting) == []
    assert _status(content, closed) == "done"
    assert _events(content_db, closed) == []
    # The spec stays on a resolved leaf, as on the old tables.
    assert read.value(content.get(done)[0], "auto_check")["type"] == "time_past"


def test_a_passed_timeout_flips_to_auto_timeout(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    gid = _todo(
        content,
        {
            "type": "time_past",
            "at": _iso(timedelta(days=365)),
            "timeout_at": _iso(-timedelta(hours=1)),
        },
        state="doing",
    )
    result = run_auto_check_pass(store, limit=50)
    assert (result.ok, result.failed) == (0, 1)
    assert _status(content, gid) == "auto-timeout"
    assert _events(content_db, gid) == [("auto-timeout", "auto-check")]


def test_on_resolve_open_wakes_once_and_consumes_the_spec(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    gid = _todo(
        content,
        _past() | {"on_resolve": "open"},
        state="paused",
        tags=("waiting-for:paper", "waiting-for:reply", "ask-user"),
    )
    result = run_auto_check_pass(store, limit=50)
    assert result.ok == 1
    row = content.get(gid)[0]
    assert status.status(row) == "open"
    assert sorted(row.tags) == ["STATUS:open", "ask-user"]
    assert read.value(row, "auto_check") is None
    assert _events(content_db, gid) == [("auto-woken", "auto-check")]

    again = run_auto_check_pass(store, limit=50)
    assert again.claimed == 0
    assert _events(content_db, gid) == [("auto-woken", "auto-check")]


@pytest.mark.parametrize(
    "holds",
    [
        ("child-failed",),
        ("child-failed:17",),
        ("child-failed", "child-failed:17", "child-failed:18"),
    ],
    ids=["copied", "numbered", "mixed"],
)
def test_resolving_a_child_job_check_clears_every_child_failed_hold(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    holds: tuple[str, ...],
) -> None:
    """Review repro: a native writer also tags ``child-failed:<job>``; the
    done leaf must keep none of them, and a tag that merely shares the
    prefix is not a hold."""
    from precis.workers import auto_check as module

    stuck = _todo(
        content,
        {"type": "child_job_succeeded"},
        tags=(*holds, "child-failed-final", "ask-user"),
    )
    # The evaluator itself reads the frozen tables; stand it in.
    monkeypatch.setattr(
        module, "evaluators", lambda: {"child_job_succeeded": lambda *a, **k: True}
    )
    monkeypatch.setattr(
        module, "_CORE_EVALUATORS", module._CORE_EVALUATORS | {"child_job_succeeded"}
    )
    run_auto_check_pass(store, limit=50)
    row = content.get(stuck)[0]
    assert sorted(row.tags) == ["STATUS:done", "ask-user", "child-failed-final"]
    assert _events(content_db, stuck) == [("auto-resolved", "auto-check")]


def test_flip_counts_the_holds_it_removed(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    from precis.todocore import autocheck

    spec = {"type": "child_job_succeeded"}
    gid = _todo(content, spec, tags=("child-failed", "child-failed:3"))
    removed = autocheck.flip(
        content_db,
        gid,
        spec=spec,
        to="done",
        event="auto-resolved",
        statuses={"open"},
        clear_child_failed=True,
    )
    assert removed == 2


def test_an_evaluator_that_reads_the_frozen_tables_leaves_the_leaf_pending(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review repro: ``ref_done`` reads its target's status from the frozen
    tables. A target done at the copy and open on core still answers true; the
    worker must not close the live dependent on that verdict."""
    from precis.workers import auto_check as module

    calls: list[int] = []

    def stale_true(*a: Any, **kw: Any) -> bool:
        calls.append(1)
        return True

    monkeypatch.setattr(module, "evaluators", lambda: {"ref_done": stale_true})
    target = _todo(content, {"type": "time_past", "at": _iso(timedelta(days=9))})
    dependent = _todo(content, {"type": "ref_done", "ref": f"td{target}"})
    result = run_auto_check_pass(store, limit=50)
    assert (result.ok, result.failed) == (0, 0)
    assert calls == []
    assert _status(content, dependent) == "open"
    assert _events(content_db, dependent) == []
    assert _status(content, target) == "open"


def test_a_frozen_evaluator_leaf_still_times_out(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    gid = _todo(
        content,
        {"type": "ref_done", "ref": "td1", "timeout_at": _iso(-timedelta(hours=1))},
    )
    result = run_auto_check_pass(store, limit=50)
    assert result.failed == 1
    assert _status(content, gid) == "auto-timeout"
    assert _events(content_db, gid) == [("auto-timeout", "auto-check")]


def test_a_bad_spec_is_parked_and_the_pass_goes_on(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = _todo(content, {"type": "time_past"})  # no ``at``: BadInput
    good = _todo(content, _past())
    result = run_auto_check_pass(store, limit=50)
    assert _status(content, bad) == "auto-timeout"
    assert _events(content_db, bad) == [("spec-error", "auto-check")]
    assert _status(content, good) == "done"
    assert result.ok == 1 and result.failed == 1
    # Parked once: the next pass looks at neither.
    assert run_auto_check_pass(store, limit=50).claimed == 0


def test_a_refused_flip_is_logged_and_the_next_leaf_is_processed(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from precis.todocore import autocheck

    bad = _todo(content, {"type": "time_past"})
    good = _todo(content, _past())
    real = autocheck.flip
    real_candidates = autocheck.candidates

    def refuse(connection: Any, id: int, **kw: Any) -> Any:
        if id == bad:
            raise RuntimeError("write refused")
        return real(connection, id, **kw)

    def bad_first(*a: Any, **kw: Any) -> Any:
        # The sample is random: the refused leaf must come first, or a pass
        # that stopped at the refusal would still look right.
        sample, total = real_candidates(*a, **kw)
        return sorted(sample, key=lambda c: c[0] != bad), total

    monkeypatch.setattr(autocheck, "flip", refuse)
    monkeypatch.setattr(autocheck, "candidates", bad_first)
    with caplog.at_level(logging.ERROR, logger="precis.workers.auto_check"):
        result = run_auto_check_pass(store, limit=50)
    assert _status(content, bad) == "open"
    assert _status(content, good) == "done"
    assert result.ok == 1
    assert any(f"id={bad}" in r.getMessage() for r in caplog.records)


def test_a_leaf_closed_since_it_was_read_is_left_alone(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another actor closes the leaf between the read and the flip: the flip
    must not overwrite that closure with auto-resolved."""
    from precis.todocore import autocheck

    gid = _todo(content, _past())
    real = autocheck.candidates

    def read_then_close(*a: Any, **kw: Any) -> Any:
        found = real(*a, **kw)
        content.tag(gid, add=["STATUS:won't-do"])
        return found

    monkeypatch.setattr(autocheck, "candidates", read_then_close)
    result = run_auto_check_pass(store, limit=50)
    assert (result.claimed, result.ok) == (1, 0)
    assert _status(content, gid) == "won't-do"
    assert _events(content_db, gid) == []


@pytest.mark.parametrize("later", ["wake", "resolve", "timeout", "bad"])
def test_a_spec_rewritten_since_it_was_read_is_left_alone(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    later: str,
) -> None:
    """Review repro: a due snooze is sampled, then its owner reschedules it
    for tomorrow. Waking, resolving, timing out or parking on the old
    verdict would consume or close the new spec."""
    from precis.todocore import autocheck

    old = {
        "wake": _past() | {"on_resolve": "open"},
        "resolve": _past(),
        "timeout": {
            "type": "time_past",
            "at": _iso(timedelta(days=9)),
            "timeout_at": _iso(-timedelta(hours=1)),
        },
        "bad": {"type": "time_past"},
    }[later]
    new = {"type": "time_past", "at": _iso(timedelta(days=1)), "on_resolve": "open"}
    gid = _todo(content, old, state="paused", tags=("waiting-for:paper",))
    real = autocheck.candidates

    def read_then_reschedule(*a: Any, **kw: Any) -> Any:
        found = real(*a, **kw)
        write.stamp(content, gid, {"auto_check": new})
        return found

    monkeypatch.setattr(autocheck, "candidates", read_then_reschedule)
    result = run_auto_check_pass(store, limit=50)
    assert (result.ok, result.failed) == (0, 0)
    row = content.get(gid)[0]
    assert read.value(row, "auto_check") == new
    assert sorted(row.tags) == ["STATUS:paused", "waiting-for:paper"]
    assert _events(content_db, gid) == []


def test_a_todo_with_no_status_tag_is_open(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    """Review repro: the tag door lets STATUS:open be removed, and a todo
    without a STATUS is open (the old read COALESCEd to open)."""
    gid = _todo(content, _past())
    content.tag(gid, remove=["STATUS:open"])
    assert _status(content, gid) is None
    result = run_auto_check_pass(store, limit=50)
    assert (result.claimed, result.ok) == (1, 1)
    assert _status(content, gid) == "done"
    assert _events(content_db, gid) == [("auto-resolved", "auto-check")]


@pytest.mark.parametrize(
    ("spec", "released"),
    [
        (_past(), True),
        (
            {
                "type": "time_past",
                "at": _iso(timedelta(days=9)),
                "timeout_at": _iso(-timedelta(hours=1)),
            },
            False,
        ),
    ],
    ids=["done", "auto-timeout"],
)
def test_done_releases_claim_leases_as_the_tag_door_does(
    store: Store, content: Content, spec: dict[str, Any], released: bool
) -> None:
    """Review repro: closing through the tag door drops ``claimed-by:*``;
    auto-resolving must too. Auto-timeout keeps them, as the door does."""
    gid = _todo(content, spec, tags=("claimed-by:worker-1", "ask-user"))
    run_auto_check_pass(store, limit=50)
    tags = set(content.get(gid)[0].tags)
    assert ("claimed-by:worker-1" in tags) is not released
    assert "ask-user" in tags


def test_the_pass_samples_up_to_the_limit_and_warns_when_saturated(
    store: Store, content: Content, caplog: pytest.LogCaptureFixture
) -> None:
    ids = [_todo(content, _past()) for _ in range(5)]
    with caplog.at_level(logging.WARNING, logger="precis.workers.auto_check"):
        result = run_auto_check_pass(store, limit=3)
    assert result.claimed == 3
    assert sum(_status(content, i) == "done" for i in ids) == 3
    assert any("pass limit" in r.getMessage() for r in caplog.records)


def test_the_old_tables_are_gone_for_the_test(
    content: Content, content_db: psycopg.Connection[Any]
) -> None:
    for table in OLD_TABLES:
        with pytest.raises(psycopg.errors.UndefinedTable), content_db.transaction():
            content_db.execute(f"SELECT 1 FROM public.{table} LIMIT 1")

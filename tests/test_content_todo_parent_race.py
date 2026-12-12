"""todo/put parent_id under contention (S3a; coordinator rule me8889419).

A parent retired while a todo/put waits to place under it, and an
inadmissible parent another transaction holds.

Another connection retires the parent and holds its transaction open. The
put, on its own connection, must wait at the parent's lock, read the parent
again once the retirement commits, and answer Gone. Without the lock it
reads the parent as live, judges it, and the insert's own placement check
(core._record_place) refuses it as a raw database exception. The data is
committed so both connections see it; the store fixture truncates it.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis.content import gate
from precis.content.handler import ConnectionSource
from precis.content.kinds.todo import TodoHandler
from precis.errors import Denied, Gone, NotFound
from precis.protocol import Response
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.testing.db import connection_dsn
from precis.utils.db import with_tcp_keepalive

pytestmark = pytest.mark.db


def _blocked(
    connection: psycopg.Connection[Any], waiter: int, holder: int, deadline: float
) -> bool:
    """Whether backend ``waiter`` waits on ``holder``, polled until the deadline."""
    while time.monotonic() < deadline:
        row = connection.execute(
            "SELECT %s = ANY(pg_catalog.pg_blocking_pids(%s))", (holder, waiter)
        ).fetchone()
        if row is not None and row[0]:
            return True
        time.sleep(0.05)
    return False


def _register(content_db: psycopg.Connection[Any]) -> None:
    types = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("todo_comment", "z2"),
        ("gripe", "gr"),
        ("gripe_comment", "z3"),
    ):
        if slug not in types:
            register_type(content_db, type=slug, code=code)


def _handler(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> TodoHandler:
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    return TodoHandler(cast(ConnectionSource, pool), actor=ACTOR)


def _other(content_db: psycopg.Connection[Any]) -> psycopg.Connection[Any]:
    return psycopg.connect(
        with_tcp_keepalive(connection_dsn(content_db)),
        connect_timeout=5,
        options="-clock_timeout=10000 -cstatement_timeout=15000",
    )


def test_a_parent_retired_while_the_put_waits_answers_gone(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(content_db)
    parent = content.put("todo", text="Plan root", tags=["STATUS:open"])
    content_db.commit()
    handler = _handler(content, content_db, monkeypatch)

    def place() -> Response:
        return handler.put(text="Child", parent_id=parent.id)

    placing = content_db.info.backend_pid
    with _other(content_db) as other:
        Content(other, actor=ACTOR).retire(parent.id)  # held, not committed
        retiring = other.info.backend_pid
        with ThreadPoolExecutor(max_workers=1) as worker:
            outcome = worker.submit(place)
            with psycopg.connect(
                with_tcp_keepalive(connection_dsn(content_db)), autocommit=True
            ) as watcher:
                # The placing call's own backend waits on the retiring one.
                assert _blocked(watcher, placing, retiring, time.monotonic() + 5), (
                    "the put never waited on the retirement"
                )
            other.commit()
            with pytest.raises(Gone) as refused:
                outcome.result(timeout=15)

    content_db.rollback()
    assert refused.value.cause == f"parent_id {parent.handle} is retired"
    assert content.find(types="todo", parent=parent.id, retired=True) == []


@pytest.mark.parametrize("inadmissible", ["hidden", "another kind"])
def test_an_inadmissible_parent_another_transaction_holds_answers_absent_at_once(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    inadmissible: str,
) -> None:
    """Admission is judged without a lock: a parent the caller may not see,
    or of another kind, answers as absent while another transaction still
    holds its row, and the call never waits on it."""
    _register(content_db)
    kind = "todo" if inadmissible == "hidden" else "gripe"
    held = content.put(kind, text="Held elsewhere", tags=["STATUS:open"])
    content_db.commit()
    handler = _handler(content, content_db, monkeypatch)

    def place() -> Response:
        if inadmissible == "another kind":
            # Readable, so only the kind check refuses it.
            return handler.put(text="Probe", parent_id=held.id)
        with gate.credential(lambda kind, id: id != held.id):
            return handler.put(text="Probe", parent_id=held.id)

    with _other(content_db) as other:
        Content(other, actor=ACTOR).lock([held.id], wait=True)  # held, open
        with ThreadPoolExecutor(max_workers=1) as worker:
            outcome = worker.submit(place)
            try:
                with pytest.raises(NotFound) as refused:
                    outcome.result(timeout=3)
            finally:
                other.rollback()  # lets a waiting call finish either way

    content_db.rollback()
    assert refused.value.cause == f"parent_id {held.id} is absent"
    assert content.find(types="todo", parent=held.id) == []


def test_a_plan_reopened_beside_the_put_answers_the_same_refusal(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex's race (review of 7c52eacd8): the root and the immediate parent
    are distinct, and another transaction reopens the closed root while the
    put runs. Placement reads no status, so the put answers the same
    refusal before and after the reopen commits, and never waits on it."""
    _register(content_db)
    root = content.put("todo", text="Old plan", tags=["plan-root", "STATUS:done"])
    step = content.put("todo", text="Step", tags=["STATUS:done"], parent=root.id)
    content_db.commit()
    handler = _handler(content, content_db, monkeypatch)

    def place() -> Response:
        return handler.put(text="Slipped in", parent_id=step.id)

    with _other(content_db) as other:
        Content(other, actor=ACTOR).tag(root.id, add=["STATUS:open"])  # held
        with ThreadPoolExecutor(max_workers=1) as worker:
            try:
                with pytest.raises(Denied) as during:
                    worker.submit(place).result(timeout=3)
            finally:
                other.commit()
            content_db.rollback()
            with pytest.raises(Denied) as after:
                worker.submit(place).result(timeout=3)

    content_db.rollback()
    expected = (
        f"parent_id {step.handle} belongs to plan {root.handle}; "
        "only the plan places todos inside it"
    )
    assert during.value.cause == expected and after.value.cause == expected
    assert content.find(types="todo", parent=step.id) == []

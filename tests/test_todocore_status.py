"""todocore.status answers the STATUS readers from core records."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import status


@pytest.fixture
def content(content_db: psycopg.Connection[Any]) -> Content:
    for slug, code in (("todo", "td"), ("gripe", "gr")):
        # Another test of the session may have committed the toy kind.
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    return Content(content_db, actor=ACTOR)


def test_status_defaults_to_open_only_where_asked(content: Content) -> None:
    done = content.put("todo", title="done", tags=["STATUS:done"])
    bare = content.put("todo", title="bare")
    assert status.status(done) == "done" and status.status(bare) is None
    assert status.status_or_open(bare) == "open"
    assert status.statuses(content, [done.id, bare.id, 2**62]) == {done.id: "done"}
    assert status.title_and_status(content, bare.id) == ("bare", "open")
    assert status.title_and_status(content, 2**62) is None


def test_live_statuses_filter_by_type_and_status(content: Content) -> None:
    open_todo = content.put("todo", title="a")
    done_todo = content.put("todo", title="b", tags=["STATUS:done"])
    paused = content.put("todo", title="c", tags=["STATUS:paused"])
    gripe = content.put("gripe", title="g")
    gone = content.put("todo", title="d")
    content.retire(gone.id)
    ids = [open_todo.id, done_todo.id, paused.id, gripe.id, gone.id]
    terminal = {"done", "won't-do"}
    assert set(
        status.live_statuses(content, ids, types=["todo"], outside=terminal)
    ) == {
        open_todo.id,
        paused.id,
    }
    assert set(status.live_statuses(content, ids, among={"done"})) == {done_todo.id}
    assert set(status.live_statuses(content, ids, among={"open"})) == {
        open_todo.id,
        gripe.id,
    }


def test_hidden_comments_and_ruling(content: Content) -> None:
    hidden = content.put(
        "gripe",
        title="g",
        tags=["STATUS:fixing", "reto:ask"],
        data={"hidden_comments": [2, 5]},
    )
    settled = content.put("gripe", title="h", tags=["STATUS:done", "reto:ask"])
    plain = content.put("gripe", title="i")
    assert status.status_and_hidden_comments(content, hidden.id) == ("fixing", [2, 5])
    assert status.status_and_hidden_comments(content, plain.id) == (None, [])
    done = {"done", "wontfix"}
    assert status.awaiting_ruling(content, hidden.id, "reto:ask", done)
    assert not status.awaiting_ruling(content, settled.id, "reto:ask", done)
    assert not status.awaiting_ruling(content, plain.id, "reto:ask", done)

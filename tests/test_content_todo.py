"""Todo shares Content's doors and releases claims only on declared statuses."""

from __future__ import annotations

import inspect
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, call

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record

import precis.content as api
from precis.config import PrecisConfig
from precis.content import registry
from precis.content.handler import ConnectionSource, ContentHandler
from precis.content.kinds.gripe import GripeHandler
from precis.content.kinds.memory import MemoryHandler
from precis.content.kinds.todo import TodoHandler
from precis.derive.policy import GENERIC, for_type
from precis.dispatch import Hub, _construct_handler
from precis.errors import BadInput
from precis.protocol import Response
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    check_core_kind,
    register_type,
    registry_rows,
)
from precis.todo import TERMINAL_TODO_STATUSES
from precis.todocore import gripe_close, read


@pytest.fixture
def handler(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> TodoHandler:
    types = registry_rows(content_db)
    for type, code in (("todo", "td"), ("todo_comment", "z2"), ("gripe", "gr")):
        if type not in types:
            register_type(content_db, type=type, code=code)
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    return TodoHandler(cast(ConnectionSource, pool), actor=ACTOR)


def test_todo_is_only_declarations_and_selectable_on_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not {"get", "put", "edit", "search", "tag", "link", "delete"} & (
        TodoHandler.__dict__.keys()
    )
    assert TodoHandler.data_keys == frozenset()
    assert TodoHandler.comment_type == "todo_comment"
    assert TodoHandler.terminal_statuses == tuple(sorted(TERMINAL_TODO_STATUSES))
    assert not TodoHandler.log_puts and not TodoHandler.spec.uses_legacy_content
    assert TodoHandler.owns_under
    assert "precis.store" not in inspect.getsource(TodoHandler)
    assert registry.handler_class("todo") is TodoHandler
    assert registry.entries()["todo"].code == "td"
    assert for_type("todo") is GENERIC
    monkeypatch.setenv("PRECIS_CORE_KINDS", "todo")
    assert read.on_core("todo")
    assert api.core_kind_for(None, "td1") == "todo"


@pytest.mark.db
def test_todo_is_a_core_kind(store: Store, content_db: psycopg.Connection[Any]) -> None:
    check_core_kind("todo", store, content_db)


def test_handler_construction_selects_todo_without_opening_legacy_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "todo")
    legacy = Mock(spec=TodoHandler.spec)
    legacy.spec = TodoHandler.spec
    store = Mock()
    hub = Hub(store=store)
    handler = _construct_handler(legacy, hub=hub)
    assert isinstance(handler, TodoHandler) and handler.hub is hub
    assert handler._pool is store.pool
    legacy.assert_not_called()
    cast(Mock, store.pool).connection.assert_not_called()


@pytest.mark.db
def test_put_creates_an_open_todo(handler: TodoHandler, content: Content) -> None:
    created = handler.put(text="First line\nExact body")
    assert created.ref_id is not None
    row = content.get(created.ref_id)[0]
    assert row.type == "todo" and row.title == "First line"
    assert row.text == "First line\nExact body" and row.tags == ["STATUS:open"]


@pytest.mark.db
def test_put_with_id_appends_a_comment(handler: TodoHandler, content: Content) -> None:
    parent = content.put("todo", text="Task", tags=["STATUS:open"])
    response = handler.put(id=parent.id, text="Progress\nExact comment")
    pieces = content.find(types="todo_comment", under=parent.id, order="pos")
    assert isinstance(pieces, list) and len(pieces) == 1
    piece = pieces[0]
    assert piece.text == "Progress\nExact comment" and piece.title == "Progress"
    assert piece.root == parent.id and piece.tags == []
    assert response.ref_id == parent.id and response.result_ids == [piece.id]
    assert piece.handle in response.body and parent.handle in response.body
    assert content.get(parent.id)[0].text == "Task"


@pytest.mark.db
def test_comment_that_closes_releases_the_leases(
    handler: TodoHandler, content: Content
) -> None:
    parent = content.put("todo", text="Task", tags=["topic:example", "STATUS:open"])
    content.tag(
        parent.id,
        add=["claimed-by:worker-one"],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    handler.put(id=parent.id, text="landed: abc", tags=["STATUS:done"])
    assert content.tags([parent.id], namespaces="claimed-by") == []
    assert set(content.get(parent.id)[0].tags) == {"topic:example", "STATUS:done"}


@pytest.mark.db
@pytest.mark.parametrize("status", ["done", "won't-do", "auto-timeout", "open"])
def test_status_releases_only_the_declared_leases(
    handler: TodoHandler, content: Content, status: str
) -> None:
    kept = {"topic:example", "claimed-by", "claimed-by-extra:example"}
    parent = content.put("todo", text="Task", tags=[*kept, "STATUS:open"])
    claims = ["claimed-by:worker-one", "claimed-by:worker-two"]
    content.tag(
        parent.id, add=claims, expires_at=datetime.now(UTC) + timedelta(hours=1)
    )
    response = handler.tag(id=parent.id, add=[f"STATUS:{status}"])
    expected = kept | {f"STATUS:{status}"}
    if status in {"auto-timeout", "open"}:
        expected.update(claims)
        assert len(content.tags([parent.id], namespaces="claimed-by")) == 2
    else:
        assert content.tags([parent.id], namespaces="claimed-by") == []
        assert "Released " in response.body
    assert set(content.get(parent.id)[0].tags) == expected


@pytest.mark.db
def test_open_excludes_all_terminals_and_retired_todos(
    handler: TodoHandler, content: Content
) -> None:
    first = content.put("todo", text="First")
    second = content.put("todo", text="Second", tags=["STATUS:blocked"])
    for status in TERMINAL_TODO_STATUSES:
        content.put("todo", text="Closed task", tags=[f"STATUS:{status}"])
    retired = content.put("todo", text="Retired")
    content.retire(retired.id)
    assert handler.get(id="/open").result_ids == [second.id, first.id]
    assert handler.get(id="/open", limit=1, offset=1).result_ids == [first.id]


@pytest.mark.db
def test_gripe_done_preserves_claims(
    handler: TodoHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    parent = content.put("gripe", text="Issue", tags=["topic:example", "STATUS:open"])
    claim = "claimed-by:worker-one"
    content.tag(
        parent.id, add=[claim], expires_at=datetime.now(UTC) + timedelta(hours=1)
    )
    # A gripe closes on a resolved: comment; the claim question is what stays.
    if "gripe_comment" not in registry_rows(content_db):
        register_type(content_db, type="gripe_comment", code="z3")
    content.put("gripe_comment", under=parent.id, text="resolved: abc1234 — checked")
    gripe = GripeHandler(handler._pool, actor=ACTOR)
    gripe.tag(id=parent.id, add=["STATUS:done"])
    assert set(content.get(parent.id)[0].tags) == {
        "topic:example",
        "STATUS:done",
        claim,
    }


def _row(id: int, *, type: str = "todo", tags: list[str] | None = None) -> Record:
    return Record(
        id=id,
        handle=f"td{id}" if type == "todo" else f"z2{id}",
        type=type,
        title="Task",
        text="Body",
        data={},
        root=None,
        parent=None,
        pos=None,
        owner=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        created_by=ACTOR,
        edited_at=None,
        edited_by=None,
        retired_at=None,
        replaced_by=None,
        hash=b"h" * 32,
        blob=None,
        bytes=None,
        tags=tags or [],
        state={},
    )


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> tuple[TodoHandler, Mock, Mock]:
    transaction = Mock(return_value=nullcontext())
    pool = Mock()
    pool.connection.return_value = nullcontext(SimpleNamespace(transaction=transaction))
    content = Mock(spec=Content)
    monkeypatch.setattr(api, "bind", Mock(return_value=content))
    return TodoHandler(pool, actor=ACTOR), content, transaction


@pytest.mark.parametrize("status", ["done", "won't-do"])
def test_release_is_per_record_and_shares_the_tag_transaction(
    backend: tuple[TodoHandler, Mock, Mock], status: str
) -> None:
    handler, content, transaction = backend
    claims = ["claimed-by:worker-one", "claimed-by:worker-two"]
    before = [
        _row(1, tags=["STATUS:open", claims[0], "topic:example"]),
        _row(2, tags=["STATUS:open", claims[1]]),
    ]
    tagged = [
        _row(1, tags=[f"STATUS:{status}", claims[0], "topic:example"]),
        _row(2, tags=[f"STATUS:{status}", claims[1]]),
    ]
    final = [
        _row(1, tags=[f"STATUS:{status}", "topic:example"]),
        _row(2, tags=[f"STATUS:{status}"]),
    ]
    content.get.side_effect = [[before[0]], [before[1]], tagged, final]
    response = handler.tag(id=[1, 2], add=[f"STATUS:{status}"], remove=["topic:old"])
    assert content.tag.call_args_list == [
        call([1, 2], add=[f"STATUS:{status}"], remove=["topic:old"]),
        call(1, remove=[claims[0]]),
        call(2, remove=[claims[1]]),
    ]
    cast(Mock, handler._pool).connection.assert_called_once_with()
    transaction.assert_called_once_with()
    assert response.result_ids == [1, 2]
    assert "Released " + claims[0] in response.body
    assert "Released " + claims[1] in response.body


def test_closing_releases_a_claim_added_in_the_same_call(
    backend: tuple[TodoHandler, Mock, Mock],
) -> None:
    handler, content, _ = backend
    claim = "claimed-by:worker-one"
    kept = ["claimed-by", "claimed-by-extra:example"]
    # The caller declares no owner source (gr8888386), so the claim rule
    # reads the record's live claims: there are none.
    content.tags.return_value = []
    content.get.side_effect = [
        [_row(1)],
        [_row(1, tags=["STATUS:done", claim, *kept])],
        [_row(1, tags=["STATUS:done", *kept])],
    ]
    handler.tag(id=1, add=["STATUS:done", claim])
    assert content.tag.call_args_list == [
        call([1], add=["STATUS:done", claim], remove=[]),
        call(1, remove=[claim]),
    ]


def test_lander_tool_calls_append_a_comment_then_close_and_release(
    backend: tuple[TodoHandler, Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.tools import core

    handler, content, _ = backend
    monkeypatch.setenv("PRECIS_CORE_KINDS", "todo")
    hub = Hub()
    handler._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    claim = "claimed-by:worker-one"
    parent = _row(1, tags=["STATUS:open", claim])
    content.get.side_effect = [
        [parent],
        [parent],
        [_row(1, tags=["STATUS:done", claim])],
        [_row(1, tags=["STATUS:done"])],
    ]
    piece = _row(2, type="todo_comment")
    content.put.return_value = piece
    text = "landed: 012345678 — task complete"
    assert piece.handle in core.put(kind="todo", id=1, text=text)
    assert "Released " + claim in core.tag(kind="todo", id=1, add=["STATUS:done"])
    content.put.assert_called_once_with(
        "todo_comment",
        title=text,
        text=text,
        tags=(),
        data=None,
        under=1,
        parent=None,
    )
    assert content.tag.call_args_list == [
        call([1], add=["STATUS:done"], remove=[]),
        call(1, remove=[claim]),
    ]


@pytest.mark.parametrize(
    ("cls", "status"),
    [
        (TodoHandler, "auto-timeout"),
        (TodoHandler, "open"),
        (GripeHandler, "done"),
        (MemoryHandler, "done"),
    ],
)
def test_other_statuses_and_kinds_preserve_claims(
    backend: tuple[TodoHandler, Mock, Mock],
    cls: type[ContentHandler],
    status: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A gripe close also runs the cascade (tests/test_gripe_close_core.py).
    monkeypatch.setattr(gripe_close, "cascade", Mock())
    todo, content, _ = backend
    handler = cls(todo._pool, actor=ACTOR)
    row = _row(1, type=handler.type, tags=["claimed-by:worker-one"])
    content.get.side_effect = [[row], [row]]
    # The gripe's closing gate reads its newest comment, which resolves it.
    content.find.return_value = [
        replace(_row(2, type="gripe_comment"), text="resolved: abc1234 — checked")
    ]
    handler.tag(id=1, add=[f"STATUS:{status}"])
    content.tag.assert_called_once_with([1], add=[f"STATUS:{status}"], remove=[])


def test_execution_metadata_is_refused(backend: tuple[TodoHandler, Mock, Mock]) -> None:
    handler, content, _ = backend
    with pytest.raises(BadInput):
        handler.put(text="Task", data={"params": {"value": 1}})
    content.put.assert_not_called()


@pytest.mark.parametrize(
    ("verb", "arguments"),
    [
        ("get", {"id": "/open", "limit": 2, "offset": 4}),
        ("get", {"id": "td1"}),
        ("put", {"text": "Task"}),
        ("put", {"id": 1, "text": "Progress"}),
        ("edit", {"id": "td1", "text": "Changed"}),
        ("search", {"under": "td1"}),
        ("tag", {"id": 1, "add": ["STATUS:done"]}),
        ("link", {"id": "td1", "target": "td2", "rel": "cites"}),
        ("delete", {"id": "td1"}),
    ],
)
def test_core_dispatch_bypasses_legacy_hooks(
    monkeypatch: pytest.MonkeyPatch, verb: str, arguments: dict[str, Any]
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "todo")
    hub = Hub()
    handler = TodoHandler(Mock(), actor=ACTOR)
    handler._register_with(hub)
    operation = Mock(return_value=Response(body="Core result"))
    monkeypatch.setattr(handler, verb, operation)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    forbidden = Mock(side_effect=AssertionError("legacy path used"))
    for name in (
        "_dispatch_inner_core",
        "_invoke_handler",
        "_bump_ref_read",
        "_stamp_recalled",
        "_append_trust_line",
    ):
        monkeypatch.setattr(runtime, name, forbidden)
    body, failed = runtime.dispatch_with_status(verb, {"kind": "todo", **arguments})
    assert not failed and body == "Core result"
    operation.assert_called_once_with(**arguments)
    forbidden.assert_not_called()

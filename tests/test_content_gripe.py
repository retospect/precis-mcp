"""Gripe uses shared Content transactions, discussion and open-list selection."""

from __future__ import annotations

import inspect
import json
import logging
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record

import precis.content as api
from precis.config import PrecisConfig
from precis.content import registry
from precis.content.handler import ConnectionSource
from precis.content.kinds.gripe import GripeHandler
from precis.content.kinds.memory import MemoryHandler
from precis.dispatch import Hub
from precis.errors import BadInput, Denied, Gone, NotFound, Unsupported, Upstream
from precis.protocol import Response
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    check_core_kind,
    data_counts,
    register_type,
    registry_rows,
)
from precis.todocore import gripe_close


@pytest.fixture
def handler(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> GripeHandler:
    types = registry_rows(content_db)
    for type, code in (("gripe", "gr"), ("gripe_comment", "z1")):
        if type not in types:
            register_type(content_db, type=type, code=code)
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    return GripeHandler(cast(ConnectionSource, pool), actor=ACTOR)


def test_gripe_is_only_declarations_and_has_no_legacy_storage_dependency() -> None:
    assert not {"get", "put", "edit", "search", "tag", "link"} & (
        GripeHandler.__dict__.keys()
    )
    assert GripeHandler.data_keys == frozenset()
    assert not GripeHandler.spec.uses_legacy_content
    assert "precis.store" not in inspect.getsource(GripeHandler)
    assert registry.handler_class("gripe") is GripeHandler
    assert registry.entries()["gripe"].code == "gr"


@pytest.mark.db
def test_gripe_is_a_core_kind(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    check_core_kind("gripe", store, content_db)


@pytest.mark.db
def test_put_creates_an_open_gripe(
    handler: GripeHandler, content: Content, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    created = handler.put(text="First line\nExact body")
    assert created.ref_id is not None
    row = content.get(created.ref_id)[0]
    assert row.type == "gripe" and row.title == "First line"
    assert row.text == "First line\nExact body" and row.tags == ["STATUS:open"]
    payload, outcome = [json.loads(record.getMessage()) for record in _put_logs(caplog)]
    assert payload["event"] == "put" and payload["text"] == row.text
    assert outcome == {
        "event": "put-outcome",
        "kind": "gripe",
        "parent": None,
        "outcome": row.id,
    }


@pytest.mark.db
def test_comment_tags_and_link_apply_to_the_parent_in_one_call(
    handler: GripeHandler, content: Content
) -> None:
    parent = content.put("gripe", text="Body", tags=["STATUS:done"])
    target = content.put("memory", text="Evidence")
    response = handler.put(
        id=parent.handle,
        text="Discussion\nExact comment",
        tags=["topic:example"],
        link=target.handle,
        rel="cites",
    )
    pieces = content.find(types="gripe_comment", under=parent.id, order="pos")
    assert isinstance(pieces, list) and len(pieces) == 1
    piece = pieces[0]
    assert piece.text == "Discussion\nExact comment" and piece.title == "Discussion"
    assert piece.root == parent.id and piece.tags == []
    assert piece.handle in response.body and parent.handle in response.body
    assert response.ref_id == parent.id and response.result_ids == [piece.id]
    assert set(content.get(parent.id)[0].tags) == {"STATUS:done", "topic:example"}
    assert content.links(parent.id, types="cites")[0].dst == target.id
    assert content.links(piece.id) == []


@pytest.mark.db
def test_a_failed_comment_link_rolls_back_the_piece_and_parent_tags(
    handler: GripeHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    parent = content.put("gripe", text="Body", tags=["STATUS:open"])
    target = content.put("memory", text="Evidence")
    before = data_counts(content_db)
    with pytest.raises(BadInput):
        handler.put(
            id=parent.id,
            text="Must roll back",
            tags=["STATUS:done"],
            link=target.id,
            rel="unknown-relation",
        )
    assert data_counts(content_db) == before
    assert content.get(parent.id)[0].tags == ["STATUS:open"]


@pytest.mark.db
def test_comment_refuses_missing_wrong_kind_and_retired_even_with_successor(
    handler: GripeHandler, content: Content
) -> None:
    other = content.put("memory", text="Other kind")
    retired = content.put("gripe", text="Retired")
    successor = content.put("gripe", text="Successor")
    content.retire(retired.id, replaced_by=successor.id)
    for id in (999999999, other.id):
        with pytest.raises(NotFound):
            handler.put(id=id, text="Refused")
    with pytest.raises(Gone):
        handler.put(id=retired.id, text="Refused")
    assert content.find(types="gripe_comment", under=successor.id) == []


@pytest.mark.db
def test_get_shows_five_newest_comments_with_bounded_text_and_full_read_call(
    handler: GripeHandler, content: Content
) -> None:
    parent = content.put("gripe", title="Title", text="Own body")
    pieces = [
        content.put("gripe_comment", under=parent.id, text=f"Comment {n}")
        for n in range(6)
    ]
    long = content.put("gripe_comment", under=parent.id, text="x" * 500 + "THE END")
    # The comment block under the record alone; the plain get is the depth-1
    # fisheye, which also lists the pieces as step-1 children.
    body = handler.get(id=parent.id, view="full").body
    assert (
        body.index("Own body") < body.index(long.handle) < body.index(pieces[-1].handle)
    )
    assert pieces[0].handle not in body and pieces[1].handle not in body
    assert "THE END" not in body and "… [full: get " in body
    assert long.created_at.isoformat().replace("+00:00", "Z") in body
    assert ACTOR in body
    assert handler.get(id=long.handle).body.endswith("x" * 500 + "THE END")


@pytest.mark.db
def test_open_excludes_terminal_and_retired_records_and_pages_newest_first(
    handler: GripeHandler, content: Content
) -> None:
    first = content.put("gripe", title="First", text="First")
    second = content.put("gripe", title="Second", text="Second", tags=["STATUS:held"])
    content.put("gripe", text="Done", tags=["STATUS:done"])
    content.put("gripe", text="Declined", tags=["STATUS:wontfix"])
    retired = content.put("gripe", text="Retired")
    content.retire(retired.id)
    listing = handler.get(id="/open")
    assert listing.result_ids == [second.id, first.id]
    page = handler.get(id="/open", limit=1)
    assert page.result_ids == [second.id]
    assert (
        '"offset": 1' in page.body
        and '"without": ["STATUS:done", "STATUS:wontfix"]' in page.body
    )
    assert handler.get(id="/open", limit=1, offset=1).result_ids == [first.id]
    # Closing needs the discussion to end on a resolved: comment.
    with pytest.raises(BadInput, match="resolved:"):
        handler.tag(id=second.id, add=["STATUS:done"])
    assert handler.get(id="/open").result_ids == [second.id, first.id]
    content.put("gripe_comment", under=second.id, text="resolved: abc1234 — checked")
    handler.tag(id=second.id, add=["STATUS:done"])
    assert handler.get(id="/open").result_ids == [first.id]


def _row(id: int, type: str = "gripe", **changes: Any) -> Record:
    values: dict[str, Any] = dict(
        id=id,
        handle=f"gr{id}" if type == "gripe" else f"z1{id}",
        type=type,
        title="Title",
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
        tags=[],
        state={},
    )
    return Record(**(values | changes))


@pytest.fixture
def put_backend(monkeypatch: pytest.MonkeyPatch) -> tuple[GripeHandler, Mock]:
    connection = SimpleNamespace(transaction=lambda: nullcontext())
    pool = SimpleNamespace(connection=lambda: nullcontext(connection))
    content = Mock(spec=Content)
    monkeypatch.setattr(api, "bind", Mock(return_value=content))
    return GripeHandler(cast(ConnectionSource, pool), actor=ACTOR), content


def _put_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record for record in caplog.records if record.name == "precis.content.handler"
    ]


@pytest.mark.parametrize("comment", [False, True])
def test_put_logs_full_payload_before_write_and_new_id_afterwards(
    put_backend: tuple[GripeHandler, Mock],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    comment: bool,
) -> None:
    handler, content = put_backend
    caplog.set_level(logging.INFO)
    actor = Mock(return_value=ACTOR)
    monkeypatch.setattr(handler, "_actor", actor)
    text = "Prose café\n" + "Full body\r\n" * 500
    parent, target = _row(1), _row(2)
    row = _row(3, "gripe_comment" if comment else "gripe")
    content.get.side_effect = [[parent], [target]] if comment else [[target]]
    payload = {
        "event": "put",
        "kind": "gripe",
        "id": None,
        "parent": 1 if comment else None,
        "actor": ACTOR,
        "title": None,
        "tags": ["topic:example"],
        "text": text,
        "link": 2,
        "rel": "cites",
    }

    def write(*args: Any, **kwargs: Any) -> Record:
        records = _put_logs(caplog)
        assert len(records) == 1 and records[0].levelno == logging.INFO
        assert json.loads(records[0].getMessage()) == payload
        assert len(records[0].getMessage().splitlines()) == 1
        assert "café" in records[0].getMessage()
        return row

    content.put.side_effect = write
    fields: dict[str, Any] = {"id": 1} if comment else {}
    handler.put(
        text=text,
        tags=["topic:example"],
        link=2,
        rel="cites",
        **fields,
    )
    records = _put_logs(caplog)
    assert len(records) == 2 and records[1].levelno == logging.INFO
    assert json.loads(records[1].getMessage()) == {
        "event": "put-outcome",
        "kind": "gripe",
        "parent": payload["parent"],
        "outcome": row.id,
    }
    actor.assert_called_once_with()


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"text": 42},
        {"text": "Body", "tags": "invalid"},
        {"text": "Body", "title": datetime(2026, 1, 1, tzinfo=UTC)},
        {"text": "Body", "unexpected": {1, 2}},
        {"text": "Body", "id": []},
    ],
)
def test_malformed_put_logs_original_arguments_before_refusal(
    put_backend: tuple[GripeHandler, Mock],
    caplog: pytest.LogCaptureFixture,
    arguments: dict[str, Any],
) -> None:
    handler, content = put_backend
    caplog.set_level(logging.INFO)
    with pytest.raises((BadInput, Unsupported)) as refused:
        handler.put(**arguments)
    records = _put_logs(caplog)
    assert len(records) == 2
    assert all(record.levelno == logging.INFO for record in records)
    payload, outcome = [json.loads(record.getMessage()) for record in records]
    for key, value in arguments.items():
        assert payload["parent" if key == "id" else key] == json.loads(
            json.dumps(value, ensure_ascii=False, default=str)
        )
    assert payload["event"] == "put" and payload["id"] is None
    assert outcome == {
        "event": "put-outcome",
        "kind": "gripe",
        "parent": payload["parent"],
        "outcome": f"refused: {refused.value}",
    }
    content.put.assert_not_called()


@pytest.mark.parametrize("retired", [False, True])
def test_comment_on_missing_or_retired_parent_logs_refusal(
    put_backend: tuple[GripeHandler, Mock],
    caplog: pytest.LogCaptureFixture,
    retired: bool,
) -> None:
    handler, content = put_backend
    content.get.return_value = (
        [_row(1, retired_at=datetime(2026, 1, 1, tzinfo=UTC))] if retired else []
    )
    caplog.set_level(logging.INFO)
    with pytest.raises(Gone if retired else NotFound) as refused:
        handler.put(id=1, text="Comment")
    records = _put_logs(caplog)
    assert len(records) == 2
    assert all(record.levelno == logging.INFO for record in records)
    payload, outcome = [json.loads(record.getMessage()) for record in records]
    assert payload["parent"] == 1 and payload["text"] == "Comment"
    assert outcome == {
        "event": "put-outcome",
        "kind": "gripe",
        "parent": 1,
        "outcome": f"refused: {refused.value}",
    }
    content.put.assert_not_called()


@pytest.mark.parametrize("comment", [False, True])
@pytest.mark.parametrize(
    "error_type", [RuntimeError, OSError, psycopg.OperationalError]
)
def test_write_failure_repeats_full_payload_at_error_and_preserves_exception(
    put_backend: tuple[GripeHandler, Mock],
    caplog: pytest.LogCaptureFixture,
    comment: bool,
    error_type: type[Exception],
) -> None:
    handler, content = put_backend
    content.get.return_value = [_row(1)]
    error = error_type("Write failed\nDetails")
    content.put.side_effect = error
    caplog.set_level(logging.INFO)
    fields: dict[str, Any] = {"id": 1} if comment else {}
    with pytest.raises(Upstream) as failed:
        handler.put(text="Full café\nBody", **fields)
    # The caller gets the base's refusal; the log names the database error.
    assert failed.value.__cause__ is error
    records = _put_logs(caplog)
    assert [record.levelno for record in records] == [logging.INFO, logging.ERROR]
    payload, outcome = [json.loads(record.getMessage()) for record in records]
    assert payload["event"] == "put" and payload["text"] == "Full café\nBody"
    assert payload["parent"] == (1 if comment else None)
    assert outcome == payload | {
        "event": "put-outcome",
        "outcome": f"failed: Upstream: {failed.value} "
        f"(from {error_type.__name__}: {error})",
    }
    assert all(len(record.getMessage().splitlines()) == 1 for record in records)


@pytest.mark.parametrize("error_type", [BadInput, Denied, Unsupported])
def test_other_base_refusals_log_once_and_preserve_exception(
    put_backend: tuple[GripeHandler, Mock],
    caplog: pytest.LogCaptureFixture,
    error_type: type[Exception],
) -> None:
    handler, content = put_backend
    error = error_type("Refused")
    content.put.side_effect = error
    caplog.set_level(logging.INFO)
    with pytest.raises(error_type) as refused:
        handler.put(text="Body")
    assert refused.value is error
    records = _put_logs(caplog)
    assert len(records) == 2
    assert all(record.levelno == logging.INFO for record in records)
    assert json.loads(records[1].getMessage())["outcome"] == "refused: Refused"


def test_backend_argument_refusal_still_maps_to_bad_input_and_logs_once(
    put_backend: tuple[GripeHandler, Mock], caplog: pytest.LogCaptureFixture
) -> None:
    handler, content = put_backend
    content.get.side_effect = [[_row(1)], [_row(2)]]
    content.put.return_value = _row(3, "gripe_comment")
    content.link.side_effect = ValueError("Unknown relation")
    caplog.set_level(logging.INFO)
    with pytest.raises(BadInput) as refused:
        handler.put(id=1, text="Comment", link=2, rel="unknown-relation")
    records = _put_logs(caplog)
    assert len(records) == 2
    assert all(record.levelno == logging.INFO for record in records)
    assert json.loads(records[1].getMessage())["outcome"] == f"refused: {refused.value}"


def test_transaction_failure_logs_failed_outcome_after_the_write(
    put_backend: tuple[GripeHandler, Mock],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler, content = put_backend
    content.put.return_value = _row(1)
    error = RuntimeError("Commit failed")
    transaction = Mock()
    transaction.__enter__ = Mock(return_value=None)
    transaction.__exit__ = Mock(side_effect=error)
    pool = SimpleNamespace(
        connection=lambda: nullcontext(SimpleNamespace(transaction=lambda: transaction))
    )
    monkeypatch.setattr(handler, "_pool", pool)
    caplog.set_level(logging.INFO)
    with pytest.raises(Upstream) as failed:
        handler.put(text="Body")
    assert failed.value.__cause__ is error
    content.put.assert_called_once()
    records = _put_logs(caplog)
    assert [record.levelno for record in records] == [logging.INFO, logging.ERROR]
    assert (
        json.loads(records[1].getMessage())["outcome"]
        == f"failed: Upstream: {failed.value} (from RuntimeError: Commit failed)"
    )


def test_actor_resolution_failure_still_logs_payload_and_one_outcome(
    put_backend: tuple[GripeHandler, Mock],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler, content = put_backend
    error = RuntimeError("Identity unavailable")
    monkeypatch.setattr(handler, "_actor", Mock(side_effect=error))
    caplog.set_level(logging.INFO)
    with pytest.raises(RuntimeError) as failed:
        handler.put(text="Body")
    assert failed.value is error
    records = _put_logs(caplog)
    assert [record.levelno for record in records] == [logging.INFO, logging.ERROR]
    assert json.loads(records[0].getMessage())["text"] == "Body"
    assert (
        json.loads(records[1].getMessage())["outcome"]
        == "failed: RuntimeError: Identity unavailable"
    )
    content.put.assert_not_called()


def test_memory_put_does_not_log_payload_or_outcome(
    put_backend: tuple[GripeHandler, Mock], caplog: pytest.LogCaptureFixture
) -> None:
    gripe, content = put_backend
    content.put.return_value = _row(1, "memory")
    memory = MemoryHandler(gripe._pool, actor=ACTOR)
    caplog.set_level(logging.INFO)
    memory.put(text="Body")
    assert not memory.log_puts and _put_logs(caplog) == []


def test_comment_composition_borrows_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transaction = Mock(return_value=nullcontext())
    pool = Mock()
    pool.connection.return_value = nullcontext(SimpleNamespace(transaction=transaction))
    content = Mock(spec=Content)
    parent, target, piece = _row(1), _row(2), _row(3, "gripe_comment")
    closed = _row(1, tags=["STATUS:done"])
    content.get.side_effect = [[parent], [target], [closed]]
    content.put.return_value = piece
    content._connection = connection = object()
    monkeypatch.setattr(api, "bind", Mock(return_value=content))
    cascade = Mock()
    monkeypatch.setattr(gripe_close, "cascade", cascade)
    handler = GripeHandler(pool, actor=ACTOR)
    # A comment that closes starts with resolved: (the closing gate reads it).
    text = "resolved: Comment"
    response = handler.put(id=1, text=text, tags=["STATUS:done"], link=2, rel="cites")
    # The close cascade runs on the same borrowed connection, after the
    # link, with the stored status (gr8887631).
    cascade.assert_called_once_with(connection, 1, "done")
    pool.connection.assert_called_once_with()
    transaction.assert_called_once_with()
    content.put.assert_called_once_with(
        "gripe_comment",
        title=text,
        text=text,
        tags=(),
        data=None,
        under=1,
        parent=None,
    )
    content.tag.assert_called_once_with(1, add=["STATUS:done"])
    content.link.assert_called_once_with(1, "cites", 2)
    assert piece.handle in response.body and parent.handle in response.body


def test_open_reuses_search_filters_paging_and_default_order() -> None:
    handler = GripeHandler(Mock(), actor=ACTOR)
    handler.search = Mock()  # type: ignore[method-assign]
    handler.get(id="/open", limit=2, offset=4)
    handler.search.assert_called_once_with(
        without=["STATUS:done", "STATUS:wontfix"], limit=2, offset=4, view=None
    )


def test_comment_previews_name_a_readable_full_piece(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = Mock(spec=Content)
    piece = _row(3, "gripe_comment", text="x" * 401, root=1, parent=1)
    content.find.return_value = [piece]
    # The gate judges a comment by its root, read in one statement.
    content.get.return_value = [_row(1)]
    handler = GripeHandler(Mock(), actor=ACTOR)
    monkeypatch.setattr(handler, "_content", lambda: content)
    preview = handler._comments(_row(1))
    assert 'get {"path": "gripe/get", "id": "z13"}' in preview
    assert "x" * 401 not in preview and ACTOR in preview
    content.find.assert_called_once_with(
        types="gripe_comment", under=1, order="created", limit=5
    )


@pytest.mark.parametrize(
    ("verb", "arguments"),
    [
        ("get", {"id": "/open", "limit": 2, "offset": 4}),
        ("get", {"id": "gr1"}),
        ("put", {"text": "Body"}),
        ("put", {"id": "gr1", "text": "Comment"}),
        ("edit", {"id": "gr1", "text": "Changed"}),
        ("search", {"without": ["STATUS:done"]}),
        ("tag", {"id": "gr1", "add": ["STATUS:done"]}),
        ("link", {"id": "gr1", "target": "gr2", "rel": "cites"}),
        ("delete", {"id": "gr1"}),
    ],
)
def test_core_dispatch_preserves_gripe_arguments_and_bypasses_legacy_hooks(
    monkeypatch: pytest.MonkeyPatch, verb: str, arguments: dict[str, Any]
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "gripe")
    hub = Hub()
    handler = GripeHandler(Mock(), actor=ACTOR)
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
    body, failed = runtime.dispatch_with_status(verb, {"kind": "gripe", **arguments})
    assert not failed and body == "Core result"
    operation.assert_called_once_with(**arguments)
    forbidden.assert_not_called()

"""Shared doors and a SQL-free operation on a separately registered toy kind."""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record

import precis.content as api
from precis.content import handler as base
from precis.content.handler import (
    ConnectionSource,
    ContentHandler,
    derive_title,
    replace_passage,
)
from precis.errors import BadInput, Unsupported, Upstream
from precis.protocol import KindSpec, Response
from precis.testing.content import ACTOR, register_type, seed_presentation


class NoteHandler(ContentHandler):
    type = "content-note"
    code = "cn"
    spec = KindSpec(kind=type, title="Note", description="A toy prose kind.")

    def headlines(self) -> Response:
        with self._request():
            hits = self._find(view="keywords")
            rows = self._read([hit.handle for hit in hits], view="summary")
            return Response(body="\n".join(self.render_summary(row) for row in rows))


@pytest.mark.parametrize(
    ("text", "title"),
    [
        ("\n  First line  \nbody", "First line"),
        ("  \n", ""),
        ("x" * 90, "x" * 79 + "…"),
    ],
)
def test_a_derived_title_uses_the_first_nonempty_line(text: str, title: str) -> None:
    assert derive_title(text) == title


@pytest.mark.parametrize(
    ("text", "old"), [("abc", "z"), ("aa aa", "aa"), ("aaa", "aa"), ("abc", "")]
)
def test_an_anchor_requires_one_exact_starting_position(text: str, old: str) -> None:
    with pytest.raises(BadInput, match="exactly once"):
        replace_passage(text, old, "new")


def test_a_unique_anchor_preserves_the_surrounding_text() -> None:
    assert replace_passage("  A\nB\nC  ", "B", "new\nbody") == "  A\nnew\nbody\nC  "


def test_the_base_source_does_not_name_its_first_kind() -> None:
    assert "memory" not in inspect.getsource(base).lower()
    assert "precis.store" not in inspect.getsource(base)


@pytest.fixture
def record() -> Record:
    return Record(
        id=1,
        handle="cn1",
        type=NoteHandler.type,
        title="Title",
        text="Exact full body\n",
        data={"key": "value"},
        root=None,
        parent=None,
        pos=None,
        owner="account",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        created_by=ACTOR,
        edited_at=None,
        edited_by=None,
        retired_at=None,
        replaced_by=None,
        hash=b"h" * 32,
        blob=None,
        bytes=None,
        tags=["topic:example"],
        state={},
    )


def test_base_hooks_render_each_records_requested_level(record: Record) -> None:
    handler = NoteHandler(Mock(), actor=ACTOR)
    assert handler.render_full(record).endswith("Exact full body\n")
    summary = replace(record, text=None, summary="Stored excerpt", level="summary")
    keywords = replace(record, text=None, keywords=["alpha", "beta"], level="keywords")
    assert "Stored excerpt" in handler.render_summary(summary)
    assert "Exact full body" not in handler.render_summary(summary)
    assert "alpha, beta" in handler.render_keywords(keywords)
    assert "Title" in handler.render_keywords(keywords)
    batch = handler._render([record, replace(record, id=2, handle="cn2")], view="full")
    assert batch.index("cn1") < batch.index("cn2")


def test_shared_fisheye_uses_kind_hooks_and_preserves_groups_and_omissions(
    record: Record,
) -> None:
    class CustomHandler(NoteHandler):
        def render_full(self, record: Record) -> str:
            return f"full:{record.id}"

        def render_summary(self, record: Record) -> str:
            return f"summary:{record.id}"

        def render_keywords(self, record: Record) -> str:
            return f"keywords:{record.id}"

    handler = CustomHandler(Mock(), actor=ACTOR)
    rows = [
        replace(record, step=0, near=1, omitted=4),
        replace(record, id=2, step=1, near=1, via="cites"),
        replace(record, id=3, step=2, near=1, via="cites"),
        replace(record, id=4, step=1, near=1, via="supports"),
    ]
    rendered = handler._render(rows, view="fisheye")
    for text in ("full:1", "summary:2", "keywords:3", "summary:4", "Omitted: 4"):
        assert text in rendered
    assert "Step 1 via cites" in rendered and "Step 2 via cites" in rendered
    assert "Step 1 via supports" in rendered


def test_meta_keeps_data_tags_owner_and_utc_times_without_exposing_the_body(
    record: Record,
) -> None:
    handler = NoteHandler(Mock(), actor=ACTOR)
    meta = json.loads(handler._render([record], view="meta"))[0]
    assert meta["data"] == record.data and meta["tags"] == record.tags
    assert meta["owner"] == record.owner and meta["hash"] == record.hash.hex()
    assert meta["created_at"] == "2026-01-01T00:00:00+00:00"
    assert "text" not in meta and "bytes" not in meta


@pytest.mark.parametrize(
    "arguments",
    [
        {"view": ""},
        {"id": "/toc"},
        {"id": "cn1~body"},
        {"depth": 1},
        {"view": "fisheye", "limit": 0},
        {"mark": False},
    ],
)
def test_invalid_read_arguments_refuse_before_borrowing_a_connection(
    arguments: dict[str, Any],
) -> None:
    pool = Mock()
    handler = NoteHandler(pool, actor=ACTOR)
    with pytest.raises(BadInput):
        handler.get(**{"id": 1, **arguments})
    pool.connection.assert_not_called()


def test_each_request_resolves_identity_once_and_rolls_back_before_mapping_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    @contextmanager
    def transaction() -> Iterator[None]:
        events.append("begin")
        try:
            yield
        except RuntimeError:
            events.append("rollback")
            raise

    connection = SimpleNamespace(transaction=transaction)
    pool = SimpleNamespace(connection=lambda: nullcontext(connection))
    actor = Mock(return_value="user:account")
    bind = Mock(return_value=object())
    monkeypatch.setattr(api, "bind", bind)
    handler = NoteHandler(
        cast(ConnectionSource, pool), actor=actor, viewer=lambda: "viewer", groups=[]
    )
    with pytest.raises(Upstream, match="retry"):
        with handler._request() as first, handler._request() as second:
            assert first is second
            raise RuntimeError("write failed")
    assert events == ["begin", "rollback"]
    actor.assert_called_once_with()
    bind.assert_called_once_with(
        connection, actor="user:account", viewer="viewer", groups=[]
    )
    assert handler._bound.get() is None


@pytest.mark.parametrize("door", ["search", "tag", "link", "delete"])
def test_unbuilt_doors_refuse_explicitly(door: str) -> None:
    handler = NoteHandler(Mock(), actor=ACTOR)
    with pytest.raises(Unsupported, match="not built yet"):
        getattr(handler, door)()


@pytest.mark.parametrize(
    ("door", "argument"),
    [
        *[
            ("get", arg)
            for arg in (
                "q",
                "since",
                "offset",
                "event_id",
                "payload_offset",
                "hops",
                "mermaid",
                "rel",
                "of_kind",
                "direction",
                "audit",
                "page",
                "page_size",
                "days",
                "hours",
                "max_bytes",
                "closed_since",
                "closed_until",
                "meta_key",
                "cursor",
                "reason",
                "relation",
                "src_kind",
                "dst_kind",
                "include_structural",
                "count",
                "space",
                "under",
                "endpoint",
                "tag_prefixes",
            )
        ],
        *[
            ("put", arg)
            for arg in (
                "id",
                "mode",
                "untags",
                "unlink",
                "auto_refresh_days",
                "dry_run",
                "stages",
                "action",
                "wait_s",
                "scratch_for",
                "idem_key",
            )
        ],
        *[
            ("edit", arg)
            for arg in (
                "before",
                "after",
                "where",
                "match",
                "nth",
                "replace_all",
                "ops",
                "dry_run",
                "reason",
            )
        ],
        *[("eye", arg) for arg in ("extent", "q", "ring")],
    ],
)
def test_an_unavailable_old_argument_refuses_even_when_explicitly_null(
    door: str, argument: str
) -> None:
    handler = NoteHandler(Mock(), actor=ACTOR)
    with pytest.raises(BadInput, match=f"{argument}.*not available for this kind yet"):
        getattr(handler, door)(**{argument: None})


@pytest.mark.db
def test_a_new_kind_can_find_then_read_and_process_without_storage_code(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    register_type(content_db, type=NoteHandler.type, code=NoteHandler.code)
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    handler = NoteHandler(cast(ConnectionSource, pool), actor=ACTOR)
    created = handler.put(text="Exact toy text", title="A new kind")
    assert created.ref_id is not None
    row: Record = content.get(created.ref_id)[0]
    seed_presentation(content_db, row, summary="A toy summary", keywords=["toy"])
    result = handler.headlines()
    assert row.handle in result.body
    assert "A toy summary" in result.body
    assert "Exact toy text" not in result.body
    assert "execute" not in inspect.getsource(NoteHandler)

"""Non-dispatch memory callers cannot reach the abandoned layout."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis.config import PrecisConfig
from precis.content import stood_down
from precis.content.kinds.memory import MemoryHandler
from precis.dispatch import Hub, _try
from precis.errors import BadInput, Unsupported
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, attention_reads


@pytest.fixture
def runtime(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[PrecisRuntime]:
    """Use the runtime fixture's same transaction and forbidden legacy lookups."""
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    monkeypatch.setattr(
        store, "pool", SimpleNamespace(connection=lambda: nullcontext(content_db))
    )
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    hub = Hub(store=store)
    assert isinstance(_try(MemoryHandler, hub=hub), MemoryHandler)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    forbidden = Mock(side_effect=AssertionError("legacy ref path used"))
    for name in ("resolve_handle", "get_ref", "fetch_refs_by_ids", "kind_for_slug"):
        monkeypatch.setattr(store, name, forbidden)
    with revision_context(actor=ACTOR):
        yield rt
    forbidden.assert_not_called()
    monkeypatch.undo()


def test_empty_switch_keeps_legacy_features(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    assert stood_down("memory", "mirror import") is None


@pytest.mark.db
def test_records_keep_order_and_exact_text_omitting_missing_and_other_kinds(
    runtime: PrecisRuntime, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    first = content.put("memory", text="First exact text\n")
    second = content.put("memory", text="Second exact text\n\n")
    other = content.put("tag", title="Other kind")
    handler = runtime.hub.sibling("memory")
    ids = [first.id, second.id, other.id]
    before = [attention_reads(content_db, ident) for ident in ids]
    rows = handler.records([second.handle, "me999999999999", other.handle, first.id])
    assert [row.id for row in rows] == [second.id, first.id]
    assert [row.text for row in rows] == [second.text, first.text]
    assert handler.records(other.id) == []
    assert handler.records([]) == []
    assert [attention_reads(content_db, ident) for ident in ids] == before
    handler.records(first.handle, mark="read")
    assert attention_reads(content_db, first.id) == before[0] + 1
    with pytest.raises(BadInput, match="mark"):
        handler.records(first.id, mark="touch")


@pytest.mark.db
def test_edges_select_readable_own_records_and_keep_direction_and_type(
    runtime: PrecisRuntime, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    parent = content.put("memory", text="Parent")
    child = content.put("memory", text="Child")
    other = content.put("tag", title="Other kind")
    content.link(child.id, "part-of", parent.id)
    content.link(child.id, "cites", parent.id)
    content.link(other.id, "cites", parent.id)
    handler = runtime.hub.sibling("memory")
    ids = [parent.id, child.id, other.id]
    before = [attention_reads(content_db, ident) for ident in ids]
    edges = handler.edges([child.handle, "me999999999999", other.id], types="part-of")
    assert [(edge.src, edge.type, edge.dst) for edge in edges] == [
        (child.id, "part-of", parent.id)
    ]
    incoming = handler.edges(parent.id, incoming=True, types=["part-of"])
    assert [(edge.src, edge.type, edge.dst) for edge in incoming] == [
        (parent.id, "part-of", child.id)
    ]
    assert handler.edges(other.id) == []
    assert handler.edges([]) == []
    assert [attention_reads(content_db, ident) for ident in ids] == before


@pytest.mark.db
def test_find_records_returns_the_search_page_and_notice_without_attention(
    runtime: PrecisRuntime, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    first = content.put("memory", text="Saffron first\n", tags=["topic:structured"])
    second = content.put("memory", text="Saffron second\n", tags=["topic:structured"])
    other = content.put("tag", title="Saffron", tags=["topic:structured"])
    handler = runtime.hub.sibling("memory")
    ids = [first.id, second.id, other.id]
    before = [attention_reads(content_db, ident) for ident in ids]
    arguments: dict[str, Any] = {
        "tags": ["topic:structured"],
        "view": "full",
        "limit": 1,
    }
    expected = content.find(types="memory", **arguments)
    assert isinstance(expected, list)
    rows, notice = handler.find_records(**arguments)
    assert rows == expected and not notice
    following, _ = handler.find_records(**arguments, offset=1)
    assert {row.id for row in [*rows, *following]} == {first.id, second.id}
    assert all(row.text in (first.text, second.text) for row in [*rows, *following])
    rows, notice = handler.find_records(q="Saffron", **arguments)
    assert rows and notice == "Meaning search is off; searched by words only."
    assert [attention_reads(content_db, ident) for ident in ids] == before


@pytest.mark.parametrize(
    "arguments",
    [
        {"limit": 0},
        {"offset": -1},
        {"q": "Saffron", "count": True},
        {"view": "meta"},
        {"mode": "unknown"},
        {"page_size": 2},
    ],
)
def test_find_records_shares_search_validation_before_borrowing(
    arguments: dict[str, Any],
) -> None:
    pool = Mock()
    handler = MemoryHandler(pool, actor=ACTOR)
    for read in (handler.search, handler.find_records):
        with pytest.raises(BadInput):
            read(**arguments)
    pool.connection.assert_not_called()


def test_find_records_exposes_the_notice_and_meaning_search_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = Mock(spec=Content)
    backend._embed = None
    backend.find.return_value = []
    connection = SimpleNamespace(transaction=nullcontext)
    pool = SimpleNamespace(connection=lambda: nullcontext(connection))
    monkeypatch.setattr(api, "bind", Mock(return_value=backend))
    handler = MemoryHandler(pool, actor=ACTOR)
    assert handler.find_records(q="Saffron") == (
        [],
        "Meaning search is off; searched by words only.",
    )
    for read in (handler.search, handler.find_records):
        with pytest.raises(Unsupported, match="embedder"):
            read(q="Saffron", mode="meaning")
    backend.find.return_value = 0
    with pytest.raises(BadInput, match="count cannot return records"):
        handler.find_records(count=True)

"""Memory web writes use Content; dreaming never stamps core memory chunks."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis.config import PrecisConfig
from precis.content.kinds.memory import MemoryHandler as CoreMemoryHandler
from precis.dispatch import Hub, _try
from precis.errors import NotFound
from precis.handlers.memory import MemoryHandler as OldMemoryHandler
from precis.runtime import PrecisRuntime
from precis.store import Store, Tag
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR

if TYPE_CHECKING:
    from fastapi import Request


_NOT_COPIED = SimpleNamespace(hub=SimpleNamespace(copied_database=False))

#: The old content tables a completed copy freezes, by the tables this file touches.
_FROZEN_TABLES = ("refs", "chunks", "tags", "ref_tags")


@contextmanager
def _frozen(content_db: psycopg.Connection[Any]) -> Iterator[None]:
    """Refuse every write to the old tables, as production's revoked grants do.

    The test role owns the tables, so a REVOKE would not bind it; a statement
    trigger raising the same SQLSTATE (42501) refuses the same writes.
    """
    content_db.execute(
        "CREATE OR REPLACE FUNCTION w2_refuse_old_write() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION "
        "'permission denied for table %', TG_TABLE_NAME USING ERRCODE = '42501'; "
        "END $$"
    )
    for table in _FROZEN_TABLES:
        content_db.execute(
            f"CREATE TRIGGER w2_refuse_old_write BEFORE INSERT OR UPDATE OR DELETE "
            f"OR TRUNCATE ON {table} FOR EACH STATEMENT "
            "EXECUTE FUNCTION w2_refuse_old_write()"
        )
    try:
        yield
    finally:
        for table in _FROZEN_TABLES:
            content_db.execute(f"DROP TRIGGER IF EXISTS w2_refuse_old_write ON {table}")
        content_db.execute("DROP FUNCTION IF EXISTS w2_refuse_old_write()")


@pytest.fixture
def core_runtime(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[PrecisRuntime]:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    monkeypatch.setattr(
        store, "pool", SimpleNamespace(connection=lambda: nullcontext(content_db))
    )
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    hub = Hub(store=store)
    _try(OldMemoryHandler, hub=hub)
    with revision_context(actor=ACTOR):
        yield PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.undo()


@pytest.fixture
def web_request(core_runtime: PrecisRuntime) -> Request:
    from fastapi import Request

    return Request(
        {
            "type": "http",
            "app": SimpleNamespace(state=SimpleNamespace(runtime=core_runtime)),
        }
    )


@pytest.mark.db
def test_undelete_restores_core_memory_without_legacy_reads(
    web_request: Request,
    core_runtime: PrecisRuntime,
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis_web.routes import refs

    row = content.put("memory", text="Retired prose", tags=["topic:restore"])
    successor = content.put("memory", text="Successor prose")
    content.retire(row.id, replaced_by=successor.id)
    forbidden = Mock(side_effect=AssertionError("legacy ref path used"))
    monkeypatch.setattr(core_runtime.live_store, "fetch_refs_by_ids", forbidden)
    monkeypatch.setattr(core_runtime.live_store, "restore_ref", forbidden)
    bound = Mock(wraps=api.bind)
    monkeypatch.setattr(api, "bind", bound)

    for _ in range(2):
        response = asyncio.run(refs.undelete(web_request, "memory", row.id))
        assert response.status_code == 303
        assert response.headers["location"] == f"/refs/memory/{row.id}"
        restored = content.get(row.id, follow=False)[0]
        assert restored.retired_at is None
        assert restored.text == "Retired prose"
        assert "topic:restore" in restored.tags
    assert content.get(successor.id)[0].text == "Successor prose"
    assert bound.call_args.kwargs == {"actor": ACTOR, "viewer": None, "groups": None}
    forbidden.assert_not_called()


@pytest.mark.db
def test_undelete_refuses_another_core_type_and_missing_id(
    web_request: Request, content: Content
) -> None:
    from precis_web.routes import refs

    other = content.put("tag", title="Another type")
    content.retire(other.id)
    for ident in (other.id, 999999999999):
        with pytest.raises(NotFound, match="memory.*not found"):
            asyncio.run(refs.undelete(web_request, "memory", ident))
    assert content.get(other.id, follow=False)[0].retired_at is not None


@pytest.mark.db
def test_undelete_keeps_legacy_kind_path(
    web_request: Request,
    core_runtime: PrecisRuntime,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis_web.routes import refs

    store = core_runtime.live_store
    assert store is not None
    row = store.insert_ref(
        kind="pres", slug="w2-undelete", title="Presentation", conn=content_db
    )
    store.retire_ref(row.id, conn=content_db)
    restore = Mock(wraps=store.restore_ref)
    monkeypatch.setattr(store, "restore_ref", restore)
    response = asyncio.run(refs.undelete(web_request, "pres", row.id))
    assert response.status_code == 303
    assert response.headers["location"] == f"/refs/pres/{row.id}"
    restore.assert_called_once_with(row.id)
    assert store.fetch_refs_by_ids([row.id])[row.id].retired_at is None


@pytest.mark.db
@pytest.mark.parametrize(
    ("namespace", "value", "name"),
    [
        ("OPEN", "topic:erase", "topic:erase"),
        ("FLAG", "erase", "erase"),
        ("SPACE", "erase", "SPACE:erase"),
        ("OPEN", "topic:", "topic:unnamed"),
    ],
)
def test_tag_delete_removes_matching_tags_in_both_layouts(
    web_request: Request,
    core_runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    value: str,
    name: str,
) -> None:
    from precis_web.routes import tags

    tagged = content.put("memory", text="Tagged", tags=[name, "keep"])
    untouched = content.put("memory", text="Unrelated", tags=["keep"])
    retired = content.put("memory", text="Retired", tags=[name])
    content.retire(retired.id)
    store = core_runtime.live_store
    assert store is not None
    old = store.insert_ref(
        kind="pres", slug="w2-tag-delete", title="Old", conn=content_db
    )
    tag = (
        Tag.open(value)
        if namespace == "OPEN"
        else Tag.flag(value)
        if namespace == "FLAG"
        else Tag.closed(namespace, value)
    )
    store.add_tag(old.id, tag, conn=content_db)
    store.add_tag(old.id, Tag.open("keep"), conn=content_db)
    bound = Mock(wraps=api.bind)
    monkeypatch.setattr(api, "bind", bound)

    response = asyncio.run(
        tags.delete_tag(web_request, namespace=namespace, value=value, q="", back="")
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/drive?k=tag"
    assert content.get(tagged.id)[0].tags == ["keep"]
    assert content.get(untouched.id)[0].tags == ["keep"]
    assert name not in content.get(retired.id, follow=False)[0].tags
    assert not store.has_tag(old.id, namespace, value)
    assert store.has_tag(old.id, "OPEN", "keep")
    assert bound.call_args.kwargs == {"actor": ACTOR, "viewer": None}


def test_tag_delete_pages_before_mutating_and_binds_the_web_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis import profiles
    from precis_web.routes import tags

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    connection = Mock()
    connection.transaction.return_value = nullcontext()
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    store.get_web_user.return_value = SimpleNamespace(abbrev="reader")
    monkeypatch.setattr(tags, "get_store", lambda request: store)
    door = CoreMemoryHandler(store.pool, actor=ACTOR)
    runtime = SimpleNamespace(
        hub=SimpleNamespace(copied_database=False, handler_for=lambda kind: door)
    )
    monkeypatch.setattr(tags, "get_runtime", lambda request: runtime)
    monkeypatch.setattr(
        tags,
        "human_write_context",
        lambda request: revision_context(actor="user:reader"),
    )
    backend = Mock(spec=Content)
    remaining = list(range(1, 2002))

    def find(**kwargs: Any) -> list[SimpleNamespace]:
        assert kwargs["tags"] == ["topic:erase"]
        assert kwargs["retired"] is True
        assert kwargs["limit"] == 1000
        start = kwargs["offset"]
        return [
            SimpleNamespace(id=ident, type="memory", owner=None)
            for ident in remaining[start : start + 1000]
        ]

    def remove(ids: list[int], **kwargs: Any) -> None:
        assert kwargs == {"remove": ["topic:erase"]}
        remaining[:] = [ident for ident in remaining if ident not in ids]

    backend.find.side_effect = find
    backend.tag.side_effect = remove
    bound = Mock(return_value=backend)
    monkeypatch.setattr(api, "bind", bound)
    with profiles.viewing_as("reader-login"):
        response = asyncio.run(
            tags.delete_tag(
                Mock(), namespace="OPEN", value="topic:erase", q="", back=""
            )
        )
    assert response.status_code == 303
    assert remaining == []
    assert [call.kwargs["offset"] for call in backend.find.call_args_list] == [
        0,
        1000,
        2000,
    ]
    assert [len(call.args[0]) for call in backend.tag.call_args_list] == [1000, 1000, 1]
    bound.assert_called_once_with(connection, actor="user:reader", viewer="user:reader")
    store.get_web_user.assert_called_once_with("reader-login")


def test_tag_delete_keeps_legacy_statement_without_binding_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis_web.routes import tags

    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    connection = Mock()
    connection.transaction.return_value = nullcontext()
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    monkeypatch.setattr(tags, "get_store", lambda request: store)
    monkeypatch.setattr(tags, "get_runtime", lambda request: _NOT_COPIED)
    forbidden = Mock(side_effect=AssertionError("core content bound"))
    monkeypatch.setattr(api, "bind", forbidden)
    response = asyncio.run(
        tags.delete_tag(Mock(), namespace="OPEN", value="erase", q="", back="")
    )
    assert response.status_code == 303
    assert connection.execute.call_count == 1
    assert connection.execute.call_args.args[1] == ("OPEN", "erase")
    store.get_web_user.assert_not_called()
    forbidden.assert_not_called()


@pytest.mark.parametrize(
    "namespace", ["STATUS", "DREAM", "PRIO", "SRC", "CACHE", "EMBED", "LLM"]
)
def test_protected_tag_delete_refuses_before_writing(
    monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    from fastapi import HTTPException

    from precis_web.routes import tags

    forbidden = Mock(side_effect=AssertionError("store accessed"))
    monkeypatch.setattr(tags, "get_store", forbidden)
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            tags.delete_tag(Mock(), namespace=namespace, value="value", q="", back="")
        )
    assert error.value.status_code == 400
    forbidden.assert_not_called()


SEARCH_SHAPES = [
    {"q": "topic", "angle": 0.5},
    {"like": "paper:1"},
    {"view": "dreamable"},
]


@pytest.mark.parametrize("shape", SEARCH_SHAPES)
@pytest.mark.parametrize("kind", ["memory", "paper,memory", ["paper", "memory"], "me"])
@pytest.mark.parametrize("nested", [False, True])
def test_explicit_core_memory_dreaming_search_refuses_before_chunk_access(
    monkeypatch: pytest.MonkeyPatch,
    shape: dict[str, Any],
    kind: str | list[str],
    nested: bool,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    runtime = PrecisRuntime(config=PrecisConfig(), hub=Hub())
    forbidden = Mock(side_effect=AssertionError("legacy chunks accessed"))
    monkeypatch.setattr(runtime, "_resolve_angle_seed", forbidden)
    args = {"kind": kind, **({"__extras__": shape} if nested else shape)}
    body, failed = runtime.dispatch_with_status("search", args)
    assert failed
    assert "BadInput" in body
    assert "memory's dreaming search has not moved to the new layout" in body
    assert 'search {"t": "memory", "q": "..."}' in body
    forbidden.assert_not_called()


@pytest.mark.parametrize("shape", SEARCH_SHAPES)
@pytest.mark.parametrize("kind", [None, "*", "all", "paper,draft"])
@pytest.mark.parametrize("core", [False, True])
def test_dreaming_search_defaults_and_stamps_only_selected_kinds(
    monkeypatch: pytest.MonkeyPatch,
    shape: dict[str, Any],
    kind: str | None,
    core: bool,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory" if core else "")
    store = Mock(spec=Store)
    store.chunks = Mock()
    block = SimpleNamespace(id=7, text="A paper passage", ord=0)
    ref = SimpleNamespace(id=1, kind="paper", title="Paper", slug="paper")
    hits = [(block, ref, 1.0)]
    store.chunks.angle_neighbours.return_value = hits
    store.chunks.dreamable_region.return_value = (7, hits)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=Hub(store=store))
    monkeypatch.setattr(
        runtime, "_resolve_angle_seed", lambda like, q: ([1.0], None, "topic")
    )

    if shape.get("view") == "dreamable":
        response = runtime._dispatch_dreamable(kind, shape)
        selected = store.chunks.dreamable_region.call_args.kwargs["kinds"]
        store.chunks.touch_last_dreamt.assert_called_once_with([7])
        store.chunks.bump_salience.assert_not_called()
    else:
        response = runtime._dispatch_angle(kind, shape)
        selected = store.chunks.angle_neighbours.call_args.kwargs["kinds"]
        store.chunks.bump_salience.assert_called_once_with([7])
        store.chunks.touch_last_dreamt.assert_not_called()
    assert "Paper" in response.body
    expected = (
        ("paper", "draft")
        if core or kind == "paper,draft"
        else ("paper", "memory", "draft")
    )
    assert selected == expected


@pytest.mark.parametrize("shape", SEARCH_SHAPES)
def test_explicit_memory_target_stays_available_with_legacy_layout(
    monkeypatch: pytest.MonkeyPatch, shape: dict[str, Any]
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    store = Mock(spec=Store)
    store.chunks = Mock()
    store.chunks.angle_neighbours.return_value = []
    store.chunks.dreamable_region.return_value = (None, [])
    runtime = PrecisRuntime(config=PrecisConfig(), hub=Hub(store=store))
    monkeypatch.setattr(
        runtime, "_resolve_angle_seed", lambda like, q: ([1.0], None, "topic")
    )
    if shape.get("view") == "dreamable":
        runtime._dispatch_dreamable("memory", shape)
        selected = store.chunks.dreamable_region.call_args.kwargs["kinds"]
    else:
        runtime._dispatch_angle("memory", shape)
        selected = store.chunks.angle_neighbours.call_args.kwargs["kinds"]
    assert selected == ("memory",)


@pytest.mark.db
def test_tag_delete_on_a_copied_database_changes_only_core(
    web_request: Request,
    core_runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis_web.routes import tags

    store = core_runtime.live_store
    assert store is not None
    old = store.insert_ref(kind="pres", slug="w2-copied", title="Old", conn=content_db)
    store.add_tag(old.id, Tag.open("topic:erase"), conn=content_db)
    tagged = content.put("memory", text="Tagged", tags=["topic:erase", "keep"])
    monkeypatch.setattr(core_runtime.hub, "copied_database", True)
    with _frozen(content_db):
        response = asyncio.run(
            tags.delete_tag(
                web_request, namespace="OPEN", value="topic:erase", q="", back=""
            )
        )
    assert response.status_code == 303
    assert content.get(tagged.id)[0].tags == ["keep"]
    assert store.has_tag(old.id, "OPEN", "topic:erase")


@pytest.mark.db
def test_undelete_on_a_copied_database_writes_no_old_table(
    web_request: Request,
    core_runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis_web.routes import refs

    row = content.put("memory", text="Retired prose")
    content.retire(row.id)
    monkeypatch.setattr(core_runtime.hub, "copied_database", True)
    with _frozen(content_db):
        response = asyncio.run(refs.undelete(web_request, "memory", row.id))
    assert response.status_code == 303
    assert content.get(row.id, follow=False)[0].retired_at is None

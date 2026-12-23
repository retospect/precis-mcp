"""The typed reader uses the same content doors and grants on every call."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

from precis import alerts, user_context
from precis.content import gate, registry
from precis.content.kinds.alert import ACKED, SEEN
from precis.content.reader import Link, _Reader, read_page
from precis.docstore.core import pin_seal, viewer_groups
from precis.store import Store
from precis.testing.content import (
    attention_reads,
    register_type,
    registry_rows,
    reserve_copied_group,
    seed_created_at,
    temporary_registry,
)
from precis.testing.db import connection_dsn
from precis.users import hash_password
from precis.utils.search_merge import ranked_page

pytestmark = pytest.mark.db
LOGIN = "reader"
ACTOR = "user:rdr"


@pytest.fixture(autouse=True)
def account(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,alert")
    store.create_web_user(login=LOGIN, abbrev="rdr", password=hash_password("test"))
    monkeypatch.setattr("precis.content._configured_embedder", lambda _: None)


def test_account_rechecked_and_scoped_requests_fail_closed(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    assert not read_page(store, LOGIN, "memory").items
    with pytest.raises(LookupError):
        read_page(store, "unknown", "memory")
    with (
        user_context.user_scope(9999),
        gate.credential(None),
        pytest.raises(LookupError),
    ):
        read_page(store, LOGIN, "memory")
    user = store.get_web_user(LOGIN)
    assert user is not None
    with user_context.user_scope(user.id), pytest.raises(LookupError):
        read_page(store, LOGIN, "memory")
    assert store.set_web_user_disabled(LOGIN, disabled=True)
    with pytest.raises(LookupError):
        read_page(store, LOGIN, "memory")


@pytest.mark.parametrize("kind", ["memory", "todo", "gripe"])
def test_order_and_focus_match_mcp(
    store: Store, content: Content, content_db: psycopg.Connection[Any], kind: str
) -> None:
    source = "todo" if kind == "gripe" else kind
    for i in range(8):
        content.put(
            source,
            title=f"Report {i}",
            text="annual review",
            tags=["gripe"] if i % 2 else [],
        )
    content_db.commit()
    handler = registry.handler_class(source)(store.pool, actor=ACTOR, viewer=ACTOR)
    results = handler.search(
        q="annual", tags=["gripe"] if kind == "gripe" else None, view="summary", limit=3
    )
    page = read_page(store, LOGIN, kind, q="annual", limit=3)
    assert len(page.items) == 3
    assert results.result_ids
    assert [i.handle for i in page.items] == [
        f"{handler.code}{n}" for n in results.result_ids
    ]
    focus = page.items[0].handle
    detail = read_page(store, LOGIN, kind, handle=focus)
    assert detail.detail == handler.get(id=focus, view="full", mark=None).body
    assert detail.items[0].text == "annual review"
    assert attention_reads(content_db, results.result_ids[0]) == 0


def test_union_matches_mcp_and_read_cost_is_per_batch(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(10):
        memory = content.put("memory", title=f"Report {i}", text="annual review")
        todo = content.put("todo", title=f"Report {i}", text="annual review")
        content.link(todo.id, "cites", memory.id)
    content_db.commit()
    streams = [
        registry.handler_class(kind)(store.pool, actor=ACTOR, viewer=ACTOR).search_hits(
            q="annual", limit=30
        )
        for kind in ("alert", "memory", "todo")
    ]
    hits, _ = ranked_page(streams, offset=0, limit=30)
    assert len(hits) == 20
    execute = psycopg.Connection.execute
    calls = 0

    def count(
        conn: psycopg.Connection[Any], query: Any, *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal calls
        calls += 1
        return execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", count)
    read_page(store, LOGIN, "search", q="annual", limit=1)
    single = calls
    calls = 0
    page = read_page(store, LOGIN, "search", q="annual")
    assert [row.handle for row in page.items] == [hit.uhandle for hit in hits]
    assert calls == single > 0
    calls = 0
    read_page(store, LOGIN, "todo", limit=1)
    single = calls
    calls = 0
    tasks = read_page(store, LOGIN, "todo").items
    assert len(tasks) == 10 and all(len(row.links) == 1 for row in tasks)
    assert calls == single > 0


def test_todo_and_gripe_links_are_visible_one_hop_only(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    parent = content.put("todo", title="Project", text="Plan")
    task = content.put(
        "todo", title="Issue", text="Review", parent=parent.id, tags=["gripe"]
    )
    child = content.put("todo", title="Step", text="Check", parent=task.id)
    content.put("todo", title="Unrelated", text="Leaf", parent=child.id)
    reply = content.put("todo_comment", under=task.id, text="Evidence attached")
    for _ in range(6):
        content.put(
            "todo_comment", under=task.id, text="Private reply", owner="user:other"
        )
    memory = content.put("memory", title="Source", text="Fact")
    alert = content.put("alert", title="Incident", text="Detail")
    denied = content.put("memory", title="Denied", text="Secret")
    retired = content.put("memory", title="Gone", text="Secret")
    for target in (
        denied,
        retired,
        content.put("memory", title="Private", text="Secret", owner="user:other"),
        content.put("skill", title="No route", text="Secret"),
    ):
        content.link(task.id, "related-to", target.id)
    content.link(task.id, "cites", memory.id)
    content.link(alert.id, "related-to", task.id)
    content.retire(retired.id)
    content_db.commit()
    expected = {
        Link("todo", parent.handle, "Project", "parent"),
        Link("todo", child.handle, "Step", "child"),
        Link("memory", memory.handle, "Source", "cites"),
        Link("alert", alert.handle, "Incident", "related-to"),
    }
    with gate.credential(lambda _kind, key: key != denied.id):
        for kind in ("todo", "gripe"):
            listing = read_page(store, LOGIN, kind)
            item = next(row for row in listing.items if row.handle == task.handle)
            assert set(item.links) == expected
            detail = read_page(store, LOGIN, kind, handle=task.handle).items[0]
            assert set(detail.links) == expected | {
                Link("todo", reply.handle, "Evidence attached", "comment")
            }
        comment = read_page(store, LOGIN, "todo", handle=reply.handle).items[0]
        assert comment.links == (Link("todo", task.handle, "Issue", "parent"),)
    assert attention_reads(content_db, memory.id) == 0


def test_retained_gripes_use_archive_grants_and_visible_links(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    if "gripe" not in registry_rows(content_db):
        register_type(content_db, type="gripe", code="gr")
    old = content.put("gripe", title="Retained", text="report")
    other = content.put("gripe", title="Private", text="report", owner="user:other")
    task = content.put("todo", title="Plan", text="report", tags=["gripe"])
    content.link(old.id, "related-to", task.id)
    content.link(other.id, "related-to", task.id)
    content_db.commit()
    page = read_page(store, LOGIN, "gripe", q="report")
    assert [r.handle for r in page.items] == [task.handle, old.handle]
    assert page.items[0].links == (Link("gripe", old.handle, "Retained", "related-to"),)
    assert page.items[1].links == (Link("todo", task.handle, "Plan", "related-to"),)
    focus = read_page(store, LOGIN, "gripe", handle=old.handle)
    assert focus.items[0].links == page.items[1].links
    assert other.handle not in repr(page)
    with pytest.raises(LookupError):
        read_page(store, LOGIN, "gripe", handle=other.handle)
    with gate.credential(lambda kind, _key: kind != "gripe"):
        assert not read_page(store, LOGIN, "gripe").items[0].links
        with pytest.raises(LookupError):
            read_page(store, LOGIN, "gripe", handle=old.handle)
    assert attention_reads(content_db, old.id) == 0
    latest = content.put("gripe", title="Newest", text="Fresh")
    content_db.commit()
    assert read_page(store, LOGIN, "gripe", limit=1).items[0].handle == latest.handle


def test_private_rows_links_and_comments_are_absent(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    mine = content.put("memory", title="Visible", text="annual review", owner=ACTOR)
    hidden = content.put(
        "memory", title="Private", text="annual review", owner="user:other"
    )
    content.link(mine.id, "related-to", hidden.id)
    root = content.put(
        "todo", title="Private", text="annual review", owner="user:other"
    )
    piece = content.put("todo_comment", text="annual private", under=root.id)
    plain = content.put("todo", title="Task", text="annual review")
    content_db.commit()
    page = read_page(store, LOGIN, "search", q="annual")
    assert {row.handle for row in page.items} == {mine.handle, plain.handle}
    detail = read_page(store, LOGIN, "search", handle=mine.handle)
    assert "Private" not in repr(detail) and hidden.handle not in repr(detail)
    for kind, token in (
        ("memory", hidden.handle),
        ("memory", plain.handle),
        ("todo", piece.handle),
        ("gripe", plain.handle),
        ("search", "me0"),
        ("search", "me99999999"),
        ("search", "sk100"),
        ("alert", "/open"),
    ):
        with pytest.raises(LookupError):
            read_page(store, LOGIN, kind, handle=token)
    with gate.credential(lambda _kind, key: key != mine.id):
        assert not read_page(store, LOGIN, "memory").items
        with pytest.raises(LookupError):
            read_page(store, LOGIN, "search", handle=mine.handle)


def test_memory_focus_shows_only_current_permitted_seals(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,seal")
    memory = content.put("memory", title="Fact", text="Original")
    for owner in (ACTOR, "user:other"):
        witness = content.put(
            "seal",
            title="Human witness" if owner == ACTOR else "Private witness",
            text="Unpublished notes",
            data={"level": "human", "of_hash": memory.hash.hex()},
            owner=owner,
        )
        pin_seal(content, witness, memory)
        if owner == ACTOR:
            visible = witness
    content_db.commit()
    assert not read_page(store, LOGIN, "memory").seals
    for kind in ("memory", "search"):
        page = read_page(store, LOGIN, kind, handle=memory.handle)
        assert page.seals == (f"{visible.handle} — Human witness",)
        assert "Private" not in repr(page) and "Unpublished" not in repr(page)
    with gate.credential(lambda kind, _key: kind != "seal"):
        assert not read_page(store, LOGIN, "memory", handle=memory.handle).seals
    content.edit(memory.id, text="Revised")
    content_db.commit()
    current = read_page(store, LOGIN, "memory", handle=memory.handle)
    assert not current.seals and "older seal" not in repr(current)


def test_alerts_use_open_only_and_filter_before_derivation(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    def put(title: str, **data: str) -> str:
        return content.put(
            "alert",
            title=title,
            text="disk space",
            tags=[alerts.STATE_OPEN],
            data={
                "alert_source": "test",
                "fingerprint": title,
                "severity": "warn",
                **data,
            },
        ).handle

    visible = put("Visible")
    put("Silenced", acked_until=(datetime.now(UTC) + timedelta(days=1)).isoformat())
    refused = put("Refused")
    content_db.commit()
    with gate.credential(lambda _kind, key: f"al{key}" != refused):
        page = read_page(store, LOGIN, "alert")
        assert [row.handle for row in page.items] == [visible]
        assert page.items[0].text == "disk space"
        assert not read_page(store, LOGIN, "alert", q="Refused").items


def test_alert_occurrences_use_sightings_instead_of_bookkeeping(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    alert = content.put("alert", title="Disk", text="Storage", tags=[alerts.STATE_OPEN])
    seed_created_at(content_db, alert.id, datetime(2024, 1, 1, tzinfo=UTC))
    content.state(alert.id, SEEN, {"count": 2, "at": "2024-01-03T01:00:00+01:00"})
    content.state(alert.id, ACKED, {"until": "2024-01-05T00:00:00Z"})
    content.edit(alert.id, title="Disk space")
    content_db.commit()
    listing = read_page(store, LOGIN, "alert").items
    detail = read_page(store, LOGIN, "alert", handle=alert.handle).items
    assert listing == detail and len(listing) == 1
    assert listing[0].first_occurred == "2024-01-01T00:00:00+00:00"
    assert listing[0].last_occurred == "2024-01-03T00:00:00+00:00"


def test_group_reservation_requires_completed_copy_and_no_groups(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.port.runner import Runner

    reserve_copied_group(content_db)
    monkeypatch.setattr(Runner, "copied", lambda self, conn: False)
    with pytest.raises(LookupError):
        viewer_groups(content_db, ACTOR)
    monkeypatch.setattr(Runner, "copied", lambda self, conn: True)
    assert viewer_groups(content_db, ACTOR) is None
    content.put("group", title="Group with no membership registry")
    with pytest.raises(LookupError):
        viewer_groups(content_db, ACTOR)


def test_group_registration_and_grants(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert viewer_groups(content_db, ACTOR) is None
    register_type(content_db, type="group", code="gg")
    with pytest.raises(LookupError):
        viewer_groups(content_db, ACTOR)
    link_type_put(content_db, slug="in-group")
    group = content.put("group", data={"grants": {ACTOR: "read"}})
    shared = content.put(
        "memory", title="Shared", text="annual review", owner="user:other"
    )
    mine = content.put("memory", title="Mine", text="annual review", owner=ACTOR)
    content.put("memory", title="Unowned", text="annual review")
    content.link(shared.id, "in-group", group.id)
    assert viewer_groups(content_db, LOGIN) == []
    granted = viewer_groups(content_db, ACTOR)
    assert granted == [group.id]
    # Keep temporary registry entries in this fixture's rolled-back transaction.
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    reader = _Reader(store, LOGIN, ACTOR, granted)
    assert {i.handle for i in reader.read("memory", "", "", 30).items} == {
        mine.handle,
        shared.handle,
    }
    owner_only = _Reader(store, LOGIN, ACTOR, [])
    assert [i.handle for i in owner_only.read("memory", "", "", 30).items] == [
        mine.handle
    ]
    with pytest.raises(LookupError):
        owner_only.read("memory", "", shared.handle, 30)


def test_partial_registration_and_no_grants_cannot_expand_access(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    mine = content.put("memory", title="Mine", text="annual", owner=ACTOR)
    content.put("memory", title="Shared", text="annual")
    content_db.commit()
    dsn = connection_dsn(content_db)
    with temporary_registry(dsn, links=["in-group"]):
        with pytest.raises(LookupError):
            read_page(store, LOGIN, "memory")
        with temporary_registry(dsn, types=[("group", "gg")]):
            page = read_page(store, LOGIN, "memory")
            assert [i.handle for i in page.items] == [mine.handle]


def test_limits_and_off_surface_kinds(
    store: Store, monkeypatch: pytest.MonkeyPatch, content_db: psycopg.Connection[Any]
) -> None:
    for size in (0, True, 101):
        with pytest.raises(ValueError):
            read_page(store, LOGIN, "todo", limit=size)
    with pytest.raises(ValueError):
        read_page(store, LOGIN, "search", q="invalid\0")
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    for kind in ("todo", "gripe", "alert", "seal", "profile"):
        with pytest.raises(LookupError):
            read_page(store, LOGIN, kind)

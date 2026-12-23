"""An issue is a todo throughout its life. The original gr ids stay readable."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.content import archive, daily, gate, registry
from precis.content.kinds.todo import TodoHandler
from precis.errors import BadInput, Conflict, Denied, NotFound
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.testing.db import connection_dsn
from precis.utils.db import with_tcp_keepalive

pytestmark = pytest.mark.db


@pytest.fixture
def handler(
    content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> TodoHandler:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "todo,memory,seal,alert")
    monkeypatch.setattr("precis.content._configured_embedder", lambda conn: None)
    return TodoHandler(
        SimpleNamespace(connection=lambda: nullcontext(content_db)), actor=ACTOR
    )


def test_quarantine_follows_parent_only(
    handler: TodoHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    assert "gripe" not in registry.entries()
    skill = content.put(
        "skill",
        title="gripe-triage",
        text="Triage carefully",
        names=[("sk", "gripe-triage")],
    )
    issue = handler.put(text="Issue", tags=["gripe"]).ref_id
    assert issue
    root = content.get(daily.ROOT)[0]
    assert content.get(issue)[0].parent == root.id
    assert daily.triage_candidates(content_db) == [issue]
    assert content.links(root.id, types="uses-skill")[0].dst == skill.id
    child = handler.put(text="Investigation", parent_id=issue).ref_id
    assert child
    ids = handler.put(text="First investigation", id=child).result_ids
    assert ids
    piece = ids[0]
    assert content.get(piece)[0].root == child
    for key in [root.id, issue, child]:
        for tag in ["factory:build", "plan-root", "claimed-by:test"]:
            with pytest.raises((BadInput, Denied)):
                handler.tag(id=key, add=[tag])
    assert not handler.search(doable=True).result_ids
    with handler._request():
        assert skill in daily.expand(
            handler, content.get(child)[0], handler._principal()
        )
    project = handler.put(text="Project").ref_id
    handler.link(id=issue, rel="parent", target=project)
    with handler._request():
        assert skill not in daily.expand(
            handler, content.get(child)[0], handler._principal()
        )
    assert handler.search(doable=True).result_ids == [child]
    assert content.get(piece)[0].root == child
    handler.tag(id=child, add=["factory:build"])
    row = content.get(issue)[0]
    with pytest.raises(BadInput):
        handler.edit(id=issue, text="Cycle", parent=child, expect=row.hash.hex())
    assert content.get(issue)[0].hash == row.hash
    another = handler.put(text="Second project").ref_id
    handler.edit(id=issue, text="Revised", parent=another, expect=row.hash.hex())
    changed = content.get(issue)[0]
    assert (changed.parent, changed.text) == (another, "Revised")
    assert content.get(piece)[0].root == child


def test_replies_and_doable(handler: TodoHandler, content: Content) -> None:
    a = content.put("todo", text="Task")
    b = content.put("todo", text="Blocker")
    c = content.put("todo", text="Third")
    handler.link(id=a.id, rel="blocked-by", target=b.id)
    assert a.id not in (handler.search(doable=True).result_ids or [])
    handler.tag(id=b.id, add=["STATUS:done"])
    assert a.id in (handler.search(doable=True).result_ids or [])
    child = handler.put(parent_id=a.id, text="Split work").ref_id
    assert child and a.id not in (handler.search(doable=True).result_ids or [])
    ids = handler.put(id=a.id, text="unique search reply").result_ids
    assert ids
    piece = ids[0]
    handler.put(id=c.id, text="unique search reply")
    row = content.get(piece)[0]
    assert row.pos == row.id and row.parent is None and row.root == a.id
    assert handler.search(q="unique", root=a.id).result_ids == [piece]
    with gate.credential(lambda kind, key: key == a.id):
        assert handler.search(q="unique", limit=1).result_ids == [piece]
        with pytest.raises(BadInput):
            handler.search(q="unique", root=c.id)
    with pytest.raises(NotFound):
        handler.edit(id=piece, text="Changed", expect=row.hash.hex())


def test_read_retained_records(
    handler: TodoHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    if "gripe" not in registry_rows(content_db):
        register_type(content_db, type="gripe", code="gr")
    old = content.put("gripe", text="Preserved")
    assert (
        "Preserved"
        in archive.read(handler._pool, old.handle, actor=ACTOR, mark=None).body
    )
    with gate.credential(lambda kind, key: False), pytest.raises(NotFound):
        archive.read(handler._pool, old.handle, actor=ACTOR)


def test_concurrent_bootstrap(
    handler: TodoHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    content.put("skill", title="triage", text="Triage", names=[("sk", "gripe-triage")])
    content_db.commit()
    dsn = with_tcp_keepalive(connection_dsn(content_db))

    def submit(i: int) -> int | None:
        pool = SimpleNamespace(
            connection=lambda: psycopg.connect(dsn, options="-clock_timeout=5000")
        )
        return (
            TodoHandler(pool, actor=ACTOR).put(text=f"Issue {i}", tags=["gripe"]).ref_id
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        ids = [i for i in workers.map(submit, range(2)) if i]
    root = content.get(daily.ROOT)[0]
    assert len(ids) == 2 and {r.parent for r in content.get(ids)} == {root.id}
    assert len(content.links(root.id, types="uses-skill")) == 1


def test_bootstrap_read_only_filing(
    handler: TodoHandler, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_MCP_DENY_VERBS", "put,edit,delete,tag,link")
    monkeypatch.setenv("PRECIS_CURRENT_AGENTLOG", "4711")
    issue = handler.put(text="The report", tags=["gripe"]).ref_id
    assert issue
    root = content.get(daily.ROOT)[0]
    assert content.get(issue)[0].parent == root.id
    skill = content.get(daily.TRIAGE)[0]
    assert skill.text and "gripe-triage" in skill.text
    extra: dict[str, Any]
    for extra in (
        {"tags": ["gripe", "factory:build"]},
        {"tags": ["gripe"], "id": issue},
        {"tags": ["gripe"], "link": root.id},
        {},
    ):
        with pytest.raises(Denied) as error:
            handler.put(text="refused", **extra)
        hint = error.value.next
        assert isinstance(hint, str) and "todo/put" in hint and "gripe" in hint
        assert "id=" not in hint
    assert content.find(types="todo", count=True) == 2


def test_atomic_triage_receipt(
    content_db: psycopg.Connection[Any],
    content: Content,
    handler: TodoHandler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.testing.jobrun import seed_actor

    seed_actor(content_db, "worker")
    if "python" not in registry_rows(content_db):
        register_type(content_db, type="python", code="py")
    code = content.put("python", text="class Current: pass")
    project = content.put("todo", text="Target", tags=["plan-root"])
    td = handler.put(text="Issue", tags=["gripe"]).ref_id
    assert td
    piece = content.put("todo_comment", under=td, text="Already noted")
    receipt = {
        "triage_snapshot": daily.triage_snapshot(content_db, td),
        "code_anchor": code.handle,
        "target_plan": project.handle,
    }
    with pytest.raises(NotFound):
        daily.complete_triage(
            content_db, td, "OK", "Summary", {**receipt, "code_anchor": "py999999"}
        )
    with pytest.raises(Denied):
        daily.complete_triage(
            content_db, td, "OK", "Summary", {**receipt, "target_plan": f"td{td}"}
        )
    original = content.get(td)[0]
    content.edit(td, text="A revised issue")
    with pytest.raises(Conflict):
        daily.complete_triage(content_db, td, "OK", "Summary", receipt)
    assert content.get(td)[0].parent == original.parent
    assert content.find(types="todo_comment", under=td, count=True) == 1
    receipt["triage_snapshot"] = daily.triage_snapshot(content_db, td)
    for _ in range(2):
        daily.complete_triage(content_db, td, "OK", "Summary", receipt)
    assert content.get(td)[0].parent == project.id
    assert content.get(piece.id)[0].root == td
    assert content.find(types="todo_comment", under=td, count=True) == 2
    assert [edge.dst for edge in content.links(td, types="see-also")] == [code.id]
    issue = handler.put(text="Duplicate", tags=["gripe"]).ref_id
    assert issue
    noise = {"triage_snapshot": daily.triage_snapshot(content_db, issue)}
    for _ in range(2):
        daily.complete_triage(content_db, issue, "NOISE", "Duplicate", noise)
    assert "STATUS:won't-do" in content.get(issue)[0].tags
    assert content.find(types="todo_comment", under=issue, count=True) == 1
    assert daily.triage_candidates(content_db) == []
    issue = handler.put(text="Third issue", tags=["gripe"]).ref_id
    assert issue
    checked: list[str] = []
    monkeypatch.setattr(daily, "_python_source", checked.append)
    address = "python:example/src/mod.py/Function"
    daily.complete_triage(
        content_db,
        issue,
        "OK",
        "Root cause",
        {
            "triage_snapshot": daily.triage_snapshot(content_db, issue),
            "code_anchor": address,
            "target_plan": project.handle,
        },
    )
    assert checked == [address]
    assert [edge.dst_name for edge in content.links(issue, types="see-also")] == [
        address
    ]

    blocked = handler.put(text="Blocked", tags=["gripe"]).ref_id
    assert blocked
    assert daily.triage_candidates(content_db) == [blocked]
    handler.tag(id=blocked, add=["STATUS:blocked"])
    assert daily.triage_candidates(content_db) == []

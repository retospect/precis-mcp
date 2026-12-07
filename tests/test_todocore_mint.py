"""Core minting is atomic and never falls through to the old content tables."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.registry import link_type_put

from precis.errors import BadInput
from precis.plans import nodes, templates
from precis.store import Store, Tag
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import comments, read
from precis.workers import gripe_dispatch


def _forbid_old(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "tx",
        "get_ref",
        "insert_ref",
        "stamp_ref_meta",
        "add_tag",
        "remove_tag",
        "add_link",
        "tags_for",
    ):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError("old store call"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(insert_chunks=Mock(side_effect=AssertionError("old chunks"))),
    )
    monkeypatch.setattr(
        templates.datarow, "record_score", Mock(side_effect=AssertionError("old score"))
    )
    monkeypatch.setattr(
        templates, "log_plan_event", Mock(side_effect=AssertionError("old logbook"))
    )


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    types = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    edges = registry_rows(content_db, links=True)
    for slug in ("blocked-by", "related-to"):
        if slug not in edges:
            link_type_put(content_db, slug=slug)
    core = Content(content_db, actor=ACTOR)
    monkeypatch.setattr(read, "on_core", lambda kind: kind in {"todo", "gripe"})
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    _forbid_old(store, monkeypatch)
    return core


def test_direct_mint_core_graph_score_state_and_comments(
    store: Store, content: Content
) -> None:
    gripe = content.put(
        "gripe",
        title="widget leaks",
        text="Reproduce the leak.",
        tags=["STATUS:open"],
        data={"dispatch_score": 7},
    )
    content.put("gripe_comment", under=gripe.id, text="Check the seal.")
    mint = templates.mint_gripe_fix_direct(
        store,
        gripe_id=gripe.id,
        root_meta={"pipeline": {"stage": "ready"}, "scope": "widget"},
    )
    assert set(mint.ids) == {"root", "build", "review", "gate", "validate"}
    rows = read.records(content, mint.ids.values())
    root = rows[mint.root_id]
    assert "plan-root" in root.tags
    assert root.data == {"auto_close": True, "dispatch_score": 7, "scope": "widget"}
    assert root.state["factory.pipeline"] == {"stage": "ready"}
    for key, id in mint.ids.items():
        row = rows[id]
        assert "STATUS:open" in row.tags
        assert not any(tag.startswith("plan:") for tag in row.tags)
        assert nodes.MINT_HOLD_TAG not in row.tags
        if key != "root":
            assert row.parent == mint.root_id
            assert "plan-root" not in row.tags
    by_id = {id: key for key, id in mint.ids.items()}
    assert {
        (by_id[e.src], by_id[e.dst])
        for e in content.links(list(rows), types="blocked-by")
        if e.dst is not None
    } == {("review", "build"), ("gate", "build"), ("validate", "gate")}
    assert [
        (e.src, e.dst) for e in content.links(mint.root_id, types="related-to")
    ] == [(mint.root_id, gripe.id)]
    build = rows[mint.ids["build"]]
    assert "Reproduce the leak." in (build.text or "")
    assert "Check the seal." in (build.text or "")
    assert [
        r.text for r in comments.pieces(content, mint.ids["gate"], "todo_comment")
    ] == [templates.GATE_SHA_NOTE]


def test_core_comment_append_keeps_marker_and_worker_attribution(
    store: Store, content: Content
) -> None:
    gripe = content.put("gripe", title="widget leaks")
    gripe_dispatch._append_comment(store, gripe.id, "dispatch: minted a plan")
    gripe_dispatch._append_comment(
        store, gripe.id, "dispatch: duplicate", once_prefix="dispatch:"
    )
    pieces = comments.pieces(content, gripe.id, "gripe_comment")
    assert [r.text for r in pieces] == ["dispatch: minted a plan"]
    assert pieces[0].data == gripe_dispatch.worker_comment_meta()
    content.retire(pieces[0].id)
    gripe_dispatch._append_comment(
        store, gripe.id, "dispatch: still duplicate", once_prefix="dispatch:"
    )
    assert len(comments.pieces(content, gripe.id, "gripe_comment", retired=True)) == 1


def test_core_mint_failure_rolls_back_nodes_and_pieces(
    store: Store, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    gripe = content.put("gripe", title="source")
    before = content.find(types="todo", count=True)
    original = templates._complete_core

    def fail(m: templates._Minter) -> None:
        original(m)
        raise RuntimeError("after pieces")

    monkeypatch.setattr(templates, "_complete_core", fail)
    with pytest.raises(RuntimeError, match="after pieces"):
        templates.mint_gripe_fix_direct(store, gripe_id=gripe.id)
    assert content.find(types="todo", count=True) == before
    assert content.find(types="todo_comment", count=True) == 0


def test_core_mint_refuses_a_retired_source(store: Store, content: Content) -> None:
    gripe = content.put("gripe", title="retired source")
    content.retire(gripe.id)
    with pytest.raises(BadInput, match="not found"):
        templates.mint_gripe_fix_direct(store, gripe_id=gripe.id)
    assert content.find(types="todo", count=True) == 0


@pytest.mark.parametrize("kind, retired", [("gripe", True), ("todo", False)])
def test_core_source_validation_precedes_all_writes(
    monkeypatch: pytest.MonkeyPatch, kind: str, retired: bool
) -> None:
    source = Mock(
        spec=Record,
        id=1,
        type=kind,
        retired_at=datetime(2026, 12, 1, tzinfo=UTC) if retired else None,
    )
    core = Mock(get=lambda ids, **kwargs: [source])
    connection = SimpleNamespace(transaction=lambda: nullcontext())
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    _forbid_old(store, monkeypatch)
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(read, "reader", lambda conn: core)
    with pytest.raises(BadInput, match="not found"):
        templates.mint_gripe_fix_direct(store, gripe_id=1)
    core.put.assert_not_called()


@pytest.mark.parametrize(
    ("mint", "kwargs", "name"),
    [
        (templates.mint_todo_build, {"todo_id": 1}, "todo-build"),
        (templates.mint_repo_batch, {"repo": "engine", "slices": [1]}, "repo-batch"),
        (templates.mint_pr_intake, {"pr": 1}, "pr-intake"),
    ],
)
def test_unported_templates_refuse_before_any_store_access(
    monkeypatch: pytest.MonkeyPatch, mint: Any, kwargs: dict[str, Any], name: str
) -> None:
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    with pytest.raises(BadInput, match=f"{name}: not on core yet"):
        mint(cast(Store, object()), **kwargs)


def test_marker_matching_keeps_sql_like_wildcards_and_case() -> None:
    assert comments.like("dispatch: node\nnext", "dispatch:%")
    assert comments.like("a_b rest", r"a\_b%")
    assert comments.like("axb", "a_b")
    assert not comments.like("Dispatch: node", "dispatch:%")
    with pytest.raises(ValueError, match="escape"):
        comments.like("x", "x\\")


def test_core_minter_routes_every_write_and_uses_one_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Poisoned store methods prove the core branch uses only bound Content."""
    now = datetime(2026, 12, 1, tzinfo=UTC)
    rows: dict[int, Any] = {}
    edges: list[tuple[int, str, int]] = []
    writes: list[tuple[str, Any]] = []
    connection = SimpleNamespace(transaction=Mock(side_effect=lambda: nullcontext()))
    pool = SimpleNamespace(connection=Mock(side_effect=lambda: nullcontext(connection)))
    store = Mock(pool=pool)

    def put(type: str, **kwargs: Any) -> Any:
        id = len(rows) + 1
        row = SimpleNamespace(
            id=id,
            type=type,
            title=kwargs.get("title"),
            text=kwargs.get("text"),
            data=kwargs.get("data") or {},
            state={},
            parent=kwargs.get("parent"),
            tags=list(kwargs.get("tags", [])),
            created_at=now,
        )
        rows[id] = row
        writes.append((type, kwargs))
        return row

    def tag(id: int, *, add: Any = (), remove: Any = ()) -> None:
        rows[id].tags = [t for t in rows[id].tags if t not in remove] + list(add)

    core = Mock(
        put=put,
        get=lambda ids, **kwargs: [rows[id] for id in ids if id in rows],
        links=lambda *args, **kwargs: [],
        link=lambda src, relation, dst: edges.append((src, relation, dst)),
        edit=lambda id, *, data: rows[id].data.update(data),
        tag=tag,
        state=lambda id, key, value: rows[id].state.update({key: value}),
        find=lambda **kwargs: [
            row
            for row in rows.values()
            if row.type == kwargs.get("types") and row.parent == kwargs.get("under")
        ],
    )
    gate = Mock(return_value=True)
    monkeypatch.setattr(read, "on_core", gate)
    binder = Mock(return_value=core)
    monkeypatch.setattr(read, "reader", binder)
    _forbid_old(store, monkeypatch)

    def build(m: templates._Minter) -> None:
        root = m.node("root", "root", {"auto_close": True, "dispatch": {"severity": 2}})
        m.node(
            "child",
            "child",
            {"op": "run_slice"},
            body="brief",
            blocked_by=("root",),
            comment="note",
        )
        m.stamp(root, {"pipeline": {"ready": True}, "dispatch_score": 5})
        m.tag(root, Tag.open(nodes.MINT_HOLD_TAG))

    mint = templates._run(store, None, build, related_to=99)
    root = rows[mint.root_id]
    assert root.tags == ["STATUS:open", "plan-root"]
    assert root.data == {"auto_close": True, "dispatch_score": 5}
    assert root.state == {
        "factory.dispatch": {"severity": 2},
        "factory.pipeline": {"ready": True},
    }
    assert edges == [
        (mint.ids["child"], "blocked-by", mint.root_id),
        (mint.root_id, "related-to", 99),
    ]
    assert writes[-1] == ("todo_comment", {"under": mint.ids["child"], "text": "note"})
    gate.assert_called_once_with("todo")
    pool.connection.assert_called_once_with()
    connection.transaction.assert_called_once_with()
    binder.assert_called_once_with(connection)

    # Exercise the public gripe path with the same poisoned old store.
    gripe = core.put(
        "gripe", title="leak", text="Reproduce it.", data={"dispatch_score": 7}
    )
    direct = templates.mint_gripe_fix_direct(
        store, gripe_id=gripe.id, root_meta={"dispatch": {"severity": 2}}
    )
    assert rows[direct.root_id].data["dispatch_score"] == 7
    assert rows[direct.root_id].state == {"factory.dispatch": {"severity": 2}}
    assert "Reproduce it." in rows[direct.ids["build"]].text
    assert rows[direct.ids["review"]].parent == direct.root_id
    assert (direct.root_id, "related-to", gripe.id) in edges


def test_core_dispatch_comment_never_uses_old_locks_or_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = SimpleNamespace(transaction=lambda: nullcontext())
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    _forbid_old(store, monkeypatch)
    core = Mock(find=Mock(return_value=[]))
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(read, "reader", lambda conn: core)
    for module, name in (
        (gripe_dispatch.todorows_locks, "lock_record"),
        (gripe_dispatch.todorows_body, "gripe_comment_marker"),
        (gripe_dispatch.todorows_body, "next_zero_based_ord"),
    ):
        monkeypatch.setattr(module, name, Mock(side_effect=AssertionError("old SQL")))
    gripe_dispatch._append_comment(store, 1, "dispatch: minted")
    core.lock.assert_not_called()
    core.put.assert_called_once_with(
        "gripe_comment",
        under=1,
        text="dispatch: minted",
        data=gripe_dispatch.worker_comment_meta(),
    )
    core.reset_mock()
    core.find.return_value = [SimpleNamespace(id=2, pos=0, text="dispatch: earlier")]
    gripe_dispatch._append_comment(
        store, 1, "dispatch: duplicate", once_prefix="dispatch:"
    )
    core.lock.assert_called_once_with([1], wait=True)
    core.put.assert_not_called()
    assert core.find.call_args.kwargs["retired"] is True


def test_core_gripe_report_hides_comments_by_their_old_number() -> None:
    # The copy kept an unpositioned chunk's ord as the piece position.
    row = SimpleNamespace(
        id=1, text="body", data={"hidden_comments": [2, True]}, state={}
    )
    pieces = [
        SimpleNamespace(id=2, pos=1, text="visible"),
        SimpleNamespace(id=3, pos=2, text="hidden"),
    ]
    core = Mock(get=lambda ids, **kwargs: [row], find=lambda **kwargs: pieces)
    assert templates._core_gripe_texts(core, 1) == ["body", "visible"]
    # Booleans are not old comment numbers.
    row.data["hidden_comments"] = [True]
    assert templates._core_gripe_texts(core, 1) == ["body", "visible", "hidden"]


def test_core_minter_refuses_null_stamps_before_writing() -> None:
    core = Mock()
    m = templates._Minter(cast(Store, object()), object(), None)
    m.content = core
    with pytest.raises(BadInput, match="null metadata stamps.*not on core yet"):
        m.stamp(1, {"scope": None})
    with pytest.raises(BadInput, match="null metadata stamps.*not on core yet"):
        m.node("root", "root", {"auto_close": True, "pipeline": None})
    core.edit.assert_not_called()
    core.state.assert_not_called()
    core.put.assert_not_called()


def test_core_quest_logbook_refuses_before_writing() -> None:
    core = Mock(
        get=lambda ids, **kwargs: [SimpleNamespace(id=1, type="quest", parent=None)],
        links=lambda *args, **kwargs: [],
    )
    with pytest.raises(BadInput, match="quest-linked.*not on core yet"):
        templates._check_core_logbook(core, 1)
    core.put.assert_not_called()

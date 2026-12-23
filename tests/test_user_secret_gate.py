"""``user_secret:<handle>`` is read-gated in the store; ``user:<handle>`` is not (gr556002)."""

from __future__ import annotations

import logging

import pytest

from precis.store import Store, Tag
from precis.store._secret_scope import ADMIN_ENV, viewer_handle
from precis.store.revision_context import revision_context
from precis.store.types import ChunkInsert


@pytest.fixture
def refs(store: Store) -> dict[str, int]:
    out = {
        "secret": store.insert_ref(kind="memory", slug=None, title="alice diary").id,
        "shown": store.insert_ref(kind="memory", slug=None, title="alice display").id,
        "plain": store.insert_ref(kind="memory", slug=None, title="plain note").id,
    }
    for rid in out.values():
        store.chunks.insert_chunks(
            rid, [ChunkInsert(ord=0, text="alice quokka diary entry")]
        )
    store.add_tag(out["secret"], Tag.open("user_secret:alice"))
    store.add_tag(out["shown"], Tag.open("user:alice"))
    store.add_link(
        src_ref_id=out["secret"], dst_ref_id=out["plain"], relation="related-to"
    )
    store.add_link(
        src_ref_id=out["shown"], dst_ref_id=out["plain"], relation="related-to"
    )
    return out


def _get(store: Store, ref_id: int) -> object:
    return store.get_ref(kind="memory", id=ref_id)


def test_owner_reads_secret(store: Store, refs: dict[str, int]) -> None:
    with revision_context(actor="user:alice"):
        assert viewer_handle() == "alice"
        assert _get(store, refs["secret"]) is not None


@pytest.mark.parametrize("actor", [None, "user:bob", "agent"])
def test_stranger_cannot_read_secret(
    store: Store, refs: dict[str, int], actor: str | None
) -> None:
    with revision_context(actor=actor):
        assert _get(store, refs["secret"]) is None
        assert store.fetch_refs_by_ids([refs["secret"], refs["plain"]]).keys() == {
            refs["plain"]
        }
        assert _get(store, refs["shown"]) is not None  # display tag gates nothing
        found = store.chunks.search_chunks_lexical(q="quokka")
        assert {r.id for _c, r, _s in found} == {refs["shown"], refs["plain"]}
        titled = store.search_refs_lexical(q="alice")
        assert refs["secret"] not in {t[0].id for t in titled}
        assert refs["secret"] not in {r.id for r in store.list_refs(kind="memory")}
        assert store.count_refs(kind="memory") == 2
        links = store.links_for(refs["plain"])
        assert [lk.src_ref_id for lk in links] == [refs["shown"]]
        assert store.count_links_for_refs([refs["plain"]]) == {refs["plain"]: 1}
        nbh = store.neighbourhood("memory", refs["plain"])
        assert {n["id"] for n in nbh["nodes"]} == {refs["shown"]}


def test_admin_reads_past_gate_and_is_logged(
    store: Store,
    refs: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(ADMIN_ENV, "reto")
    with caplog.at_level(logging.WARNING, logger="precis.secret_scope"):
        with revision_context(actor="user:reto"):
            assert _get(store, refs["secret"]) is not None
    assert any("admin read" in r.getMessage() for r in caplog.records)


def test_hostile_handle_is_not_a_viewer() -> None:
    with revision_context(actor="user:x' OR '1'='1"):
        assert viewer_handle() is None


def test_secondary_read_paths_are_fenced(store: Store, refs: dict[str, int]) -> None:
    """The folder picker and metadata probes honour the fence."""
    sid = refs["secret"]
    store.add_tag(sid, Tag.open("zz-probe"))
    folder = store.insert_ref(kind="folder", slug=None, title="alice folder").id
    store.add_tag(folder, Tag.open("user_secret:alice"))
    with revision_context(actor="user:bob"):
        assert folder not in {f[0] for f in store.list_folders()}
        assert store.find_first_meta_for_open_tag(kind="memory", tag="zz-probe") is None
    with revision_context(actor="user:alice"):
        assert folder in {f[0] for f in store.list_folders()}
        assert (
            store.find_first_meta_for_open_tag(kind="memory", tag="zz-probe")
            is not None
        )


def test_board_helpers_fence_secret_refs(store: Store, refs: dict[str, int]) -> None:
    """``open_blocked_by`` / ``_live_claims`` don't name or flag a secret ref."""
    from datetime import UTC, datetime, timedelta

    from precis.store._secret_scope import secret_fence
    from precis.todo.blocked import open_blocked_by
    from precis.todorows.tags import live_claims_of

    def _live_claims(store: Store, ref_ids: list[int]) -> set[int]:
        fence = secret_fence("r", path="work_view")
        with store.pool.connection() as conn:
            rows = live_claims_of(conn, fence_sql=fence, ref_ids=ref_ids)
        return {int(row[0]) for row in rows}

    todo = store.insert_ref(kind="todo", slug=None, title="visible todo").id
    store.add_link(src_ref_id=todo, dst_ref_id=refs["secret"], relation="blocked-by")
    store.add_tag(
        refs["secret"],
        Tag.open("claimed-by:lane-test"),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    with revision_context(actor="user:bob"):
        # The link row is fenced out entirely: the secret target reads as
        # absent, so the visible todo shows as unblocked rather than naming it.
        assert open_blocked_by(store, [todo]) == {}
        assert _live_claims(store, [refs["secret"], todo]) == set()
    with revision_context(actor="user:alice"):
        assert open_blocked_by(store, [todo]) == {todo: (("memory", refs["secret"]),)}
        assert _live_claims(store, [refs["secret"], todo]) == {refs["secret"]}


def test_tag_discovery_counts_only_visible_attachments(
    store: Store, refs: dict[str, int]
) -> None:
    common = Tag.open("private-probe:shared")
    hidden_only = Tag.open("private-probe:hidden")
    store.add_tag(refs["plain"], common)
    baseline = store.tag_metadata(namespace="OPEN", value=common.value)
    assert baseline is not None
    store.add_tag(refs["secret"], common)
    store.add_tag(refs["secret"], common, pos=0)
    store.add_tag(refs["secret"], hidden_only)
    with revision_context(actor="user:alice"):
        assert ("OPEN", common.value, 3) in store.list_all_tags()
        assert ("OPEN", common.value, 2) in store.list_all_tags(kind="memory")
    with revision_context(actor="user:bob"):
        assert store.tag_metadata(namespace="OPEN", value=common.value) == baseline
        assert store.tag_metadata(namespace="OPEN", value=hidden_only.value) is None
        for rows in (
            store.list_all_tags(),
            store.list_all_tags(kind="memory"),
            store.search_tags_lexical(q="private-probe"),
            store.suggest_tags("private-probe"),
        ):
            assert ("OPEN", common.value, 1) in rows
            assert hidden_only.value not in {value for _, value, _ in rows}

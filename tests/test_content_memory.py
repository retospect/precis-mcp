"""Memory's opt-in handler on the real Content fixture, with SQL kept in helpers."""

from __future__ import annotations

import inspect
import json
from contextlib import nullcontext
from importlib.metadata import version
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis.content.handler import ConnectionSource
from precis.content.kinds.memory import MemoryHandler
from precis.errors import BadInput, Conflict, Gone, NotFound, Upstream
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    attention_reads,
    check_core_kind,
    data_counts,
    seed_presentation,
)


@pytest.fixture
def handler(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> MemoryHandler:
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    return MemoryHandler(cast(ConnectionSource, pool), actor=ACTOR)


def test_memory_declares_only_the_existing_writable_data_keys() -> None:
    assert MemoryHandler.data_keys == {
        "hook",
        "type",
        "expires",
        "order",
        "rule",
        "warrant",
        "evidence",
    }
    assert not {"get", "put", "edit", "eye"} & MemoryHandler.__dict__.keys()
    # Each writable key carries its own help text; none lives in a shared file.
    assert MemoryHandler.data_docs.keys() == MemoryHandler.data_keys
    assert all("e.g." in text for text in MemoryHandler.data_docs.values())


@pytest.mark.db
def test_memory_is_a_core_kind(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    check_core_kind("memory", store, content_db)


def test_a_refused_data_key_names_the_key() -> None:
    handler = MemoryHandler(Mock(), actor=ACTOR)
    with pytest.raises(BadInput, match="private_note"):
        handler.put(text="body", meta={"private_note": "refuse"})


@pytest.mark.parametrize("id", [1, "me1", None])
def test_memory_keeps_refusing_comment_put_and_open_listing(id: Any) -> None:
    pool = Mock()
    handler = MemoryHandler(pool, actor=ACTOR)
    with pytest.raises(BadInput, match="id not available for this kind yet"):
        handler.put(id=id, text="body")
    with pytest.raises(BadInput, match="id not available for this kind yet"):
        handler.get(id="/open")
    pool.connection.assert_not_called()


@pytest.mark.db
@pytest.mark.parametrize(
    ("hook", "suffix"), [(0, " — 0"), (False, " — False"), (None, ""), ("", "")]
)
def test_index_keeps_false_and_zero_hooks(
    handler: MemoryHandler, content: Content, hook: Any, suffix: str
) -> None:
    """The index shows explicit JSON values and omits empty hooks."""
    created = handler.put(text="Entry", title="Entry", meta={"hook": hook})
    assert created.ref_id is not None
    record = content.get(created.ref_id)[0]
    assert handler.render_listing(record) == (
        f"- Entry ({record.handle}) [SPACE:research]{suffix}"
    )


@pytest.mark.db
def test_put_then_get_preserves_exact_text_and_the_given_title(
    handler: MemoryHandler, content: Content
) -> None:
    text = "\n  # Body title\n\nExact trailing whitespace  \n"
    created = handler.put(text=text, title="Given title", meta={"hook": "index"})
    assert created.ref_id is not None
    record = content.get(created.ref_id)[0]
    assert record.text == text
    assert record.title == "Given title"
    assert record.handle in created.body
    assert handler.get(id=record.id, view="full").body.endswith(text)
    assert "Given title" in handler.get(id=record.id).body


@pytest.mark.db
def test_put_derives_the_title_and_a_callers_space_replaces_the_default(
    handler: MemoryHandler, content: Content
) -> None:
    first = handler.put(text="\n  First nonempty line \nbody")
    second = handler.put(text="Second", tags=["SPACE:repo-dev"])
    assert first.ref_id is not None and second.ref_id is not None
    assert content.get(first.ref_id)[0].title == "First nonempty line"
    assert content.get(first.ref_id)[0].tags == ["SPACE:research"]
    assert content.get(second.ref_id)[0].tags == ["SPACE:repo-dev"]


@pytest.mark.db
def test_put_and_its_link_store_together_and_a_failed_link_rolls_back_every_row(
    handler: MemoryHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    target = content.put("memory", text="Target")
    created = handler.put(text="Linked", link=target.handle, rel="cites")
    assert created.ref_id is not None
    assert content.links(created.ref_id, types="cites")[0].dst == target.id
    before = data_counts(content_db)
    with pytest.raises(BadInput):
        handler.put(
            text="Must roll back",
            tags=["new-tag"],
            link=target.handle,
            rel="unknown-relation",
        )
    assert data_counts(content_db) == before
    with pytest.raises(NotFound, match="link"):
        handler.put(text="Absent target", link="me999999999")
    assert data_counts(content_db) == before


@pytest.mark.db
def test_get_by_number_and_coded_handle_agree_and_batch_keeps_absences_in_order(
    handler: MemoryHandler, content: Content
) -> None:
    first = content.put("memory", title="First", text="First body")
    second = content.put("memory", title="Second", text="Second body")
    assert handler.get(id=first.id) == handler.get(id=first.handle)
    batch = handler.get(id=[second.handle, "me999999999", first.id, second.id])
    assert (
        batch.body.index("Second body")
        < batch.body.index("[NotFound]")
        < batch.body.index("First body")
    )
    assert batch.result_ids == [second.id, first.id]
    assert batch.body.count("Second body") == 1


@pytest.mark.db
def test_absent_retired_and_replaced_records_answer_distinctly(
    handler: MemoryHandler, content: Content
) -> None:
    retired = content.put("memory", text="Retired body")
    replaced = content.put("memory", text="Old body")
    successor = content.put("memory", text="Successor body")
    content.retire(retired.id)
    content.retire(replaced.id, replaced_by=successor.id)
    with pytest.raises(NotFound, match="absent"):
        handler.get(id="me999999999")
    with pytest.raises(Gone, match="retired"):
        handler.get(id=retired.handle)
    result = handler.get(id=replaced.handle)
    assert f"replaced by {successor.handle}" in result.body
    assert "Successor body" in result.body


@pytest.mark.db
def test_each_view_uses_its_level_and_meta_exposes_the_content_hash(
    handler: MemoryHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    row = content.put(
        "memory", title="Title", text="The complete body", data={"hook": "index"}
    )
    seed_presentation(
        content_db, row, summary="Stored summary", keywords=["alpha", "beta"]
    )
    summary = handler.get(id=row.id, view="summary").body
    keywords = handler.get(id=row.id, view="keywords").body
    assert (
        "Title" in summary
        and "Stored summary" in summary
        and "complete body" not in summary
    )
    assert (
        "Title" in keywords
        and "alpha, beta" in keywords
        and "Stored summary" not in keywords
    )
    meta = json.loads(handler.get(id=row.id, view="meta").body)[0]
    assert meta["hash"] == row.hash.hex()
    assert meta["data"] == {"hook": "index"}
    assert meta["owner"] is None and meta["tags"] == []
    assert meta["created_at"].endswith("+00:00")
    assert "text" not in meta
    content.edit(row.id, text="Updated complete body")
    assert "edit" in handler.get(id=row.id, view="history").body


@pytest.mark.db
def test_summary_without_derived_data_uses_the_package_excerpt(
    handler: MemoryHandler, content: Content
) -> None:
    row = content.put("memory", title="Excerpt title", text="Short fallback body")
    assert "Short fallback body" in handler.get(id=row.id, view="summary").body


@pytest.mark.db
def test_fisheye_uses_distance_hooks_groups_by_via_and_counts_omitted_neighbours(
    handler: MemoryHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    focus = content.put("memory", title="Focus", text="Focus full body")
    near = content.put("memory", title="Near", text="Near full body")
    far = content.put("memory", title="Far", text="Far full body")
    extra = content.put("memory", title="Extra", text="Extra full body")
    seed_presentation(content_db, near, summary="Near summary", keywords=["near-term"])
    seed_presentation(content_db, far, summary="Far summary", keywords=["far-term"])
    content.link(focus.id, "cites", near.id)
    content.link(near.id, "cites", far.id)
    content.link(focus.id, "supports", extra.id)
    # The walk itself, two steps asked for explicitly.
    result = handler.get(id=focus.id, view="fisheye", depth=2).body
    assert "Focus full body" in result
    assert "Near full body" in result and "Near summary" not in result
    assert (
        "far-term" in result
        and "Far summary" not in result
        and "Far full body" not in result
    )
    assert "via cites" in result and "via supports" in result
    assert "Omitted: 0" in result
    # A walk that filled its limit may count records the gate hides: no number.
    cut = handler.get(id=focus.id, view="fisheye", depth=2, limit=1).body
    assert "Omitted: not counted" in cut and "Omitted: 2" not in cut, cut
    assert handler.eye(id=focus.id, depth=2) == handler.get(
        id=focus.id, view="fisheye", depth=2
    )
    # The default is one step (gr8887968): no step-2 row.
    default = handler.get(id=focus.id, view="fisheye").body
    assert "Near full body" in default and "far-term" not in default
    assert "Step 2" not in default
    assert default == handler.get(id=focus.id, view="fisheye", depth=1).body
    assert handler.eye(id=focus.id) == handler.get(id=focus.id, view="fisheye")


@pytest.mark.db
def test_links_reads_both_directions(handler: MemoryHandler, content: Content) -> None:
    first = content.put("memory", title="First", text="First")
    second = content.put("memory", title="Second", text="Second")
    content.link(first.id, "cites", second.id)
    citing = handler.get(id=first.id, view="links").body
    cited = handler.get(id=second.id, view="links").body
    assert citing == f"{first.handle} cites {second.handle} — Second"
    assert cited == f"{second.handle} cited-by {first.handle} — First"


@pytest.mark.db
def test_reads_mark_attention_unless_the_caller_opts_out(
    handler: MemoryHandler, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    row = content.put("memory", text="Body")
    handler.get(id=row.id)
    assert attention_reads(content_db, row.id) == 1
    handler.get(id=row.id, mark=None)
    assert attention_reads(content_db, row.id) == 1


@pytest.mark.db
def test_edit_replaces_text_retitles_and_merges_only_permitted_data(
    handler: MemoryHandler, content: Content
) -> None:
    row = content.put(
        "memory",
        title="Given title",
        text="Old body",
        data={"hook": "old", "copied": "preserve"},
    )
    handler.edit(
        id=row.handle,
        text="New body",
        title="New title",
        meta={"hook": "new"},
        rule="claim",
    )
    changed = content.get(row.id)[0]
    assert (changed.title, changed.text) == ("New title", "New body")
    assert changed.data == {"hook": "new", "copied": "preserve", "rule": "claim"}
    with pytest.raises(BadInput, match="copied"):
        handler.edit(id=row.id, text="Refused body", data={"copied": "no"})
    assert content.get(row.id)[0].text == "New body"


@pytest.mark.db
def test_edit_keeps_a_derived_title_tracking_the_first_line(
    handler: MemoryHandler, content: Content
) -> None:
    created = handler.put(text="Old first line\nbody")
    assert created.ref_id is not None
    handler.edit(id=created.ref_id, text="New first line\nbody")
    assert content.get(created.ref_id)[0].title == "New first line"


@pytest.mark.db
def test_anchored_edits_accept_both_spellings_and_refuse_zero_or_two_matches(
    handler: MemoryHandler, content: Content
) -> None:
    row = content.put("memory", title="Title", text="one target end")
    handler.edit(id=row.id, old="target", new="replacement")
    assert content.get(row.id)[0].text == "one replacement end"
    handler.edit(
        id=row.id, mode="find-replace", find="replacement", text="target target"
    )
    for old in ("absent", "target"):
        with pytest.raises(BadInput, match="exactly once"):
            handler.edit(id=row.id, old=old, new="change", title="Must not land")
    assert content.get(row.id)[0].title == "Title"
    assert content.get(row.id)[0].text == "one target target end"


@pytest.mark.db
def test_a_stale_expect_refuses_and_changes_nothing(
    handler: MemoryHandler, content: Content
) -> None:
    row = content.put("memory", title="Title", text="Original")
    read_hash = json.loads(handler.get(id=row.id, view="meta").body)[0]["hash"]
    content.edit(row.id, text="Concurrent body")
    with pytest.raises(Conflict, match="expect is stale"):
        handler.edit(
            id=row.id, text="Stale overwrite", title="Stale title", expect=read_hash
        )
    with pytest.raises(Conflict, match="expect is stale"):
        handler.edit(id=row.id, old="Original", new="Stale splice", expect=read_hash)
    current = content.get(row.id)[0]
    assert (current.title, current.text) == ("Title", "Concurrent body")
    handler.edit(id=row.id, title="Fresh title", expect=current.hash.hex())
    assert content.get(row.id)[0].title == "Fresh title"


@pytest.mark.db
def test_a_failed_embedder_leaves_no_record(
    handler: MemoryHandler,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if version("mcp-dispatch-pg") in ("0.1.0a1", "0.1.0a2"):
        pytest.xfail("package embeds at write time from 0.1.0a3")

    class BrokenEmbedder:
        name = "content-test-8"

        def __call__(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("embedder failed")

    monkeypatch.setattr(
        api,
        "bind",
        lambda connection, **kw: Content(
            connection, actor=ACTOR, embed=BrokenEmbedder()
        ),
    )
    before = data_counts(content_db)
    with pytest.raises(Upstream):
        handler.put(text="Must roll back")
    assert data_counts(content_db) == before


def test_the_new_handler_is_not_registered_with_runtime_dispatch() -> None:
    from precis.runtime import factory

    source = inspect.getsource(factory)
    assert "precis.content.kinds" not in source
    assert "precis.content.memory" not in source

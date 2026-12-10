"""Opt-in Content handlers through the runtime and MCP tool dispatcher."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
import precis.dispatch as registry
from precis.config import PrecisConfig
from precis.content.handler import ConnectionSource
from precis.content.kinds.memory import MemoryHandler
from precis.default_tags import parse
from precis.dispatch import Hub, _try, boot
from precis.errors import BadInput
from precis.handlers.memory import MemoryHandler as OldMemoryHandler
from precis.handlers.paper import PaperHandler
from precis.handlers.todo import TodoHandler
from precis.protocol import Handler, KindSpec, Response
from precis.runtime import PrecisRuntime
from precis.store import ChunkInsert, Store, Tag
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, attention_reads, seed_presentation
from precis.utils import search_trace
from precis.utils.search_merge import merge_and_render


@pytest.fixture
def runtime(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[PrecisRuntime]:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    monkeypatch.setenv("PRECIS_DEFAULT_TAGS", "project:runtime")
    # Borrow the fixture's transaction; keep the real bind and Content path.
    monkeypatch.setattr(
        store, "pool", SimpleNamespace(connection=lambda: nullcontext(content_db))
    )
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    hub = Hub(store=store)
    assert isinstance(_try(OldMemoryHandler, hub=hub), MemoryHandler)
    rt = PrecisRuntime(
        config=PrecisConfig(),
        hub=hub,
        default_tags_resolved=parse("project:runtime"),
    )
    # These methods would resolve or mutate the wrong layout, even on a miss.
    forbidden = Mock(side_effect=AssertionError("legacy ref path used"))
    for name in ("resolve_handle", "get_ref", "fetch_refs_by_ids", "kind_for_slug"):
        monkeypatch.setattr(store, name, forbidden)
    for name in ("_bump_ref_read", "_stamp_recalled", "_append_trust_line"):
        monkeypatch.setattr(rt, name, forbidden)
    with revision_context(actor=ACTOR):
        yield rt
    forbidden.assert_not_called()
    # The store fixture closes its pool after this one: give the real one back.
    monkeypatch.undo()


def call(runtime: PrecisRuntime, verb: str, **arguments: Any) -> str:
    """Use the MCP dispatcher entry and insist its error flag stays clear."""
    body, failed = runtime.dispatch_with_status(verb, {"kind": "memory", **arguments})
    assert not failed, body
    return body


def allow_old_records(
    runtime: PrecisRuntime, monkeypatch: pytest.MonkeyPatch, core_ids: set[int]
) -> None:
    """Permit legacy siblings, while forbidding their lookups of core results."""
    core_handles = {f"me{ident}" for ident in core_ids}

    def contains_core(value: Any) -> bool:
        if isinstance(value, dict):
            return any(contains_core(v) for v in value.values())
        if isinstance(value, (list, tuple, set)):
            return any(contains_core(v) for v in value)
        return (
            value in core_ids | core_handles if isinstance(value, int | str) else False
        )

    def guarded(owner: Any, name: str) -> Any:
        original = getattr(type(owner), name).__get__(owner)

        def invoke(*args: Any, **kwargs: Any) -> Any:
            assert not contains_core(args) and not contains_core(kwargs), name
            assert kwargs.get("kind") != "memory", name
            return original(*args, **kwargs)

        return invoke

    for name in (
        "resolve_handle",
        "get_ref",
        "fetch_refs_by_ids",
        "kind_for_slug",
        "tags_for",
        "link_rel_summary_for_refs",
    ):
        monkeypatch.setattr(runtime.store, name, guarded(runtime.store, name))
    for name in ("_bump_ref_read", "_stamp_recalled", "_append_trust_line"):
        monkeypatch.setattr(runtime, name, guarded(runtime, name))


@pytest.mark.db
def test_cross_kind_search_merges_core_and_old_hits(
    runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = content.put(
        "memory",
        title="Saffron memory",
        text="saffron knowledge",
        tags=["topic:runtime"],
    )
    second = content.put(
        "memory",
        title="Saffron neighbour",
        text="saffron notes",
        tags=["topic:runtime"],
    )
    content.link(first.id, "cites", second.id)
    seed_presentation(
        content_db, first, summary="Saffron summary", keywords=["saffron"]
    )
    paper = runtime.live_store.insert_ref(
        kind="paper", slug="saffron-paper", title="Saffron paper", conn=content_db
    )
    runtime.live_store.chunks.insert_chunks(
        paper.id, [ChunkInsert(ord=0, text="saffron knowledge")], conn=content_db
    )
    runtime.live_store.add_tag(paper.id, Tag.parse("topic:runtime"), conn=content_db)
    allow_old_records(runtime, monkeypatch, {first.id, second.id})
    assert _try(PaperHandler, hub=runtime.hub) is not None
    monkeypatch.setenv("PRECIS_SEARCH_TRACES", "1")
    traced_handles: set[str] = set()

    def trace_results(
        _store: Store, _args: dict[str, Any], trace: search_trace.SearchTrace
    ) -> None:
        candidates, _total = trace.snapshot()
        traced_handles.update(candidate["handle"] for candidate in candidates)

    monkeypatch.setattr("precis.runtime.dispatch.write_search_trace", trace_results)

    # The fixture lends one uncommitted connection, so run real handler legs
    # serially; production's worker scheduling is covered by the fan-out tests.
    def fan_out(
        kinds: list[str], arguments: dict[str, Any], *_args: Any, **_kw: Any
    ) -> dict[str, Any]:
        return {
            kind: runtime.hub.sibling(kind).search_hits(**arguments) for kind in kinds
        }

    monkeypatch.setattr(runtime, "_cross_kind_fan_out", fan_out)
    for kind in (None, "paper,memory", ["paper", "memory"]):
        body, failed = runtime.dispatch_with_status(
            "search",
            {
                "kind": kind,
                "q": "saffron",
                "mode": "lexical",
                "tags": ["topic:runtime"],
            },
        )
        assert not failed, body
        assert first.handle in body and "Saffron paper" in body
        assert "Saffron summary" in body and "cites" in body
        assert first.handle in traced_handles
    pin = runtime._handle_query_hit(first.handle)
    assert pin is not None and pin.pinned and pin.ref_id == first.id
    body, failed = runtime.dispatch_with_status("search", {"tags": ["topic:runtime"]})
    assert not failed and first.handle in body and "Saffron paper" in body


@pytest.mark.db
def test_bare_numbers_route_each_core_verb_without_legacy_reads(
    runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = content.put("memory", title="Bare number", text="Original body")
    target = content.put("memory", text="Target")
    handler = runtime.hub.sibling("memory")
    peek = Mock(wraps=handler.record_type)
    monkeypatch.setattr(handler, "record_type", peek)
    operations = (
        ("get", {"id": row.id}),
        ("edit", {"id": row.id, "text": "Changed body"}),
        ("tag", {"id": str(row.id), "add": ["topic:bare"]}),
        ("link", {"id": row.id, "relation": "cites", "target": target.handle}),
        ("delete", {"id": row.id}),
    )
    for verb, arguments in operations:
        before = attention_reads(content_db, row.id)
        peek.reset_mock()
        body, failed = runtime.dispatch_with_status(verb, arguments)
        assert not failed, body
        peek.assert_called_once_with(arguments["id"])
        after = attention_reads(content_db, row.id)
        assert after == before + (1 if verb == "get" else 0)
        if verb == "link":
            # Read before the delete: a retired record's links are not listed.
            assert content.links(row.id, types="cites")[0].dst == target.id
    current = content.get(row.id, mark=None)[0]
    assert current.text == "Changed body" and "topic:bare" in current.tags
    assert current.retired_at is not None


@pytest.mark.db
def test_mixed_get_keeps_caller_order_through_the_existing_splitter(
    runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = content.put("memory", title="First core", text="First body")
    last = content.put("memory", title="Last core", text="Last body")
    paper = runtime.live_store.insert_ref(
        kind="paper", slug="mixed-paper", title="Middle paper", conn=content_db
    )
    runtime.live_store.chunks.insert_chunks(
        paper.id, [ChunkInsert(ord=0, text="Middle body")], conn=content_db
    )
    allow_old_records(runtime, monkeypatch, {first.id, last.id})
    assert _try(PaperHandler, hub=runtime.hub) is not None
    body, failed = runtime.dispatch_with_status(
        "get", {"id": [last.handle, f"pa{paper.id}", first.handle], "view": "full"}
    )
    assert not failed, body
    assert (
        body.index("Last body") < body.index("Middle body") < body.index("First body")
    )


@pytest.mark.db
def test_cross_layout_links_name_the_unmoved_kind_and_write_neither_layout(
    runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = content.put("memory", text="Core memory")
    todo = runtime.live_store.insert_ref(
        kind="todo", slug=None, title="Old todo", conn=content_db
    )
    allow_old_records(runtime, monkeypatch, {row.id})
    assert _try(TodoHandler, hub=runtime.hub) is not None
    old_links = runtime.live_store.links_for(todo.id)
    for arguments in (
        {"id": row.handle, "relation": "cites", "target": f"td{todo.id}"},
        {"kind": "todo", "id": str(todo.id), "rel": "cites", "target": row.handle},
    ):
        body, failed = runtime.dispatch_with_status("link", arguments)
        assert failed and "todo" in body and "has not moved" in body, body
    assert content.links(row.id) == []
    assert runtime.live_store.links_for(todo.id) == old_links


@pytest.mark.db
def test_core_counts_and_inventory_never_report_old_memory_rows(
    runtime: PrecisRuntime, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    content.put("memory", text="First")
    content.put("memory", text="Second")
    runtime.live_store.insert_ref(
        kind="memory", slug=None, title="Stale old memory", conn=content_db
    )
    assert call(runtime, "search", count=True) == "2"
    assert runtime._dispatch_generic_count("memory", {"view": "count"}).body == "2"
    inventories = (
        runtime._meta_view("memory", {}),
        runtime._tags_view("memory", {}, {}),
        runtime._flow_view("memory", {}, {}),
    )
    assert all(
        "memory omitted" in response.body and "Content" in response.body
        for response in inventories
    )


def test_empty_switch_cross_kind_search_never_calls_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    forbidden = Mock(side_effect=AssertionError("content handler called"))
    monkeypatch.setattr(MemoryHandler, "search_hits", forbidden)
    hub = Hub()

    class OldKind(Handler):
        spec = KindSpec(
            kind="memory",
            title="Old",
            description="Old",
            supports_search=True,
            supports_search_hits=True,
        )

        def search_hits(self, **kw: Any) -> list:
            return []

    OldKind()._register_with(hub)

    class OtherOldKind(OldKind):
        spec = KindSpec(
            kind="todo",
            title="Other old",
            description="Other old",
            supports_search=True,
            supports_search_hits=True,
        )

    OtherOldKind()._register_with(hub)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    body, failed = rt.dispatch_with_status(
        "search", {"q": "saffron", "mode": "lexical"}
    )
    assert not failed, body
    forbidden.assert_not_called()


@pytest.mark.parametrize("verb", ["get", "edit", "tag", "link", "delete"])
def test_bare_core_probe_is_one_unmarked_read_before_the_handler(
    monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    hub = Hub()
    handler = MemoryHandler(Mock(), actor=ACTOR)
    handler._register_with(hub)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    content = Mock(spec=Content)
    content.get.return_value = [SimpleNamespace(type="memory")]
    monkeypatch.setattr(handler, "_request", lambda: nullcontext(content))
    operation = Mock(return_value=Response(body="Core result"))
    monkeypatch.setattr(handler, verb, operation)
    forbidden = Mock(side_effect=AssertionError("legacy routing used"))
    monkeypatch.setattr(rt, "_dispatch_inner_core", forbidden)
    body, failed = rt.dispatch_with_status(verb, {"id": 4711})
    assert not failed and body == "Core result"
    content.get.assert_called_once_with(4711, view="keywords", follow=False, mark=None)
    operation.assert_called_once_with(id=4711)
    forbidden.assert_not_called()


@pytest.mark.parametrize("found", [[], [SimpleNamespace(type="tag")]])
def test_bare_probe_falls_back_when_core_does_not_own_the_type(
    monkeypatch: pytest.MonkeyPatch, found: list[Any]
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    hub = Hub()
    handler = MemoryHandler(Mock(), actor=ACTOR)
    handler._register_with(hub)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    content = Mock(spec=Content)
    content.get.return_value = found
    monkeypatch.setattr(handler, "_request", lambda: nullcontext(content))
    fallback = Mock(return_value=("Legacy result", False))
    monkeypatch.setattr(rt, "_dispatch_status", fallback)
    assert rt.dispatch_with_status("get", {"id": 4711}) == ("Legacy result", False)
    assert fallback.call_args.args[1] == {"id": 4711}
    content.get.assert_called_once_with(4711, view="keywords", follow=False, mark=None)


@pytest.mark.parametrize("verb", ["get", "edit", "tag", "link", "delete"])
def test_generic_tools_resolve_bare_numbers_before_removing_wrapper_defaults(
    monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    from precis.tools import core

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    hub = Hub()
    handler = MemoryHandler(Mock(), actor=ACTOR)
    handler._register_with(hub)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    content = Mock(spec=Content)
    content.get.return_value = [SimpleNamespace(type="memory")]
    monkeypatch.setattr(handler, "_request", lambda: nullcontext(content))
    operation = Mock(return_value=Response(body="Core result"))
    monkeypatch.setattr(handler, verb, operation)
    monkeypatch.setattr(core, "_get_runtime", lambda: rt)
    assert getattr(core, verb)(id=4711) == "Core result"
    content.get.assert_called_once_with(4711, view="keywords", follow=False, mark=None)
    operation.assert_called_once_with(id=4711)


def test_generic_tool_bare_id_miss_probes_content_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.tools import core

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    hub = Hub()
    handler = MemoryHandler(Mock(), actor=ACTOR)
    handler._register_with(hub)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    content = Mock(spec=Content)
    content.get.return_value = []
    monkeypatch.setattr(handler, "_request", lambda: nullcontext(content))
    monkeypatch.setattr(
        rt, "_dispatch_status", Mock(return_value=("Legacy result", False))
    )
    monkeypatch.setattr(core, "_get_runtime", lambda: rt)
    assert core.get(id=4711) == "Legacy result"
    content.get.assert_called_once_with(4711, view="keywords", follow=False, mark=None)


@pytest.mark.parametrize(
    "mode,by", [("lexical", "words"), ("semantic", "meaning"), ("hybrid", "both")]
)
def test_fan_out_adapter_keeps_filters_projections_and_public_strictness(
    monkeypatch: pytest.MonkeyPatch, mode: str, by: str
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    handler = MemoryHandler(Mock(), actor=ACTOR)
    content = Mock(spec=Content)
    content._embed = Mock()
    content.find.return_value = [
        SimpleNamespace(
            id=ident,
            # The listing's rows are judged by the gate as memory records.
            type="memory",
            handle=f"me{ident}",
            title="Saffron",
            data={},
            summary="Saffron synopsis",
            snippet=None,
            rank=0.5,
            tags=["topic:runtime"],
            keywords=["saffron"],
        )
        for ident in (4711, 4712, 4713)
    ]
    content.links.side_effect = lambda ids, incoming: (
        [] if incoming else [SimpleNamespace(src=4712, type="cites")]
    )
    monkeypatch.setattr(handler, "_request", lambda: nullcontext(content))
    hits = handler.search_hits(
        q="saffron",
        mode=mode,
        page_size=2,
        tags=["topic:runtime"],
        include_ref_ids={4711, 4712, 4713},
        exclude_ref_ids={4711},
        query_vec=[0.1],
        exclude=["runtime-only"],
    )
    assert [hit.ref_id for hit in hits] == [4712, 4713]
    arguments = content.find.call_args.kwargs
    assert arguments["limit"] == 3 and arguments["among"] == [4711, 4712, 4713]
    assert arguments["by"] == by and arguments["tags"] == ["topic:runtime"]
    assert "query_vec" not in arguments and "exclude" not in arguments
    assert hits[0].record_tags == ("topic:runtime",)
    assert hits[0].link_counts == {("out", "cites"): 1}
    response = merge_and_render([hits], page_size=2, output_shape="toon", mode="rrf")
    assert "Saffron synopsis" in response.body and "cites" in response.body
    with pytest.raises(BadInput, match="page_size"):
        handler.search(q="saffron", page_size=2)


@pytest.mark.db
def test_search_hits_excludes_ids_and_fills_the_page(
    runtime: PrecisRuntime, content: Content
) -> None:
    rows = [content.put("memory", title="Saffron", text="saffron") for _ in range(4)]
    handler = runtime.hub.sibling("memory")
    first = handler.search_hits(q="saffron", page_size=1, mode="lexical")[0]
    hits = handler.search_hits(
        q="saffron",
        page_size=2,
        mode="lexical",
        include_ref_ids={row.id for row in rows},
        exclude_ref_ids={first.ref_id},
        query_vec=[0.1],
        exclude=["runtime-only"],
    )
    assert len(hits) == 2 and first.ref_id not in {hit.ref_id for hit in hits}
    # A name outside the fan-out's declared set is refused, not dropped.
    with pytest.raises(BadInput, match="unrelated_runtime_flag"):
        handler.search_hits(q="saffron", unrelated_runtime_flag=True)
    assert handler.search_hits(q="saffron", include_ref_ids=set(), mode="lexical") == []


@pytest.mark.db
def test_put_returns_a_handle_and_preserves_title_tags_data_and_initial_link(
    runtime: PrecisRuntime, content: Content
) -> None:
    parent = content.put("memory", title="Parent", text="Parent body")
    receipt = call(
        runtime,
        "put",
        text="Exact body\n",
        title="Given title",
        tags=["topic:runtime"],
        hook="Flat writable field",
        link=parent.handle,
        rel="part-of",
    )
    handle = receipt.split()[1]
    assert handle.startswith("me") and handle[2:].isdigit()
    row = content.get(handle, mark=None)[0]
    assert row.text == "Exact body\n" and row.title == "Given title"
    assert row.created_by == ACTOR
    assert set(row.tags) == {"SPACE:research", "topic:runtime", "project:runtime"}
    assert row.data == {"hook": "Flat writable field"}
    assert content.links(row.id, types="part-of")[0].dst == parent.id


@pytest.mark.db
def test_get_handles_lists_slugs_and_views_use_content(
    runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = content.put(
        "memory", title="Focus", text="Exact complete body", names=[("local", "focus")]
    )
    near = content.put("memory", title="Near", text="Neighbor body")
    content.link(row.id, "cites", near.id)
    seed_presentation(content_db, row, summary="Stored synopsis", keywords=["alpha"])
    seed_presentation(content_db, near, summary="Neighbor synopsis", keywords=["beta"])
    assert "Exact complete body" in call(runtime, "get", id=row.handle)
    assert attention_reads(content_db, row.id) == 1
    assert "Exact complete body" in call(runtime, "get", id="local:focus")
    batch = call(runtime, "get", id=[near.handle, row.handle])
    assert batch.index(near.handle) < batch.index(row.handle)
    for view, expected in (
        ("summary", "Stored synopsis"),
        ("keywords", "alpha"),
        ("links", f"cites {near.handle}"),
        ("history", "put"),
    ):
        assert expected in call(runtime, "get", id=row.handle, view=view)
    meta = json.loads(call(runtime, "get", id=row.handle, view="meta"))[0]
    assert meta["hash"] == row.hash.hex() and "text" not in meta
    # view=fisheye calls eye without injecting legacy extent/q/ring arguments.
    handler = cast(MemoryHandler, runtime.hub.sibling("memory"))
    eye = handler.eye
    spy = Mock(wraps=eye)
    monkeypatch.setattr(handler, "eye", spy)
    fisheye = call(runtime, "get", id=row.handle, view="fisheye", depth=1, limit=5)
    assert "Exact complete body" in fisheye and "Neighbor synopsis" in fisheye
    spy.assert_called_once_with(id=row.handle, depth=1, limit=5)
    body, failed = runtime.dispatch_with_status("get", {"id": row.handle})
    assert not failed and "Exact complete body" in body
    body, failed = runtime.dispatch_with_status(
        "get", {"id": [near.handle, row.handle]}
    )
    assert not failed and body.index(near.handle) < body.index(row.handle)


@pytest.mark.db
def test_edit_replace_and_find_replace_keep_native_fields(
    runtime: PrecisRuntime, content: Content
) -> None:
    row = content.put("memory", title="Title", text="Original body")
    call(runtime, "edit", id=row.handle, text="New body", hook="Updated index")
    call(runtime, "edit", id=row.handle, mode="find-replace", find="New", text="Final")
    current = content.get(row.id, mark=None)[0]
    assert current.text == "Final body" and current.data == {"hook": "Updated index"}
    assert current.edited_by == ACTOR
    assert "edit" in call(runtime, "get", id=row.handle, view="history")


@pytest.mark.db
def test_tag_uses_native_batch_handles(
    runtime: PrecisRuntime, content: Content
) -> None:
    rows = [content.put("memory", text=label) for label in ("First", "Second")]
    handles = [row.handle for row in rows]
    call(runtime, "tag", id=handles, add=["topic:added"])
    assert all("topic:added" in row.tags for row in content.get(handles, mark=None))
    call(runtime, "tag", id=handles, remove=["topic:added"])
    assert all("topic:added" not in row.tags for row in content.get(handles, mark=None))


@pytest.mark.db
def test_link_and_unlink_use_native_relation_note_and_remove(
    runtime: PrecisRuntime, content: Content
) -> None:
    source = content.put("memory", text="Source")
    target = content.put("memory", text="Target")
    call(
        runtime,
        "link",
        id=source.handle,
        relation="cites",
        target=target.handle,
        note="Evidence",
    )
    assert content.links(source.id, types="cites")[0].note == "Evidence"
    call(
        runtime,
        "link",
        id=source.handle,
        rel="cites",
        target=target.handle,
        remove=True,
    )
    assert content.links(source.id, types="cites") == []


@pytest.mark.db
def test_delete_and_restore_use_content(
    runtime: PrecisRuntime, content: Content
) -> None:
    row = content.put("memory", text="Restore this body", tags=["topic:kept"])
    assert "Retired" in call(runtime, "delete", id=row.handle)
    assert content.get(row.id, follow=False, mark=None)[0].retired_at is not None
    assert "Restored" in call(runtime, "delete", id=row.handle, restore=True)
    restored = content.get(row.id, mark=None)[0]
    assert restored.retired_at is None and restored.tags == ["topic:kept"]
    assert "Restore this body" in call(runtime, "get", id=row.handle)


@pytest.mark.db
def test_search_keeps_native_query_modes_filters_dates_paging_and_count(
    runtime: PrecisRuntime, content: Content
) -> None:
    # A memory stands alone, so the tag is the selector that groups these two.
    rows = [
        content.put("memory", title=title, text="Saffron", tags=["topic:spice"])
        for title in ("First", "Second")
    ]
    selectors = {
        "tags": ["topic:spice"],
        "since": "2020-01-01T00:00:00Z",
        "until": "2099-01-01T00:00:00Z",
    }
    first = call(
        runtime, "search", q="saffron", mode="words", limit=1, offset=0, **selectors
    )
    second = call(
        runtime, "search", q="saffron", mode="words", limit=1, offset=1, **selectors
    )
    assert any(row.handle in first for row in rows)
    assert any(row.handle in second and row.handle not in first for row in rows)
    assert call(runtime, "search", count=True, **selectors) == "2"
    assert all(
        row.handle in call(runtime, "search", view="keywords", **selectors)
        for row in rows
    )
    assert all(
        row.handle in call(runtime, "search", view="index", **selectors) for row in rows
    )


@pytest.mark.db
@pytest.mark.parametrize(
    "verb", ["get", "put", "edit", "search", "tag", "link", "delete"]
)
def test_an_unknown_argument_is_refused_by_name(
    runtime: PrecisRuntime, verb: str
) -> None:
    body, failed = runtime.dispatch_with_status(
        verb, {"kind": "memory", "private_note": None}
    )
    assert failed and "BadInput" in body and "private_note" in body


@pytest.mark.db
def test_an_absent_handle_is_not_found_without_old_refs(runtime: PrecisRuntime) -> None:
    for args in ({"id": "me999999999"}, {"kind": "memory", "id": "me999999999"}):
        body, failed = runtime.dispatch_with_status("get", args)
        assert failed and "NotFound" in body and "me999999999" in body


@pytest.mark.db
def test_empty_switch_constructs_the_old_handler(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    hub = Hub(store=store)
    assert isinstance(_try(OldMemoryHandler, hub=hub), OldMemoryHandler)
    assert isinstance(hub.handler_for("memory"), OldMemoryHandler)
    assert isinstance(Hub(store=store).sibling("memory"), OldMemoryHandler)


@pytest.mark.db
def test_lazy_construction_uses_the_same_content_handler(
    runtime: PrecisRuntime,
) -> None:
    hub = Hub(store=runtime.live_store)
    handler = hub.sibling("memory")
    assert isinstance(handler, MemoryHandler) and handler.hub is hub
    assert handler._pool is runtime.live_store.pool
    assert callable(handler._actor) and handler._actor() == ACTOR
    assert handler._groups is None
    assert hub.sibling("memory") is handler


def test_an_unknown_core_kind_fails_boot_with_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,unimplemented-kind")
    with pytest.raises(ValueError, match="unimplemented-kind"):
        boot(boot_writes=False)


def test_the_switch_parses_names_and_infers_only_coded_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", " memory, ,memory ")
    assert api.core_kinds() == frozenset({"memory"})
    assert api.core_kind_for("me") == "memory"
    assert api.core_kind_for(None, ["me12", "me13"]) == "memory"
    assert api.core_kind_for(None, 12) is None
    assert api.core_kind_for(None, "local:slug") is None
    assert api.core_kind_for("todo") is None


@pytest.mark.db
def test_core_tools_keep_native_search_edit_and_link_arguments(
    runtime: PrecisRuntime, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.tools import core
    from precis.tools.mcp_slim import fold_call

    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    created = core.put(kind="memory", text="Tool body", title="Tool title")
    handle = created.split()[1]
    assert handle.startswith("me")
    assert "Edited" in core.edit(kind="memory", id=handle, text="Updated tool body")
    target = content.put("memory", title="Target", text="Target body")
    assert "Linked" in core.link(
        kind="memory", id=handle, relation="cites", target=target.handle
    )
    assert "Removed" in core.link(
        kind="memory", id=handle, relation="cites", target=target.handle, remove=True
    )
    # Native paging inside args must pass both slim and full tool boundaries.
    folded = fold_call(
        "search",
        "memory",
        {"q": "tool", "mode": "words", "args": {"limit": 1, "offset": 0}},
    )
    assert folded.refusal is None
    found = core.search(**folded.call)
    assert isinstance(found, str) and handle in found
    assert "Updated tool body" in core.get(kind="memory", id=handle)


def test_request_identities_are_resolved_again_for_each_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.acting_user import actor_for
    from precis.profiles import viewing_as
    from precis.runtime.dispatch import _write_context, request_actor

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    store = Mock(spec=Store)
    store.pool = Mock()
    store.get_web_user.return_value = SimpleNamespace(abbrev="reader")
    hub = Hub(store=store)
    handler = hub.sibling("memory")
    with revision_context(actor=actor_for("first")):
        assert handler._actor() == actor_for("first")
        with _write_context("put", "memory", None):
            assert request_actor() == actor_for("first")
    with revision_context(actor=actor_for("second")):
        assert handler._actor() == actor_for("second")
    with viewing_as("reader-login"):
        assert handler._viewer() == actor_for("reader")
    store.get_web_user.assert_called_once_with("reader-login")
    assert handler._groups is None


def test_reader_identity_resolves_before_borrowing_the_content_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order = []
    connection = Mock()
    connection.transaction.return_value = nullcontext()

    @contextmanager
    def borrow() -> Iterator[Any]:
        order.append("borrow")
        yield connection

    def viewer() -> str:
        order.append("viewer")
        return "user:reader"

    bound = Mock(spec=Content)
    bind = Mock(return_value=bound)
    monkeypatch.setattr(api, "bind", bind)
    pool = cast(ConnectionSource, SimpleNamespace(connection=borrow))
    handler = MemoryHandler(pool, actor=ACTOR, viewer=viewer)
    with handler._request() as content:
        assert content is bound
    assert order == ["viewer", "borrow"]
    bind.assert_called_once_with(
        connection, actor=ACTOR, viewer="user:reader", groups=None
    )


def test_core_dispatch_preserves_native_search_arguments_without_legacy_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    hub = Hub()
    handler = MemoryHandler(Mock(), actor=ACTOR)
    handler._register_with(hub)
    search = Mock(return_value=Response(body="Native result"))
    monkeypatch.setattr(handler, "search", search)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    forbidden = Mock(side_effect=AssertionError("legacy path used"))
    for name in ("_resolve_under", "_dispatch_source_search", "_invoke_handler"):
        monkeypatch.setattr(runtime, name, forbidden)
    body, failed = runtime.dispatch_with_status(
        "search",
        {
            "kind": "memory",
            "q": "saffron",
            "mode": "both",
            "limit": 2,
            "__extras__": {"offset": 3, "under": "me12", "since": "2026-01-01"},
        },
    )
    assert not failed and body == "Native result"
    search.assert_called_once_with(
        q="saffron", mode="both", limit=2, offset=3, under="me12", since="2026-01-01"
    )
    forbidden.assert_not_called()


def test_core_dispatch_leaves_unknown_null_arguments_for_the_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    hub = Hub()
    MemoryHandler(Mock(), actor=ACTOR)._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    body, failed = runtime.dispatch_with_status(
        "get", {"kind": "memory", "id": "me12", "__extras__": {"private_note": None}}
    )
    assert failed and "BadInput" in body and "private_note" in body
    from precis.tools import core
    from precis.tools.mcp_slim import fold_call

    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    folded = fold_call("search", "memory", {"q": "query", "private_note": None})
    assert folded.call["args"] == {"private_note": None}
    refused = core.search(**folded.call)
    assert "private_note" in str(refused) and "BadInput" in str(refused)


@pytest.mark.parametrize(
    ("verb", "arguments", "name"),
    [
        ("get", {"id": "me12", "extent": "fisheye"}, "extent"),
        ("get", {"id": "me12", "q": "query"}, "q"),
        ("get", {"id": "me12", "view": "fisheye", "ring": 1}, "ring"),
        ("search", {"q": "query", "page_size": 2}, "page_size"),
        ("search", {"q": "query", "k": 2}, "k"),
        ("edit", {"id": "me12", "text": "body", "reason": "why"}, "reason"),
    ],
)
def test_core_dispatch_refuses_legacy_arguments_without_rewriting_them(
    monkeypatch: pytest.MonkeyPatch, verb: str, arguments: dict[str, Any], name: str
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    hub = Hub()
    MemoryHandler(Mock(), actor=ACTOR)._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    body, failed = runtime.dispatch_with_status(verb, {"kind": "memory", **arguments})
    assert failed and "BadInput" in body and name in body


def test_core_tools_dispatch_without_injecting_legacy_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.tools import core

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    hub = Hub()
    handler = MemoryHandler(Mock(), actor=ACTOR)
    handler._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime)
    edit = Mock(return_value=Response(body="Edited"))
    link = Mock(return_value=Response(body="Linked"))
    search = Mock(return_value=Response(body="Found"))
    monkeypatch.setattr(handler, "edit", edit)
    monkeypatch.setattr(handler, "link", link)
    monkeypatch.setattr(handler, "search", search)
    assert core.edit(kind="memory", id="me12", text="body") == "Edited"
    edit.assert_called_once_with(id="me12", text="body")
    assert (
        core.link(kind="memory", id="me12", relation="cites", target="me13") == "Linked"
    )
    link.assert_called_once_with(id="me12", relation="cites", target="me13")
    assert (
        core.search(kind="memory", q="query", mode="meaning", limit=2, offset=3)
        == "Found"
    )
    search.assert_called_once_with(q="query", mode="meaning", limit=2, offset=3)


@pytest.mark.db
def test_boot_uses_content_and_advertises_exactly_the_implemented_verbs(
    runtime: PrecisRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exercise boot's actual memory site while isolating unrelated constructors.
    def only_memory(cls: Any, **kw: Any) -> Any:
        return _try(cls, **kw) if cls.spec.kind == "memory" else None

    monkeypatch.setattr(registry, "_try", only_memory)
    monkeypatch.setattr(registry, "_load_plugins", lambda *a, **kw: None)
    hub = boot(store=runtime.live_store, embedder=Mock(), boot_writes=False)
    handler = hub.handler_for("memory")
    assert isinstance(handler, MemoryHandler)
    assert hub.verbs_for("memory") == {
        "get",
        "put",
        "edit",
        "search",
        "tag",
        "link",
        "delete",
    }
    assert handler.spec.supports_search_hits


@pytest.mark.db
def test_a_memory_takes_neither_root_nor_parent(content: Content) -> None:
    hub = content.put("memory", text="Hub")
    with pytest.raises(Exception, match="stands alone"):
        content.put("memory", text="Member", under=hub.id)

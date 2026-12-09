"""Non-dispatch memory callers cannot reach the abandoned layout."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import sys
from argparse import Namespace
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Link
from psycopg import sql

import precis.content as api
from precis.config import PrecisConfig
from precis.content import stood_down
from precis.content.kinds.memory import MemoryHandler
from precis.dispatch import Hub, _try
from precis.errors import BadInput, Unsupported
from precis.handlers.memory import MemoryHandler as OldMemoryHandler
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
    _try(OldMemoryHandler, hub=hub)
    rt = PrecisRuntime(config=PrecisConfig(), hub=hub)
    forbidden = Mock(side_effect=AssertionError("legacy ref path used"))
    for name in ("resolve_handle", "get_ref", "fetch_refs_by_ids", "kind_for_slug"):
        monkeypatch.setattr(store, name, forbidden)
    for name in ("_bump_ref_read", "_stamp_recalled", "_append_trust_line"):
        monkeypatch.setattr(rt, name, forbidden)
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


def test_index_and_body_helpers_consume_structured_values_without_rendering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.cli.memory import _load_nodes, render_hook_summary, render_memory_index
    from precis.utils.eye_render import _note_body
    from precis.utils.memory_hubs import _dup_coverage

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    rows = [
        SimpleNamespace(
            id=1,
            title="Saffron campaign",
            text="Left: check saffron\nExact prose\n",
            data={"file_mirror": {"filename": "saffron.md"}, "hook": "Saffron summary"},
            tags=["SPACE:repo-dev", "section:threads"],
            created_at=datetime.now(UTC),
            edited_at=None,
        ),
        SimpleNamespace(
            id=2,
            title="Child",
            text="Left: nested work\n",
            data={},
            tags=["SPACE:repo-dev", "section:threads"],
            created_at=datetime.now(UTC),
            edited_at=None,
        ),
    ]
    handler = Mock(spec=MemoryHandler)
    handler.find_records.return_value = (rows, "A separate capability notice.")
    handler.edges.return_value = [Link(1, 2, "part-of", 1, None, None, None, 1, None)]
    handler.records.side_effect = lambda ident: [row for row in rows if row.id == ident]
    handler.get.side_effect = AssertionError("rendered read used")
    handler.search.side_effect = AssertionError("rendered search used")
    monkeypatch.setattr(
        "precis.dispatch.Hub", Mock(return_value=Mock(sibling=lambda _: handler))
    )
    store = Mock(spec=Store)
    loaded = _load_nodes(store)
    assert len(loaded[0]) == 2 and loaded[0][1].parents == [1]
    index = render_memory_index(store, q="saffron")
    assert index.startswith("A separate capability notice.\n")
    assert "(me1, saffron.md) — Saffron summary" in index
    assert "Saffron campaign — Left: check saffron" in render_memory_index(store)
    assert render_hook_summary(store, loaded) == (
        "🧠 memory: 1 live thread — 'precis memory index' for the list\n"
    )
    assert _note_body(store, rows[0], "memory", cap=200) == (
        rows[0].text,
        len(rows[0].text),
    )
    assert _dup_coverage(handler, "saffron campaign", 1) == 1.0
    handler.get.assert_not_called()
    handler.search.assert_not_called()


@pytest.mark.db
def test_index_query_live_threads_and_hook_use_public_doors(
    runtime: PrecisRuntime, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.cli.memory import _load_nodes, render_hook_summary, render_memory_index

    row = content.put(
        "memory",
        title="Saffron campaign",
        text="Left: check saffron\nExact prose",
        tags=["SPACE:repo-dev", "section:threads"],
        data={"file_mirror": {"filename": "saffron.md"}, "hook": "Saffron summary"},
    )
    child = content.put(
        "memory",
        title="Child",
        text="Left: nested work",
        tags=["SPACE:repo-dev", "section:threads"],
    )
    content.link(child.id, "part-of", row.id)
    # Neither a batch of metadata blocks nor any other rendered view is data.
    monkeypatch.setattr(
        MemoryHandler, "get", Mock(side_effect=AssertionError("rendered read used"))
    )
    monkeypatch.setattr(
        MemoryHandler,
        "search",
        Mock(side_effect=AssertionError("rendered search used")),
    )
    store = runtime.live_store
    assert store is not None
    assert len(_load_nodes(store)[0]) == 2
    index = render_memory_index(store, q="saffron")
    assert row.handle in index and "Saffron campaign" in index
    assert f"({row.handle}, saffron.md) — Saffron summary" in index
    assert (
        f"- {row.handle} Saffron campaign — Left: check saffron"
        in render_memory_index(store)
    )
    assert render_hook_summary(store, _load_nodes(store)) == (
        "🧠 memory: 1 live thread — 'precis memory index' for the list\n"
    )


@pytest.mark.db
@pytest.mark.parametrize("writer", ["citer_watch", "upstream_watch", "review"])
def test_system_digest_writers_use_put_as_system(
    runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    writer: str,
) -> None:
    # Production's copy includes legacy actors; this minimal fixture does not.
    content_db.execute(
        "INSERT INTO core.actor (slug) VALUES (%s) ON CONFLICT DO NOTHING", ("system",)
    )
    store = runtime.live_store
    assert store is not None
    if writer == "citer_watch":
        from precis.workers.citer_watch import _write_digest as write_citer_digest

        ident = write_citer_digest(
            store,
            today="2026-12-06",
            since="2026-12-01",
            seeds=2,
            found=1,
            minted=1,
            cap=2,
            top=[],
        )
    elif writer == "upstream_watch":
        from precis.workers.upstream_watch import _write_digest as write_upstream_digest

        ident = write_upstream_digest(
            store, today="2026-12-06", since="2026-12-01", watched=2, moved=[]
        )
    else:
        from precis.workers.review import _write_digest as write_review_digest
        from precis.workers.structural import STRUCTURAL

        ident = write_review_digest(
            store, STRUCTURAL, "Saffron review findings. " * 20, 0.01
        )
    row = content.get(ident, mark=None)[0]
    assert row.type == "memory" and row.created_by == "system"
    assert row.text and row.tags and row.data
    assert "SPACE:research" not in row.tags
    # A worker's wider metadata permission cannot leak to a request actor.
    assert not runtime.hub.sibling("memory")._system


@pytest.mark.db
def test_cross_kind_memory_helpers_only_use_public_get(
    runtime: PrecisRuntime, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.handlers._numeric_ref import NumericRefHandler
    from precis.utils.eye_render import _note_body
    from precis.utils.id_list import bracketed_id_list
    from precis.utils.link_tag_ops import reaudit_route_edge
    from precis.utils.memory_hubs import _dup_coverage

    row = content.put(
        "memory", title="Saffron atlas", text="Saffron atlas exact prose\n"
    )
    assert row.text is not None
    handler = runtime.hub.sibling("memory")
    monkeypatch.setattr(
        MemoryHandler, "get", Mock(side_effect=AssertionError("rendered read used"))
    )
    assert _dup_coverage(handler, "saffron atlas", row.id) == 1.0
    assert _note_body(
        runtime.live_store, SimpleNamespace(id=row.id), "memory", cap=200
    ) == (row.text, len(row.text))
    forbidden = Mock(side_effect=AssertionError("route audit reached old rows"))
    monkeypatch.setattr(runtime.hub, "handler_for", forbidden)
    NumericRefHandler._memory_route_changed(Mock(), Mock(), "cites")
    reaudit_route_edge(runtime.live_store, runtime.hub, 1, Mock(), "cites")
    forbidden.assert_not_called()
    assert bracketed_id_list("[me1, 'me2']") == ["me1", "me2"]
    assert bracketed_id_list("[me1, ]") is None


@pytest.mark.db
def test_web_memory_page_renders_the_door_without_legacy_header_stripping(
    runtime: PrecisRuntime, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.responses import HTMLResponse

    from precis_web.routes import refs

    row = content.put(
        "memory", title="Title", text="# memory 123: Authored heading\n\nExact prose"
    )

    async def dispatch(
        request: Any, verb: str, args: dict[str, Any]
    ) -> tuple[str, bool]:
        return runtime.dispatch_with_status(verb, args)

    def render(
        request: Any, template: str, context: dict[str, Any], **kwargs: Any
    ) -> HTMLResponse:
        assert template == "refs/content_detail.html.j2"
        return HTMLResponse(context["body"], **kwargs)

    monkeypatch.setattr(refs, "await_dispatch", dispatch)
    monkeypatch.setattr(refs, "get_runtime", lambda request: runtime)
    monkeypatch.setattr(refs, "human_write_context", lambda request: nullcontext())
    monkeypatch.setattr(refs.templates, "TemplateResponse", render)
    monkeypatch.setattr(
        refs, "get_store", Mock(side_effect=AssertionError("legacy web lookup"))
    )
    response = asyncio.run(refs.detail(Mock(), "memory", row.id))
    assert response.status_code == 200
    assert f"# {row.handle} — Title" in bytes(response.body).decode()
    assert (row.text or "") in bytes(response.body).decode()
    response = asyncio.run(refs.detail_by_public_id(Mock(), "memory", row.handle))
    assert response.status_code == 200


def _layout_counts(connection: psycopg.Connection[Any]) -> list[int]:
    counts = []
    for table in (
        "refs",
        "chunks",
        "ref_tags",
        "links",
        "reviews",
        "ref_events",
        "core.record",
        "core.link",
        "core.tagging",
        "core.event",
        "core.work",
    ):
        row = connection.execute(
            sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(*table.split(".")))
        ).fetchone()
        assert row is not None
        counts.append(row[0])
    return counts


# Each entry is an independently callable maintenance boundary. Required
# arguments are deliberately unusable: a stood-down feature must not inspect
# them or borrow a connection before returning its ordinary no-work result.
STOOD_DOWN_SITES: list[tuple[str, str, str, bool, bool]] = [
    ("precis.cli.memory", "import_memory_dir", "import memory dir", True, False),
    ("precis.cli.memory", "score_recall", "score recall", True, False),
    ("precis.cli.memory", "render_recall_report", "render recall report", True, False),
    ("precis.cli.memory", "render_prune_links", "render prune links", True, False),
    ("precis.cli.memory", "export_memory_nodes", "export memory nodes", True, False),
    ("precis.cli.memory", "backfill_space", "backfill space", True, False),
    ("precis.cli.memory", "migrate_rulings", "migrate rulings", True, False),
    ("precis.cli.memory", "audit_sections", "audit sections", True, False),
    ("precis.cli.memory_recall", "measure_recall", "measure recall", True, False),
    ("precis.cli.memory_mirror", "import_mirror", "import mirror", True, False),
    ("precis.cli.memory_mirror", "export_mirror", "export mirror", True, False),
    ("precis.cli.migrate_refs", "run", "migrate-refs", True, False),
    ("precis.workers.dream_agent", "run_dream_pass", "run dream pass", False, False),
    (
        "precis.workers.dream_consolidate",
        "run_dream_consolidate_pass",
        "run dream consolidate pass",
        False,
        False,
    ),
    (
        "precis.workers.memory_thread_sweep",
        "run_memory_thread_sweep_pass",
        "run memory thread sweep pass",
        False,
        False,
    ),
    (
        "precis.workers.memory_thread_sweep",
        "run_scratch_sweep_pass",
        "run scratch sweep pass",
        False,
        False,
    ),
    (
        "precis.workers.memory_retirement",
        "run_memory_retirement_pass",
        "run memory retirement pass",
        False,
        False,
    ),
    (
        "precis.workers.memory_recall",
        "run_memory_recall_pass",
        "run memory recall pass",
        False,
        False,
    ),
    (
        "precis.workers.memory_recall_harvest",
        "run_memory_recall_harvest_pass",
        "run memory recall harvest pass",
        False,
        False,
    ),
    (
        "precis.workers.call_patterns",
        "run_call_patterns_pass",
        "run call patterns pass",
        False,
        False,
    ),
    (
        "precis.workers.memory_thread_sweep",
        "plan_thread_sweep",
        "plan thread sweep",
        False,
        False,
    ),
    (
        "precis.workers.memory_thread_sweep",
        "plan_thread_decisions",
        "plan thread decisions",
        False,
        False,
    ),
    (
        "precis.workers.memory_thread_sweep",
        "plan_scratch_sweep",
        "plan scratch sweep",
        False,
        False,
    ),
    (
        "precis.workers.memory_thread_sweep",
        "thread_sweep_rule",
        "thread sweep rule",
        False,
        False,
    ),
    (
        "precis.workers.memory_thread_sweep",
        "scratch_retirement_date",
        "scratch retirement date",
        True,
        False,
    ),
    (
        "precis.workers.memory_thread_sweep",
        "thread_has_pending_ask",
        "thread has pending ask",
        False,
        False,
    ),
    (
        "precis.workers.dream_consolidate",
        "plan_dream_consolidate",
        "plan dream consolidate",
        False,
        False,
    ),
    (
        "precis.workers.dream_consolidate",
        "_consolidate_cluster",
        "consolidate cluster",
        True,
        False,
    ),
    (
        "precis.workers.base",
        "WorkerHandler.claim_batch",
        "shared embedding and RAKE enrichment",
        False,
        False,
    ),
    (
        "precis.workers.memory_embed",
        "TargetedMemoryEmbedHandler.claim_batch",
        "revision-pinned embedding",
        False,
        False,
    ),
    (
        "precis.workers.chunk_keywords",
        "run_chunk_keywords_pass",
        "run chunk keywords pass",
        False,
        False,
    ),
    (
        "precis.workers.chunk_keywords",
        "claim_chunks_without_keywords",
        "claim chunks without keywords",
        False,
        False,
    ),
    (
        "precis.workers.chunk_keywords",
        "claim_unembedded_chunks",
        "claim unembedded chunks",
        False,
        False,
    ),
    (
        "precis.workers.llm_summarize",
        "run_llm_summarize_pass",
        "run llm summarize pass",
        False,
        False,
    ),
    (
        "precis.workers.llm_summarize",
        "claim_chunks_without_summary",
        "claim chunks without summary",
        False,
        False,
    ),
    ("precis.graph.garden.apply", "apply_rewrite", "apply rewrite", True, False),
    ("precis.graph.garden.apply", "undo_rewrite", "undo rewrite", True, False),
    (
        "precis.graph.garden.apply",
        "_retirement_snapshot",
        "retirement snapshot",
        True,
        False,
    ),
    ("precis.graph.garden.apply", "undo_retirement", "undo retirement", True, False),
    ("precis.graph.garden.apply", "apply_supersede", "apply supersede", True, False),
    ("precis.graph.garden.apply", "apply_retire", "apply retire", True, False),
    ("precis.graph.garden.apply", "apply_compact", "apply compact", True, False),
    ("precis.graph.garden.apply", "undo_compact", "undo compact", True, False),
    ("precis.graph.garden.apply", "apply_split", "apply split", True, False),
    ("precis.graph.garden.apply", "undo_split", "undo split", True, False),
    ("precis.graph.garden.candidates", "_replay_hits", "replay hits", False, False),
    ("precis.graph.garden.candidates", "route_replay", "route replay", False, False),
    (
        "precis.graph.garden.candidates",
        "_replay_handler",
        "replay handler",
        True,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "run_detectors",
        "garden detectors",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "anchor_rot_candidates",
        "anchor rot candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "dangling_mention_candidates",
        "dangling mention candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "thread_shape_candidates",
        "thread shape candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "review_due_candidates",
        "review due candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "title_shape_candidates",
        "title shape candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "negative_undated_candidates",
        "negative undated candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "notation_candidates",
        "notation candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "restated_claim_candidates",
        "restated claim candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "compact_candidates",
        "compact candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "grab_bag_candidates",
        "grab bag candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "source_drift_candidates",
        "source drift candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "entity_claim_stale_candidates",
        "entity claim stale candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "host_facts_candidates",
        "host facts candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.candidates",
        "griped_candidates",
        "griped candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.proposals",
        "_retirement_successor_pin",
        "retirement successor pin",
        True,
        False,
    ),
    ("precis.graph.garden.proposer", "propose_llm", "garden proposer", True, False),
    ("precis.graph.garden.grounding", "write_audit", "write audit", False, False),
    (
        "precis.graph.garden.grounding",
        "audit_candidate",
        "audit candidate",
        False,
        False,
    ),
    (
        "precis.graph.garden.grounding",
        "grounding_audit_candidates",
        "grounding audit candidates",
        False,
        False,
    ),
    (
        "precis.graph.garden.grounding",
        "grounding_summary",
        "grounding summary",
        True,
        False,
    ),
    ("precis.graph.garden.handoff", "open_handoff", "open handoff", False, False),
    ("precis.graph.garden.smells", "memory_smells", "memory smells", False, False),
    (
        "precis.graph.garden.smells",
        "pending_detector_counts",
        "pending detector counts",
        False,
        False,
    ),
    ("precis.backfill.heading_intent", "set_intent", "set intent", True, False),
    ("precis.backfill.heading_intent", "retire_intent", "retire intent", True, False),
    ("precis.backfill.heading_intent", "intents_for", "intents for", False, False),
    (
        "precis.backfill.heading_intent",
        "prune_dangling",
        "prune dangling",
        False,
        False,
    ),
    (
        "precis.bench.planted_ingest",
        "existing_memory_refs",
        "existing memory refs",
        True,
        False,
    ),
    ("precis.bench.planted_ingest", "ingest_memory", "ingest memory", True, False),
    ("precis_web.env_context", "_last_real_digest", "last real digest", False, False),
    ("precis.todo.views", "render_scratch", "render scratch", False, False),
    (
        "precis_web.routes.settings",
        "_key_memory",
        "settings memory editor",
        False,
        False,
    ),
    ("precis.graph.garden.runner", "run_garden_tick", "garden pass", False, False),
    (
        "precis.graph.garden.consumer",
        "consume_proposals",
        "garden consumer",
        False,
        False,
    ),
    ("precis.chat.context", "_fetch_stickies", "chat memory context", False, True),
    ("precis.chat.context", "_fetch_inner_state", "chat memory context", False, True),
    (
        "precis.chat.context",
        "_fetch_inner_thoughts",
        "chat memory context",
        False,
        True,
    ),
    ("precis.chat.context", "_fetch_recent_dreams", "chat memory context", False, True),
    ("precis.chat.context", "_fetch_user_note", "chat memory context", False, True),
    (
        "precis.workers.review",
        "_retire_prior_markers",
        "review marker maintenance",
        False,
        False,
    ),
    (
        "precis.workers.review",
        "_write_failure_marker",
        "review marker maintenance",
        False,
        False,
    ),
    (
        "precis.graph.garden.handoff",
        "commission_handoffs",
        "commission handoffs",
        False,
        False,
    ),
    (
        "precis.graph.garden.handoff",
        "candidate_returns",
        "candidate returns",
        False,
        False,
    ),
    (
        "precis.graph.garden.handoff",
        "has_pending_handoffs",
        "has pending handoffs",
        False,
        False,
    ),
    (
        "precis.graph.garden.grounding",
        "queue_affected_consumers",
        "queue affected consumers",
        False,
        False,
    ),
    (
        "precis.graph.garden.grounding",
        "emit_grounding_repairs",
        "emit grounding repairs",
        False,
        False,
    ),
    ("precis.graph.garden.grounding", "latest_audit", "latest audit", False, False),
    (
        "precis.graph.garden.grounding",
        "audit_for_review",
        "audit for review",
        False,
        False,
    ),
    (
        "precis.graph.garden.grounding",
        "grounding_stats_report",
        "grounding stats report",
        False,
        False,
    ),
]


@pytest.mark.db
@pytest.mark.parametrize("module,name,feature,refuses,is_async", STOOD_DOWN_SITES)
def test_maintenance_stands_down_without_writing_either_layout(
    runtime: PrecisRuntime,
    content_db: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
    module: str,
    name: str,
    feature: str,
    refuses: bool,
    is_async: bool,
) -> None:
    target: Any = importlib.import_module(module)
    for part in name.split("."):
        target = getattr(target, part)
    function = inspect.unwrap(target)
    kwargs = {
        key: (
            runtime.live_store
            if key == "store"
            else Namespace(scope="all")
            if key == "args"
            else Mock()
        )
        for key, parameter in inspect.signature(function).parameters.items()
        if parameter.default is inspect.Parameter.empty
        and parameter.kind
        not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    before = _layout_counts(content_db)
    message = stood_down("memory", feature)
    assert message and "has not moved to the new layout" in message
    with caplog.at_level(logging.INFO):
        if refuses:
            with pytest.raises(
                (SystemExit, Unsupported), match="has not moved to the new layout"
            ) as caught:
                function(**kwargs)
            assert message in str(caught.value)
        else:
            result = function(**kwargs)
            if is_async:
                asyncio.run(result)
            assert [record.message for record in caplog.records].count(message) == 1
    assert _layout_counts(content_db) == before


@pytest.mark.db
@pytest.mark.parametrize(
    "boundary",
    [
        "memory-command",
        pytest.param(
            "memory-lint",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="POSIX-only shell script"
            ),
        ),
        "settings-save",
        "review-closure",
    ],
)
def test_command_and_web_boundaries_report_before_touching_memory(
    runtime: PrecisRuntime,
    content_db: psycopg.Connection[Any],
    boundary: str,
) -> None:
    before = _layout_counts(content_db)
    if boundary == "memory-command":
        from precis.cli.memory import run

        with pytest.raises(
            SystemExit, match="memory: mirror has not moved to the new layout"
        ):
            run(Namespace(memory_cmd="mirror"))
    elif boundary == "memory-lint":
        import os
        import subprocess

        result = subprocess.run(
            ["scripts/memory-lint"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "UV_CACHE_DIR": ".cache/uv"},
        )
        assert result.returncode != 0
        assert "memory: memory-lint has not moved to the new layout" in result.stderr
    elif boundary == "settings-save":
        from precis_web.routes.settings import save_key_memory

        response = save_key_memory(Mock(), revision="old", text="new", restore=None)
        assert response.status_code == 503
        assert (
            "memory: settings memory save has not moved to the new layout"
            in bytes(response.body).decode()
        )
    else:
        from precis.errors import BadInput
        from precis.store import Tag
        from precis.todo.guards import check_memory_review_done
        from precis.utils.memory_hubs import REVIEW_TAG

        store = Mock()
        store.tags_for.return_value = [Tag.open(REVIEW_TAG)]
        with pytest.raises(
            BadInput,
            match="memory: review closure guard has not moved to the new layout",
        ):
            check_memory_review_done(store, 1, [Tag.closed("STATUS", "done")], None)
    assert _layout_counts(content_db) == before

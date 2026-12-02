"""agentlog kind — run-attribution + the touch graph (migration 0034).

Covers the write-side module (:mod:`precis.agentlog`), the touch
attribution wired into the draft handler, the read handler through
dispatch, and the sweeper GC (links drop, chunks stay)."""

from __future__ import annotations

from typing import Any

import pytest

from precis import agentlog
from precis.dispatch import Hub
from precis.handlers.draft import DraftHandler
from precis.store.types import ChunkInsert
from precis.utils import handle_registry


@pytest.fixture
def draft(hub: Hub) -> DraftHandler:
    return DraftHandler(hub=hub)


def _proj(hub: Hub) -> int:
    return hub.live_store.insert_ref(kind="todo", slug=None, title="Proj").id


# ── module: open / finalize / read ──────────────────────────────────


def test_open_log_records_prompt_source_and_tag(hub: Hub) -> None:
    log_id = agentlog.open_log(
        hub.live_store,
        source="plan_tick",
        title="plan_tick #1 (opus)",
        model="opus",
        prompt="SYSTEM\n\n──── USER ────\n\ndo the thing",
        parent_ref_id=1,
        job_ref_id=2,
    )
    ref = hub.live_store.get_ref(kind="agentlog", id=log_id)
    assert ref is not None
    assert ref.meta["source"] == "plan_tick"
    assert ref.meta["model"] == "opus"
    assert "do the thing" in ref.meta["prompt"]
    assert ref.meta["parent_ref_id"] == 1 and ref.meta["job_ref_id"] == 2
    tags = {str(t) for t in hub.live_store.tags_for(log_id)}
    assert "agentlog-source:plan_tick" in tags


def test_finalize_stamps_status_and_ended(hub: Hub) -> None:
    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="t")
    agentlog.finalize_log(hub.live_store, log_id=log_id, status="ok")
    ref = hub.live_store.get_ref(kind="agentlog", id=log_id)
    assert ref is not None
    assert ref.meta["status"] == "ok"
    assert ref.meta.get("ended_at")


def test_get_surfaces_triage_meta_inline(hub: Hub) -> None:
    """A failed run's get() must show status/error/model + a result excerpt —
    hiding them behind view='raw' is the wall the doctor hit for weeks on
    gr244061 while the salvaged output sat on the row."""
    from precis.handlers.agentlog import AgentLogHandler

    log_id = agentlog.open_log(
        hub.live_store, source="quest_tick", title="quest_tick #7 (big)", model="big"
    )
    agentlog.finalize_log(
        hub.live_store,
        log_id=log_id,
        status="failed",
        result="x" * 500,
        meta_extra={"error": "unparseable model output"},
    )
    body = AgentLogHandler(hub=hub).get(id=log_id).body
    assert "status: failed" in body
    assert "error: unparseable model output" in body
    assert "model: big" in body
    assert "500 chars total" in body


def test_get_shows_unknown_meta_keys_generically(hub: Hub) -> None:
    """gr514912: a meta field not on the triage list must surface on a
    bare get — the hand-picked key list hid new fields (model_actual,
    models_used) until each was opted in by hand."""
    from precis.handlers.agentlog import AgentLogHandler

    log_id = agentlog.open_log(
        hub.live_store,
        source="chat",
        title="chat run",
        meta_extra={
            "queue_depth": 4,
            "worker": {"host": "n1", "process": "w7", "boot_id": "b1"},
            "prompt": "S" * 5000,
            "checkpoint": {"stage": "apply"},
        },
    )
    agentlog.finalize_log(hub.live_store, log_id=log_id, status="ok")
    body = AgentLogHandler(hub=hub).get(id=log_id).body
    assert "status: ok" in body
    # Small unknown keys render generically (scalar + compact JSON).
    assert "queue_depth: 4" in body
    assert 'worker: {"boot_id": "b1", "host": "n1", "process": "w7"}' in body
    # Bulky keys are never inlined — they land on the raw pointer line.
    assert "S" * 200 not in body
    pointer = next(ln for ln in body.splitlines() if ln.startswith("meta: +"))
    assert "checkpoint" in pointer and "prompt" in pointer
    assert "view='raw'" in pointer


def test_get_meta_render_is_bounded(hub: Hub) -> None:
    """The generic section stays a summary: values cut at
    ``_META_VALUE_CHARS``, extra keys past ``_EXTRA_META_CAP`` fold into
    the pointer line."""
    from precis.handlers.agentlog import _EXTRA_META_CAP, AgentLogHandler

    log_id = agentlog.open_log(
        hub.live_store,
        source="plan_tick",
        title="t",
        meta_extra={
            "a_long_field": "x" * 500,
            **{f"extra_{i:02d}": i for i in range(_EXTRA_META_CAP + 3)},
        },
    )
    body = AgentLogHandler(hub=hub).get(id=log_id).body
    long_line = next(ln for ln in body.splitlines() if ln.startswith("a_long_field: "))
    assert long_line.endswith("…")
    assert "x" * 500 not in body
    pointer = next(ln for ln in body.splitlines() if ln.startswith("meta: +"))
    assert "extra_10" in pointer  # _EXTRA_META_CAP + 3 extras → 3 overflow


def test_get_omits_excerpt_for_non_string_result(hub: Hub) -> None:
    """A non-string ``meta.result`` (e.g. a dict/list salvaged verbatim)
    must never be sliced/rendered as an excerpt — only a truthy ``str``
    result qualifies."""
    from precis.handlers.agentlog import AgentLogHandler

    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="t")
    agentlog.finalize_log(
        hub.live_store,
        log_id=log_id,
        status="failed",
        # Deliberately off-contract (finalize_log types result: str | None):
        # the render guard must defend against non-str meta.result rows
        # regardless of what today's writers accept.
        result={"not": "a string"},  # type: ignore[arg-type]
    )
    body = AgentLogHandler(hub=hub).get(id=log_id).body
    assert "result:" not in body


def test_get_omits_excerpt_for_empty_string_result(hub: Hub) -> None:
    """An empty-string result is falsy — no excerpt line at all, not
    ``result: ``."""
    from precis.handlers.agentlog import AgentLogHandler

    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="t")
    agentlog.finalize_log(hub.live_store, log_id=log_id, status="failed", result="")
    body = AgentLogHandler(hub=hub).get(id=log_id).body
    assert "result:" not in body


def test_get_excerpt_is_truncated_to_exactly_400_chars(hub: Hub) -> None:
    """The excerpt is the first 400 chars of a longer result, no more."""
    from precis.handlers.agentlog import AgentLogHandler

    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="t")
    agentlog.finalize_log(
        hub.live_store, log_id=log_id, status="failed", result="y" * 401
    )
    body = AgentLogHandler(hub=hub).get(id=log_id).body
    line = next(ln for ln in body.splitlines() if ln.startswith("result: "))
    excerpt = line[len("result: ") :].split(" … ", 1)[0]
    assert excerpt == "y" * 400
    assert len(excerpt) == 400


def test_list_recent_counts_touched(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="t")
    title = hub.live_store.drafts.reading_order(ref.id)[0]
    agentlog.attach_touch(hub.live_store, log_id=log_id, chunk_ids=[title.chunk_id])
    rows = agentlog.list_recent(hub.live_store)
    row = next(r for r in rows if r["ref_id"] == log_id)
    assert row["touched"] == 1
    assert row["source"] == "plan_tick"


# ── env-driven touch attribution through the draft handler ──────────


def test_draft_edit_attributes_touch_when_env_set(
    draft: DraftHandler, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="t")
    monkeypatch.setenv(agentlog.ENV_VAR, str(log_id))

    # Add a paragraph — the handler should attribute it to the run.
    title_h = hub.live_store.drafts.reading_order(ref.id)[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="A new para", at={"after": title_h})

    links = hub.live_store.links_for(log_id, direction="out", relation="touched")
    assert len(links) >= 1
    # The touched chunk surfaces on the draft's Connections graph.
    handles = [c.handle for c in hub.live_store.drafts.reading_order(ref.id)]
    conns = hub.live_store.drafts.chunk_connections(ref.id, handles)
    flat = [c for rows in conns.values() for c in rows]
    assert any(c["kind"] == "agentlog" and c["relation"] == "touched" for c in flat)


def test_draft_edit_no_touch_without_env(
    draft: DraftHandler, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(agentlog.ENV_VAR, raising=False)
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    title_h = hub.live_store.drafts.reading_order(ref.id)[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="x", at={"after": title_h})
    # No agentlog exists, so no touched link anywhere.
    with hub.live_store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM links WHERE relation = 'touched'"
        ).fetchone()
        assert row is not None
        n = row[0]
    assert n == 0


def test_current_from_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(agentlog.ENV_VAR, raising=False)
    assert agentlog.current_from_env() is None
    monkeypatch.setenv(agentlog.ENV_VAR, "not-an-int")
    assert agentlog.current_from_env() is None
    monkeypatch.setenv(agentlog.ENV_VAR, "0")
    assert agentlog.current_from_env() is None
    monkeypatch.setenv(agentlog.ENV_VAR, "42")
    assert agentlog.current_from_env() == 42


# ── GC: links drop, chunks stay ─────────────────────────────────────


def test_gc_drops_links_keeps_chunks_softdeletes_log(
    draft: DraftHandler, hub: Hub
) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    chunk = hub.live_store.drafts.reading_order(ref.id)[0]
    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="t")
    agentlog.attach_touch(hub.live_store, log_id=log_id, chunk_ids=[chunk.chunk_id])

    # Backdate the log past the retention window.
    with hub.live_store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - interval '40 days' WHERE ref_id = %s",
            (log_id,),
        )
        conn.commit()

    n = agentlog.gc_stale_logs(hub.live_store, older_than_days=30)
    assert n == 1

    # Log soft-deleted, its touched links gone…
    assert hub.live_store.get_ref(kind="agentlog", id=log_id) is None
    with hub.live_store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM links WHERE src_ref_id = %s", (log_id,)
        ).fetchone()
        assert row is not None
        links = row[0]
    assert links == 0
    # …but the chunk it touched is untouched.
    assert hub.live_store.drafts.get_draft_chunk(chunk.handle) is not None


def test_gc_spares_fresh_logs(hub: Hub) -> None:
    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="t")
    assert agentlog.gc_stale_logs(hub.live_store, older_than_days=30) == 0
    assert hub.live_store.get_ref(kind="agentlog", id=log_id) is not None


# ── read handler ────────────────────────────────────────────────────


def test_handler_recent_view_and_no_put(hub: Hub) -> None:
    from precis.handlers.agentlog import AgentLogHandler

    handler = AgentLogHandler(hub=hub)
    agentlog.open_log(hub.live_store, source="plan_tick", title="plan_tick #7 (opus)")
    out = handler.get(id="/recent").body
    assert "plan_tick #7" in out
    # Read-only kind: no put / edit in the spec.
    assert handler.spec.supports_put is False
    assert handler.spec.supports_edit is False
    assert handler.spec.supports_delete is True


def test_search_link_finds_runs_that_touched_a_ref(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr514341: ``search(kind='agentlog', link='<ref>')`` lists the runs
    whose ``touched`` edges land on that ref — the "which run wrote this
    chunk" question in the direction the reader actually asks it."""
    from precis.handlers.agentlog import AgentLogHandler
    from precis.utils import handle_registry

    handler = AgentLogHandler(hub=hub)
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    chunk = hub.live_store.drafts.reading_order(ref.id)[0]
    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="run-on-nt")
    agentlog.attach_touch(hub.live_store, log_id=log_id, chunk_ids=[chunk.chunk_id])
    agentlog.open_log(hub.live_store, source="chat", title="unrelated run")

    dr = handle_registry.format_handle("draft", ref.id)
    out = handler.search(link=dr).body
    assert "run-on-nt" in out
    assert "unrelated run" not in out
    # A chunk handle resolves to its owning ref the same way.
    dc = handle_registry.format_handle("draft", chunk.chunk_id, chunk=True)
    assert "run-on-nt" in handler.search(link=dc).body


# ── tool-call ledger surface (gr520238 ask 3) ───────────────────────


def _ledger_row(hub: Hub, *, agentlog_id: int | None = None, **kw: Any) -> None:
    from precis import tool_ledger
    from precis.tool_ledger import ToolCallRecord

    base: dict[str, Any] = {
        "verb": "get",
        "kind": "paper",
        "input_keys": ["kind", "id"],
        "outcome": "ok",
        "agentlog_id": agentlog_id,
    }
    base.update(kw)
    tool_ledger.record_call(hub.live_store, ToolCallRecord(**base))


def test_get_calls_view_renders_the_runs_ledger_rows(hub: Hub) -> None:
    """``get(kind='agentlog', id=N, view='calls')`` — the run's own
    ``tool_calls`` rows, the "which views did this run call" answer that
    used to need a transcript-mining pass."""
    from precis.handlers.agentlog import AgentLogHandler

    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="calls run")
    _ledger_row(
        hub,
        agentlog_id=log_id,
        input_keys=["id", "kind", "view"],
        latency_ms=137,
        result_bytes=548,
        result_tokens_est=137,
        arg_sample='{"kind":"paper","id":"pa1","view":"toc"}',
    )
    _ledger_row(
        hub,
        agentlog_id=log_id,
        verb="search",
        outcome="error",
        error_type="BadInput",
        error_head="[error:BadInput] q empty",
    )
    _ledger_row(hub, agentlog_id=None)  # another run — must not show
    body = AgentLogHandler(hub=hub).get(id=log_id, view="calls").body
    assert f"# agentlog {log_id}" in body
    assert "get kind='paper' id='pa1' view='toc' → ok 137ms" in body
    # gr618518: the raw per-call log names the response-size fields.
    assert "result_bytes=548" in body and "result_tokens_est=137" in body
    assert "→ ERROR BadInput" in body
    assert "2 call(s)" in body


def test_get_calls_view_empty_run_says_why(hub: Hub) -> None:
    from precis.handlers.agentlog import AgentLogHandler

    log_id = agentlog.open_log(hub.live_store, source="chat", title="quiet")
    body = AgentLogHandler(hub=hub).get(id=log_id, view="calls").body
    assert "no tool_calls rows" in body


def test_get_calls_view_limit_param_and_refusal(hub: Hub) -> None:
    """``limit=`` is accepted on view='calls' and refused everywhere
    else — the job /logs rule."""
    from precis.errors import BadInput
    from precis.handlers.agentlog import AgentLogHandler

    log_id = agentlog.open_log(hub.live_store, source="plan_tick", title="t")
    for _ in range(3):
        _ledger_row(hub, agentlog_id=log_id)
    handler = AgentLogHandler(hub=hub)
    body = handler.get(id=log_id, view="calls", limit=2).body
    assert "newest 2 of 3 calls" in body
    with pytest.raises(BadInput):
        handler.get(id=log_id, limit=10)


def test_calls_mining_list_view_groups_and_filters(hub: Hub) -> None:
    """``id='/calls?<filters>'`` — the cross-run read: GROUP BY summary
    plus the newest matching rows."""
    from uuid import uuid4

    from precis.handlers.agentlog import AgentLogHandler

    tag = uuid4().hex[:8]
    kind = f"tk-{tag}"
    sample = f'{{"kind":"{kind}","view":"toc"}}'
    _ledger_row(hub, kind=kind, arg_sample=sample, latency_ms=9)
    _ledger_row(
        hub, kind=kind, arg_sample=sample, outcome="error", error_type="NotFound"
    )
    _ledger_row(hub, kind=f"other-{tag}")
    handler = AgentLogHandler(hub=hub)
    body = handler.get(id=f"/calls?kind={kind}&since=1").body
    assert "# tool_calls" in body
    assert f"get {kind} view=toc: 2 calls (1 errors)" in body
    assert "2 rows shown of 2 matching" in body
    # errors= narrows to the failing calls only.
    err = handler.get(id=f"/calls?kind={kind}&errors=1&since=1").body
    assert "errors only" in err
    assert "1 rows shown of 1 matching" in err
    # view= digs into arg_sample->>'view'.
    toc = handler.get(id=f"/calls?kind={kind}&view=toc&since=1").body
    assert "2 rows shown of 2 matching" in toc


def test_calls_mining_unknown_filter_refuses(hub: Hub) -> None:
    from precis.errors import BadInput
    from precis.handlers.agentlog import AgentLogHandler

    with pytest.raises(BadInput) as exc:
        AgentLogHandler(hub=hub).get(id="/calls?bogus=1")
    assert "bogus" in str(exc.value)


# ── web routes (real store, injected runtime) ───────────────────────


def test_web_list_and_detail_render(draft: DraftHandler, hub: Hub) -> None:
    import types

    from fastapi.testclient import TestClient

    from precis_web.app import create_app
    from precis_web.config import WebConfig

    proj = _proj(hub)
    draft.put(id="smoke", title="Smoke Doc", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="smoke")
    assert ref is not None
    log_id = agentlog.open_log(
        hub.live_store,
        source="plan_tick",
        title="plan_tick #1 (opus)",
        model="opus",
        prompt="SYS\n\n──── USER ────\n\ndo the thing",
        parent_ref_id=proj,
        job_ref_id=999,
    )
    chunk = hub.live_store.drafts.reading_order(ref.id)[0]
    memory = hub.live_store.insert_ref(kind="memory", slug=None, title="Run note")
    (memory_chunk,) = hub.live_store.chunks.insert_chunks(
        memory.id, [ChunkInsert(ord=0, text="A touched memory passage.")]
    )
    agentlog.attach_touch(
        hub.live_store, log_id=log_id, chunk_ids=[chunk.chunk_id, memory_chunk.id]
    )

    app = create_app(
        runtime=types.SimpleNamespace(store=hub.live_store),
        web_config=WebConfig(auth_required=False, corpus_dir=None),
    )
    with TestClient(app) as client:
        r1 = client.get("/agentlogs")
        assert r1.status_code == 200
        assert "plan_tick #1" in r1.text

        r2 = client.get(f"/agentlogs/{log_id}")
        assert r2.status_code == 200
        assert "Assembled prompt" in r2.text
        assert "do the thing" in r2.text  # prompt captured
        # the touched chunk links back into the (smartdraft) draft reader,
        # focused at the chunk by its dc handle
        assert f"/smartdraft/smoke?focus={chunk.handle}" in r2.text
        assert f"/r/memory/{memory.id}" in r2.text
        assert (
            f"memory:{memory.id} {handle_registry.format_handle('memory', memory.id)}"
            in r2.text
        )


# ── run-result model attribution (gr514232) ─────────────────────────


def test_stream_models_used_reads_model_usage_keys() -> None:
    """The stream-json result event's modelUsage keys are the exact
    versioned model ids the run billed against."""
    from precis.utils.claude_agent import stream_models_used

    line = (
        '{"type":"result","result":"ok","modelUsage":'
        '{"claude-sonnet-4-5-20250929":{"inputTokens":1},'
        '"claude-haiku-5-5":{"inputTokens":2}}}'
    )
    assert stream_models_used(line) == [
        "claude-haiku-5-5",
        "claude-sonnet-4-5-20250929",
    ]
    assert stream_models_used("") == []
    assert stream_models_used('{"type":"result"}') == []
    assert stream_models_used("not json") == []


def test_run_result_meta_carries_actual_and_used() -> None:
    """model_actual = the dispatched id; models_used = the modelUsage
    ids when a raw stream is attached."""
    from types import SimpleNamespace

    raw = '{"type":"result","modelUsage":{"claude-x-1":{}}}'
    res = SimpleNamespace(model="claude-sonnet-5-5", raw_text=raw)
    assert agentlog.run_result_meta(res) == {
        "model_actual": "claude-sonnet-5-5",
        "models_used": ["claude-x-1"],
    }
    # No stream → model_actual only; no model at all → empty patch.
    assert agentlog.run_result_meta(SimpleNamespace(model="m1", raw_text=None)) == {
        "model_actual": "m1"
    }
    assert agentlog.run_result_meta(SimpleNamespace(model=None)) == {}


def test_stamp_result_meta_writes_and_never_raises(hub: Hub) -> None:
    from types import SimpleNamespace

    log_id = agentlog.open_log(
        hub.live_store, source="plan_tick", title="t", model="sonnet"
    )
    agentlog.stamp_result_meta(
        hub.live_store,
        log_id=log_id,
        res=SimpleNamespace(model="claude-sonnet-5-5", raw_text=None),
    )
    ref = hub.live_store.get_ref(kind="agentlog", id=log_id)
    assert ref is not None
    assert ref.meta["model"] == "sonnet"  # requested name untouched
    assert ref.meta["model_actual"] == "claude-sonnet-5-5"
    # log_id=None and a dead id are both quiet no-ops.
    agentlog.stamp_result_meta(
        hub.live_store, log_id=None, res=SimpleNamespace(model="m")
    )
    agentlog.stamp_result_meta(
        hub.live_store, log_id=999999999, res=SimpleNamespace(model="m")
    )


def test_traces_list_id_refuses_view_kwarg(hub: Hub) -> None:
    """gr572708: ``id='/traces'`` returns ahead of the base dispatch, so
    a ``view=`` there used to drop silently — the shared ``/<x>``
    refusal now names the list selectors the kind does take."""
    from precis.errors import Unsupported
    from precis.handlers.agentlog import AgentLogHandler

    handler = AgentLogHandler(hub=hub)
    with pytest.raises(Unsupported, match="takes no view=") as exc:
        handler.get(id="/traces", view="attention")
    assert exc.value.options == ["recent", "calls", "sessions", "scope", "traces"]
    assert "'attention'" in str(exc.value)
    # The plain-listing spellings still fold to the listing (gr492994).
    handler.get(id="/traces?since=1h", view="index")

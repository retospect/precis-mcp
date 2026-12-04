"""Tests for TodoHandler — phase 5 state kind."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, Gone, NotFound
from precis.handlers import _comment_timeline as tl
from precis.handlers import todo as todo_mod
from precis.handlers.todo import TodoHandler
from precis.mcpd.verbcall import render_verb
from precis.response import Response
from precis.runtime import PrecisRuntime


@pytest.fixture
def handler(hub: Hub) -> TodoHandler:
    return TodoHandler(hub=hub)


def _hint_id(hint: str) -> str:
    """The id an advertised call addresses, as the bare number."""
    from tests.hintcheck import parse_hint

    return str(parse_hint(hint)[1].get("id")).removeprefix("td")


def _id_of(r: Response) -> int:
    """The id a put receipt created, from its structured ``ref_id``."""
    assert r.ref_id is not None
    return r.ref_id


# ── put: create ──────────────────────────────────────────────────────


def test_create_assigns_id_and_default_status(handler: TodoHandler) -> None:
    r = handler.put(text="finish the report")
    assert "created todo td" in r.body  # universal handle (e.g. td5)
    # The create-ack carries the initial closed-prefix tag inline as
    # ``(STATUS:open)`` — matches the canonical tag form rather than
    # the prose ``status: open`` we used pre-Slice 1.
    assert "STATUS:open" in r.body


def test_create_response_carries_ref_id(handler: TodoHandler) -> None:
    """A sibling handler (structured-field callers) reads ``ref_id``
    instead of regex-parsing the ack's ``td<id>`` handle."""
    r = handler.put(text="finish the report")
    refs = handler.store.list_refs(kind="todo", limit=10)
    assert r.ref_id == refs[0].id


def test_create_records_status_open_tag(handler: TodoHandler) -> None:
    handler.put(text="task 1")
    refs = handler.store.list_refs(kind="todo", limit=10)
    assert refs
    tags = handler.store.tags_for(refs[0].id)
    assert any("STATUS:open" in str(t) for t in tags)


def test_create_with_extra_tags_keeps_default_first(handler: TodoHandler) -> None:
    handler.put(text="t", tags=["context:work"])
    refs = handler.store.list_refs(kind="todo", limit=10)
    tags = {str(t) for t in handler.store.tags_for(refs[0].id)}
    assert "STATUS:open" in tags
    assert "context:work" in tags


def test_create_requires_text(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="creating a todo"):
        handler.put()
    with pytest.raises(BadInput):
        handler.put(text="   ")


# ── put: id= is rejected, never a silent duplicate (gr450132) ────────


def test_put_with_existing_id_rejects_instead_of_duplicating(
    handler: TodoHandler,
) -> None:
    """``put(id=<existing>)`` used to silently mint a new row — ``id``
    was accepted in the signature but never forwarded to the base
    ``put``'s own rejection, so ``_reject_mutating_put`` never saw it.
    It must raise, naming ``edit(...mode='replace')`` as the fix. Text alone
    is now the comment idiom (appends, never a new row); any other field
    beside ``id=`` is still refused."""
    r = handler.put(text="original")
    tid = handler.store.list_refs(kind="todo", limit=1)[0].id
    before = handler.store.list_refs(kind="todo", limit=10)
    with pytest.raises(BadInput, match="put on existing todo") as ei:
        handler.put(id=tid, text="mutate me", prio=2)
    assert render_verb("edit", "todo", id=tid, mode="replace", text="<text>") in (
        ei.value.next or ""
    )
    assert "appended comment" in handler.put(id=tid, text="a comment").body
    after = handler.store.list_refs(kind="todo", limit=10)
    # No duplicate row was minted.
    assert len(after) == len(before)
    assert r.ref_id == tid


# ── optional details body (additive, migration 0050) ─────────────────


def _latest_todo_id(handler: TodoHandler) -> int:
    return handler.store.list_refs(kind="todo", limit=1)[0].id


def test_create_without_body_writes_no_chunk(handler: TodoHandler) -> None:
    """The common case: a todo is just a title — no body chunk at all."""
    handler.put(text="finish the report")
    tid = _latest_todo_id(handler)
    assert handler.store.chunks.list_chunks_for_ref(tid) == []


def test_create_with_body_writes_todo_body_chunk(handler: TodoHandler) -> None:
    """put(body=...) attaches a todo_body chunk; the title stays in
    refs.title (a good header already), the details ride in the chunk."""
    handler.put(text="finish the report", body="cover Q3 revenue and churn")
    tid = _latest_todo_id(handler)
    with handler.store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ord, chunk_kind, text FROM chunks WHERE ref_id = %s",
            (tid,),
        ).fetchall()
    assert rows == [(0, "todo_body", "cover Q3 revenue and churn")]
    # The body renders on the single-ref read.
    detail = handler.get(id=tid).body
    assert "finish the report" in detail
    assert "cover Q3 revenue and churn" in detail


def test_edit_body_replaces_the_chunk(handler: TodoHandler) -> None:
    handler.put(text="finish the report", body="old details")
    tid = _latest_todo_id(handler)
    handler.edit(id=tid, mode="replace", body="new details")
    with handler.store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT chunk_kind, text FROM chunks WHERE ref_id = %s AND ord >= 0",
            (tid,),
        ).fetchall()
    assert rows == [("todo_body", "new details")]


def test_edit_text_only_replace_keeps_the_body(handler: TodoHandler) -> None:
    """gr515178: a retitle pass (``mode='replace'`` with ``text=`` only)
    must not silently drop the details body — omitting ``body=`` means
    keep it, not clear it."""
    handler.put(text="old title", body="keep these details")
    tid = _latest_todo_id(handler)
    handler.edit(id=tid, mode="replace", text="new title")
    with handler.store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT chunk_kind, text FROM chunks WHERE ref_id = %s AND ord >= 0",
            (tid,),
        ).fetchall()
    assert rows == [("todo_body", "keep these details")]
    detail = handler.get(id=tid).body
    assert "new title" in detail and "keep these details" in detail


def test_edit_empty_body_clears_the_chunk(handler: TodoHandler) -> None:
    """gr515178: clearing the body is the explicit ``body=''`` spelling —
    the ``todo_body`` chunk is deleted outright, not replaced with an
    empty text."""
    handler.put(text="finish the report", body="details to drop")
    tid = _latest_todo_id(handler)
    ack = handler.edit(id=tid, mode="replace", body="").body
    assert "cleared" in ack
    with handler.store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT chunk_kind, text FROM chunks WHERE ref_id = %s AND ord >= 0",
            (tid,),
        ).fetchall()
    assert rows == []
    assert "details to drop" not in handler.get(id=tid).body


def test_edit_empty_body_with_no_body_says_so(handler: TodoHandler) -> None:
    """``body=''`` on a todo with no body is a no-op that admits it — no
    chunk write, no ``updated_at`` bump, no audit row."""
    handler.put(text="finish the report")
    tid = _latest_todo_id(handler)
    ack = handler.edit(id=tid, mode="replace", body="").body
    assert "no details body to clear" in ack
    with handler.store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM ref_events WHERE ref_id = %s "
            "AND event = 'body_replaced'",
            (tid,),
        ).fetchone()
    assert n is not None and n[0] == 0


def test_edit_whitespace_body_is_not_a_clear(handler: TodoHandler) -> None:
    """Only the exact ``body=''`` clears — a whitespace-only body reads
    as an omitted field and raises like ``body=`` was never passed."""
    handler.put(text="finish the report", body="details")
    tid = _latest_todo_id(handler)
    with pytest.raises(BadInput, match="requires text= and/or body="):
        handler.edit(id=tid, mode="replace", body="   ")
    assert [
        (c.chunk_kind, c.text) for c in handler.store.chunks.list_chunks_for_ref(tid)
    ] == [("todo_body", "details")]


def test_edit_empty_body_combines_with_text(handler: TodoHandler) -> None:
    """``body=''`` + ``text=`` retitles and clears in one call."""
    handler.put(text="old title", body="details to drop")
    tid = _latest_todo_id(handler)
    handler.edit(id=tid, mode="replace", text="new title", body="")
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None and ref.title == "new title"
    assert [c.chunk_kind for c in handler.store.chunks.list_chunks_for_ref(tid)] == []


def test_edit_retitle_preserves_a_long_detail_title(handler: TodoHandler) -> None:
    """gr515178 / td508297: the real data loss — a todo minted with its
    details folded into a long title, no ``todo_body``. Retitling used
    to drop the details; the old title now moves into the body."""
    long_title = (
        "Sweep the memory graph for stale section:threads nodes and retire "
        "the ones at Left: none, moving anything still live into the "
        "owning thread file or a gotcha before the daily cadence runs"
    )
    assert len(long_title) > 120
    handler.put(text=long_title)
    tid = _latest_todo_id(handler)
    ack = handler.edit(id=tid, mode="replace", text="memory thread sweep").body
    assert "old title preserved as body" in ack
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None and ref.title == "memory thread sweep"
    assert [
        (c.chunk_kind, c.text) for c in handler.store.chunks.list_chunks_for_ref(tid)
    ] == [("todo_body", long_title)]
    detail = handler.get(id=tid).body
    assert "memory thread sweep" in detail and long_title in detail


def test_edit_retitle_preserves_a_multi_sentence_title(handler: TodoHandler) -> None:
    """The same preserve fires under the char cap when the title carries
    a second sentence — it was doing body work either way."""
    handler.put(text="Retitle me. The details live in this second sentence.")
    tid = _latest_todo_id(handler)
    ack = handler.edit(id=tid, mode="replace", text="retitled").body
    assert "old title preserved as body" in ack
    assert [
        (c.chunk_kind, c.text) for c in handler.store.chunks.list_chunks_for_ref(tid)
    ] == [("todo_body", "Retitle me. The details live in this second sentence.")]


def test_edit_retitle_short_title_writes_no_body(handler: TodoHandler) -> None:
    """A plain short retitle mints no ``todo_body`` — preserve is only
    for titles that were carrying details."""
    handler.put(text="short title")
    tid = _latest_todo_id(handler)
    ack = handler.edit(id=tid, mode="replace", text="shorter").body
    assert "preserved" not in ack
    assert handler.store.chunks.list_chunks_for_ref(tid) == []


def test_edit_retitle_does_not_preserve_over_existing_body(
    handler: TodoHandler,
) -> None:
    """With a ``todo_body`` already attached, the long title is a header
    again — a retitle drops it without touching the body."""
    handler.put(text="x" * 130, body="real details")
    tid = _latest_todo_id(handler)
    handler.edit(id=tid, mode="replace", text="new title")
    assert [
        (c.chunk_kind, c.text) for c in handler.store.chunks.list_chunks_for_ref(tid)
    ] == [("todo_body", "real details")]


def test_edit_empty_body_survives_dispatch(
    handler: TodoHandler, runtime_with_store: PrecisRuntime
) -> None:
    """gr515178: ``body=''`` over the MCP verb must reach the handler
    intact — clients have mangled empty strings before (gr503460), so
    the clear is driven end to end through tools.core.edit."""
    from precis.tools import core as tools_core

    handler.put(text="finish the report", body="details to drop")
    tid = _latest_todo_id(handler)
    tools_core._runtime = runtime_with_store
    try:
        out = tools_core.edit(kind="todo", id=tid, mode="replace", body="")
    finally:
        tools_core._runtime = None
    assert "cleared" in str(out)
    assert [c.chunk_kind for c in handler.store.chunks.list_chunks_for_ref(tid)] == []


def test_edit_requires_text_or_body(handler: TodoHandler) -> None:
    handler.put(text="finish the report")
    tid = _latest_todo_id(handler)
    with pytest.raises(BadInput, match="requires text= and/or body="):
        handler.edit(id=tid, mode="replace")


# ── edit: meta={'llm_tier': None} parks a leaf (gr439934) ────────────


def test_edit_meta_llm_tier_none_unsets_it(handler: TodoHandler) -> None:
    """A parented leaf auto-stamps ``meta.llm_tier='opus'`` on create
    (arms dispatch's plan_tick). The create-ack hint says
    ``meta={'llm_tier': None}`` parks it — that write must actually
    succeed and must delete the key, not merge a JSON ``null`` (which
    would still satisfy dispatch's ``meta ? 'llm_tier'`` check)."""
    root = handler.put(text="Build the platform.")
    root_id = handler.store.list_refs(kind="todo", limit=1)[0].id
    assert root.ref_id == root_id
    leaf = handler.put(text="Write the first paper.", parent_id=root_id)
    leaf_id = leaf.ref_id
    assert leaf_id is not None
    ref = handler.store.get_ref(kind="todo", id=leaf_id)
    assert ref is not None
    assert ref.meta.get("llm_tier") == "opus"

    handler.edit(id=leaf_id, meta={"llm_tier": None})

    ref = handler.store.get_ref(kind="todo", id=leaf_id)
    assert ref is not None
    assert "llm_tier" not in ref.meta


def test_edit_meta_rejects_shapes_other_than_llm_tier_none(
    handler: TodoHandler,
) -> None:
    handler.put(text="a leaf")
    tid = _latest_todo_id(handler)
    with pytest.raises(BadInput, match="only accepts"):
        handler.edit(id=tid, meta={"llm_tier": "opus"})
    with pytest.raises(BadInput, match="only accepts"):
        handler.edit(id=tid, meta={"rotation_root": True})


def test_dispatch_edit_meta_llm_tier_none_parks(
    handler: TodoHandler, runtime_with_store: PrecisRuntime
) -> None:
    """gr639083: the create-ack's advertised park call works over the
    dispatch door — ``edit(kind='todo', id=N, meta={'llm_tier': None})``
    must reach ``TodoHandler.edit`` through the extras flatten and the
    mode gate, not bounce off either."""
    root = handler.put(text="Build the platform.")
    root_id = handler.store.list_refs(kind="todo", limit=1)[0].id
    assert root.ref_id == root_id
    leaf = handler.put(text="Write the first paper.", parent_id=root_id)
    leaf_id = leaf.ref_id
    assert leaf_id is not None

    out = runtime_with_store.dispatch(
        "edit", {"kind": "todo", "id": leaf_id, "meta": {"llm_tier": None}}
    )

    assert "[error:" not in out
    ref = handler.store.get_ref(kind="todo", id=leaf_id)
    assert ref is not None and "llm_tier" not in ref.meta


# ── tag: meta={'llm_tier': None} clears the tier (gr639083) ──────────


def test_tag_meta_llm_tier_none_unsets_it(handler: TodoHandler) -> None:
    """gr639083: ``tag(meta={'llm_tier': None})`` is the same park the
    put-side opt-out spells — it must DELETE the key (a merged JSON
    ``null`` still satisfies dispatch's ``meta ? 'llm_tier'`` existence
    check), not refuse ``None`` as an unknown tier."""
    root = handler.put(text="Build the platform.")
    root_id = handler.store.list_refs(kind="todo", limit=1)[0].id
    assert root.ref_id == root_id
    leaf = handler.put(text="Write the first paper.", parent_id=root_id)
    leaf_id = leaf.ref_id
    assert leaf_id is not None
    ref = handler.store.get_ref(kind="todo", id=leaf_id)
    assert ref is not None and ref.meta.get("llm_tier") == "opus"

    r = handler.tag(id=leaf_id, meta={"llm_tier": None})

    assert "llm_tier" in r.body
    ref = handler.store.get_ref(kind="todo", id=leaf_id)
    assert ref is not None and "llm_tier" not in ref.meta


def test_tag_meta_llm_tier_none_clears_alongside_other_keys(
    handler: TodoHandler,
) -> None:
    """The None-clear composes with other promotable keys in one call:
    ``llm_tier`` is deleted, the rest still merge via stamp_ref_meta."""
    root = handler.put(text="Build the platform.")
    root_id = handler.store.list_refs(kind="todo", limit=1)[0].id
    assert root.ref_id == root_id
    leaf = handler.put(text="Write the first paper.", parent_id=root_id)
    leaf_id = leaf.ref_id
    assert leaf_id is not None

    handler.tag(id=leaf_id, meta={"llm_tier": None, "budget_usd": 2.0})

    ref = handler.store.get_ref(kind="todo", id=leaf_id)
    assert ref is not None
    assert "llm_tier" not in ref.meta
    assert ref.meta.get("budget_usd") == 2.0


def test_tag_meta_llm_tier_none_noop_on_unstamped(handler: TodoHandler) -> None:
    """Parking a leaf that never carried the key is a no-op, not an
    error — same idempotent contract as the edit-side park."""
    handler.put(text="a plain leaf")
    tid = _latest_todo_id(handler)
    r = handler.tag(id=tid, meta={"llm_tier": None})
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None and "llm_tier" not in ref.meta
    assert "llm_tier" in r.body


def test_tag_meta_llm_tier_still_validates_values(
    handler: TodoHandler,
) -> None:
    """None is the only non-vocab value tag() takes — a typo'd tier
    still refuses at write time."""
    handler.put(text="a leaf")
    tid = _latest_todo_id(handler)
    with pytest.raises(BadInput, match="unknown tier"):
        handler.tag(id=tid, meta={"llm_tier": "opos"})
    r = handler.tag(id=tid, meta={"llm_tier": "sonnet"})
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None and ref.meta.get("llm_tier") == "sonnet"
    assert "llm_tier" in r.body or "meta=" in r.body


# ── put: manual=True skips the parented default stamp (gr660003) ────


def test_put_parented_manual_true_skips_default_tier_stamp(
    handler: TodoHandler,
) -> None:
    """gr660003: a hand-written backlog/review item minted under a parent
    with ``manual=True`` must NOT get the parented default
    ``meta.llm_tier='opus'`` — without the flag such an item is armed for a
    billed plan_tick the operator never meant to run. The ack announces the
    suppression so an unstamped parented leaf is never mistaken for a
    forgotten auto-run signal."""
    root = handler.put(text="Build the platform.")
    root_id = handler.store.list_refs(kind="todo", limit=1)[0].id
    assert root.ref_id == root_id

    r = handler.put(
        text="Backlog: review the Fable cut by hand.", parent_id=root_id, manual=True
    )
    leaf_id = r.ref_id
    assert leaf_id is not None

    ref = handler.store.get_ref(kind="todo", id=leaf_id)
    assert ref is not None
    assert "llm_tier" not in ref.meta
    assert "manual=True: no meta.llm_tier stamped" in r.body
    # control: without the flag the parented default still arms opus
    armed = handler.put(text="armed child", parent_id=root_id)
    armed_id = armed.ref_id
    assert armed_id is not None
    armed_ref = handler.store.get_ref(kind="todo", id=armed_id)
    assert armed_ref is not None and armed_ref.meta.get("llm_tier") == "opus"


def test_put_parented_manual_true_keeps_an_explicit_tier(
    handler: TodoHandler,
) -> None:
    """``manual=True`` only suppresses the *default* stamp — a caller who
    names an explicit tier in the same call keeps it (the flag is not an
    error, and the declared kwarg-beats-bag precedent holds). And since
    the leaf IS armed, the ack must not claim the suppression receipt —
    a "will not auto-run" line here would be a false write receipt on a
    leaf that will dispatch (td660679 review)."""
    root = handler.put(text="Build the platform.")
    root_id = handler.store.list_refs(kind="todo", limit=1)[0].id

    r = handler.put(
        text="review on the cheap tier",
        parent_id=root_id,
        manual=True,
        meta={"llm_tier": "sonnet"},
    )

    rid = r.ref_id
    assert rid is not None
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None and ref.meta.get("llm_tier") == "sonnet"
    assert "no meta.llm_tier stamped" not in r.body
    assert "will not auto-run" not in r.body


def test_put_parented_manual_true_with_executor_gets_no_inert_ack(
    handler: TodoHandler,
) -> None:
    """The same false-receipt hole via ``meta.executor`` (td660679):
    the leaf dispatches through the executor path regardless of the
    suppressed default stamp, so the ack earns no "will not auto-run"
    claim."""
    root = handler.put(text="Build the platform.")
    root_id = handler.store.list_refs(kind="todo", limit=1)[0].id

    r = handler.put(
        text="hand it to the inproc runner",
        parent_id=root_id,
        manual=True,
        executor="claude_inproc",
    )

    rid = r.ref_id
    assert rid is not None
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None and ref.meta.get("executor") == "claude_inproc"
    assert "llm_tier" not in ref.meta
    assert "no meta.llm_tier stamped" not in r.body
    assert "will not auto-run" not in r.body


def test_put_manual_on_comment_append_refused(handler: TodoHandler) -> None:
    """``manual=`` is a create-only kwarg: a comment-append put (id=N +
    text=) carrying it keeps the old refusal instead of silently dropping
    the flag."""
    handler.put(text="a leaf")
    tid = _latest_todo_id(handler)
    with pytest.raises(BadInput, match="not supported"):
        handler.put(id=tid, text="a comment", manual=True)


# ── edit: meta={'params': ...} retunes a recurring in place (gr504853) ──


def _put_recurring(handler: TodoHandler) -> int:
    r = handler.put(
        text="poll the feed",
        meta={
            "schedule": {"every": "1h"},
            "job_type": "news_poll",
            "params": {"tick": 1},
        },
    )
    assert r.ref_id is not None
    return r.ref_id


def test_edit_meta_params_replaces_and_audits(handler: TodoHandler) -> None:
    tid = _put_recurring(handler)
    r = handler.edit(id=tid, meta={"params": {"tick": 3}})
    assert "meta.params (replaced)" in r.body
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert ref.meta.get("params") == {"tick": 3}
    # The audit row carries old/new so view='log' shows the retune.
    (ev,) = handler.store.events_for(tid, source="agent", event="meta_patched")
    assert ev.payload["old"] == {"params": {"tick": 1}}
    assert ev.payload["new"] == {"params": {"tick": 3}}
    log = handler.get(id=tid, view="log").body
    assert "meta_patched" in log


def test_edit_meta_params_whole_subtree_replace(handler: TodoHandler) -> None:
    """A key dropped from the patch is gone — no deep-merge ghosts riding
    the next spawned tick."""
    tid = _put_recurring(handler)
    handler.edit(id=tid, meta={"params": {"other": 9}})
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert ref.meta.get("params") == {"other": 9}


def test_edit_meta_params_none_clears(handler: TodoHandler) -> None:
    tid = _put_recurring(handler)
    r = handler.edit(id=tid, meta={"params": None})
    assert "meta.params (cleared)" in r.body
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert "params" not in ref.meta


def test_edit_meta_params_rejects_non_dict(handler: TodoHandler) -> None:
    tid = _put_recurring(handler)
    with pytest.raises(BadInput, match="must be a dict"):
        handler.edit(id=tid, meta={"params": "tick: 3"})
    with pytest.raises(BadInput, match="only accepts"):
        handler.edit(id=tid, meta={"deliver": {"target": "conv:x"}})


def test_edit_meta_params_dry_run_writes_nothing(handler: TodoHandler) -> None:
    tid = _put_recurring(handler)
    r = handler.edit(id=tid, meta={"params": {"tick": 3}}, dry_run=True)
    assert "meta.params would be replaced" in r.body
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert ref.meta.get("params") == {"tick": 1}
    assert handler.store.events_for(tid, source="agent", event="meta_patched") == []


def test_edit_meta_params_combines_with_llm_tier_park(
    handler: TodoHandler,
) -> None:
    tid = _put_recurring(handler)
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None and ref.meta is not None
    handler.store.stamp_ref_meta(tid, {"llm_tier": "opus"})
    r = handler.edit(id=tid, meta={"llm_tier": None, "params": {"tick": 3}})
    assert "meta.llm_tier (unset, parked)" in r.body
    assert "meta.params (replaced)" in r.body
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert "llm_tier" not in ref.meta
    assert ref.meta.get("params") == {"tick": 3}


def test_edit_meta_params_recurring_is_owner_only(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recurring's params are the schedule's owner-only gradient —
    a worker retunes nothing. Plain (non-recurring) executor todos stay
    open to workers, the same as minting params at put()."""
    tid = _put_recurring(handler)
    monkeypatch.setenv("PRECIS_SOURCE", "asa-worker")
    with pytest.raises(BadInput, match="owner-only"):
        handler.edit(id=tid, meta={"params": {"tick": 3}})
    plain = handler.put(text="plain leaf", meta={"params": {"tick": 1}})
    assert plain.ref_id is not None
    handler.edit(id=plain.ref_id, meta={"params": {"tick": 2}})
    ref = handler.store.get_ref(kind="todo", id=plain.ref_id)
    assert ref is not None
    assert ref.meta.get("params") == {"tick": 2}


# ── edit: mode='gate' fills a pending sha-in-prod gate (gr597921) ─────


def _put_sha_gate(handler: TodoHandler, sha: str = "0000000") -> int:
    r = handler.put(
        text="Wait for the fix to reach prod",
        meta={"gate": {"kind": "sha-in-prod", "args": {"sha": sha}}},
    )
    assert r.ref_id is not None
    return r.ref_id


def _comment_texts(handler: TodoHandler, tid: int) -> list[str]:
    return [c.text for c in handler.store.chunks.list_chunks_for_ref(tid)]


def test_edit_gate_fills_placeholder_sha(handler: TodoHandler) -> None:
    """The gripe's core door: the lander's post-land write over MCP."""
    tid = _put_sha_gate(handler)
    r = handler.edit(id=tid, mode="gate", sha="abc1234")
    assert f"gate td{tid}: sha-in-prod sha set to abc1234" in r.body
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert ref.meta["gate"]["args"]["sha"] == "abc1234"
    # The ``sha: <sha>`` audit comment the lander would have written.
    assert "sha: abc1234" in _comment_texts(handler, tid)
    (ev,) = handler.store.events_for(tid, source="agent", event="meta_patched")
    assert ev.payload["new"]["gate"]["args"]["sha"] == "abc1234"


def test_edit_gate_landed_by_names_the_build(handler: TodoHandler) -> None:
    tid = _put_sha_gate(handler)
    handler.edit(id=tid, mode="gate", sha="abc1234", landed_by="td99")
    assert "sha: abc1234 — landed by td99" in _comment_texts(handler, tid)
    tid2 = _put_sha_gate(handler)
    handler.edit(id=tid2, mode="gate", sha="def5678", landed_by=42)
    assert "sha: def5678 — landed by td42" in _comment_texts(handler, tid2)


def test_edit_gate_requires_a_valid_sha(handler: TodoHandler) -> None:
    tid = _put_sha_gate(handler)
    with pytest.raises(BadInput, match='requires "sha"'):
        handler.edit(id=tid, mode="gate")
    with pytest.raises(BadInput, match='requires "sha"'):
        handler.edit(id=tid, mode="gate", sha="not-hex!")
    with pytest.raises(BadInput, match='requires "sha"'):
        handler.edit(id=tid, mode="gate", sha="abc")  # too short


def test_edit_gate_refuses_the_placeholder_itself(handler: TodoHandler) -> None:
    tid = _put_sha_gate(handler)
    with pytest.raises(BadInput, match="placeholder"):
        handler.edit(id=tid, mode="gate", sha="0000000")


def test_edit_gate_refuses_a_non_gate_todo(handler: TodoHandler) -> None:
    handler.put(text="plain todo")
    tid = _latest_todo_id(handler)
    with pytest.raises(BadInput, match="not a sha-in-prod gate"):
        handler.edit(id=tid, mode="gate", sha="abc1234")


def test_edit_gate_refuses_an_answer_gate(handler: TodoHandler) -> None:
    r = handler.put(text="answer gate", meta={"gate": {"kind": "answer"}})
    assert r.ref_id is not None
    with pytest.raises(BadInput, match="not a sha-in-prod gate"):
        handler.edit(id=r.ref_id, mode="gate", sha="abc1234")


def test_edit_gate_refuses_a_filled_sha(handler: TodoHandler) -> None:
    """Restricted to the placeholder — never a rewrite of a set sha."""
    tid = _put_sha_gate(handler, sha="aaaaaaa")
    with pytest.raises(BadInput, match="already holds"):
        handler.edit(id=tid, mode="gate", sha="abc1234")
    # The same sha again is an idempotent ack, not a refusal.
    r = handler.edit(id=tid, mode="gate", sha="AAAAAAA")
    assert "already" in r.body


def test_edit_gate_dry_run_writes_nothing(handler: TodoHandler) -> None:
    tid = _put_sha_gate(handler)
    r = handler.edit(id=tid, mode="gate", sha="abc1234", dry_run=True)
    assert "would set" in r.body
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert ref.meta["gate"]["args"]["sha"] == "0000000"
    assert _comment_texts(handler, tid) == []


def test_edit_gate_rejects_prose_and_anchor_kwargs(handler: TodoHandler) -> None:
    tid = _put_sha_gate(handler)
    for kw in ({"text": "x"}, {"body": "x"}, {"meta": {"op": "y"}}, {"find": "x"}):
        with pytest.raises(BadInput, match='takes "sha"'):
            handler.edit(id=tid, mode="gate", sha="abc1234", **kw)


def test_edit_gate_kwargs_refused_without_the_mode(handler: TodoHandler) -> None:
    handler.put(text="plain todo")
    tid = _latest_todo_id(handler)
    with pytest.raises(BadInput, match="mode='gate'"):
        handler.edit(id=tid, mode="replace", sha="abc1234")
    with pytest.raises(BadInput, match="mode='gate'"):
        handler.edit(id=tid, mode="replace", landed_by="td1")


def test_edit_gate_survives_dispatch(
    handler: TodoHandler, runtime_with_store: PrecisRuntime
) -> None:
    """``args={'sha': ...}`` flattens to the ``sha=`` kwarg through the
    extras gate — the call shape gr597921 names."""
    tid = _put_sha_gate(handler)
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "todo",
            "id": tid,
            "mode": "gate",
            "__extras__": {"sha": "abc1234", "landed_by": "td7"},
        },
    )
    assert "[error" not in out, out
    assert f"gate td{tid}" in out
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert ref.meta["gate"]["args"]["sha"] == "abc1234"


def test_edit_gate_comment_failure_rolls_the_fill_back(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fill and its audit comment are one transaction: a comment
    failure leaves the gate at the placeholder, so the retry writes both
    halves instead of skipping the comment on an already-filled gate."""
    tid = _put_sha_gate(handler)
    calls = {"n": 0}
    orig = tl.append_comment

    def _flaky(*a: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("comment insert failed")
        return orig(*a, **kw)

    monkeypatch.setattr(tl, "append_comment", _flaky)
    with pytest.raises(RuntimeError, match="comment insert failed"):
        handler.edit(id=tid, mode="gate", sha="abc1234")
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert ref.meta["gate"]["args"]["sha"] == "0000000"
    assert _comment_texts(handler, tid) == []
    assert not handler.store.events_for(tid, source="agent", event="meta_patched")
    # The retry still finds the placeholder and writes both halves.
    r = handler.edit(id=tid, mode="gate", sha="abc1234")
    assert f"gate td{tid}: sha-in-prod sha set to abc1234" in r.body
    assert "sha: abc1234" in _comment_texts(handler, tid)


def test_edit_gate_rechecks_the_placeholder_under_the_lock(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fill committed between the placeholder check and the row lock is
    rechecked on the locked row — refused, never overwritten."""
    tid = _put_sha_gate(handler)
    orig_resolve = handler._resolve_live_ref

    def _racing_resolve(ref_id: int) -> Any:
        ref = orig_resolve(ref_id)
        # A concurrent fill lands after this call resolved the ref but
        # before its FOR UPDATE recheck.
        handler.store.stamp_ref_meta(
            tid,
            {"gate": {"kind": "sha-in-prod", "args": {"sha": "bbbbbbb"}}},
        )
        return ref

    monkeypatch.setattr(handler, "_resolve_live_ref", _racing_resolve)
    with pytest.raises(BadInput, match="already holds sha 'bbbbbbb'"):
        handler.edit(id=tid, mode="gate", sha="abc1234")
    ref = handler.store.get_ref(kind="todo", id=tid)
    assert ref is not None
    assert ref.meta["gate"]["args"]["sha"] == "bbbbbbb"
    assert _comment_texts(handler, tid) == []


def test_edit_gate_concurrent_same_sha_acks(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recheck under the lock sees its own sha — the losing call's ack
    is idempotent, not a refusal."""
    tid = _put_sha_gate(handler)
    orig_resolve = handler._resolve_live_ref

    def _racing_resolve(ref_id: int) -> Any:
        ref = orig_resolve(ref_id)
        handler.store.stamp_ref_meta(
            tid,
            {"gate": {"kind": "sha-in-prod", "args": {"sha": "abc1234"}}},
        )
        return ref

    monkeypatch.setattr(handler, "_resolve_live_ref", _racing_resolve)
    r = handler.edit(id=tid, mode="gate", sha="abc1234")
    assert f"gate td{tid}: sha-in-prod sha already abc1234" in r.body


# ── put: status transitions ──────────────────────────────────────────


def test_status_done_replaces_open(handler: TodoHandler) -> None:
    """STATUS: is a closed prefix → setting STATUS:done must drop STATUS:open."""
    r = handler.put(text="task")
    todo_id = _id_of(r)
    handler.tag(id=todo_id, add=["STATUS:done"])
    tags = {str(t) for t in handler.store.tags_for(todo_id)}
    assert "STATUS:done" in tags
    assert "STATUS:open" not in tags


def test_can_transition_to_doing(handler: TodoHandler) -> None:
    r = handler.put(text="task")
    todo_id = _id_of(r)
    handler.tag(id=todo_id, add=["STATUS:doing"])
    tags = {str(t) for t in handler.store.tags_for(todo_id)}
    assert "STATUS:doing" in tags


# ── tag(): remove UX (gr192827 item 10) ────────────────────────────────


def test_tag_remove_accepts_displayed_open_prefix(handler: TodoHandler) -> None:
    """A ``child-failed:<job>`` bubble displays as ``OPEN:child-failed:<job>``
    everywhere (nursery digest, draft WIP hints, DB namespace column), but
    the wire form never carries the ``OPEN:`` sentinel — it used to reject
    ``remove=['OPEN:child-failed:N']`` as an unregistered closed axis.
    ``tag(remove=...)`` must accept the displayed form too."""
    r = handler.put(text="task")
    todo_id = _id_of(r)
    handler.tag(id=todo_id, add=["child-failed:999"])
    assert "child-failed:999" in {str(t) for t in handler.store.tags_for(todo_id)}

    handler.tag(id=todo_id, remove=["OPEN:child-failed:999"])
    assert "child-failed:999" not in {str(t) for t in handler.store.tags_for(todo_id)}


def test_tag_remove_response_says_untagged(handler: TodoHandler) -> None:
    """A pure removal reports "untagged", distinct from an add's
    "tagged" — the old response read "tagged todo id=N" for both."""
    r = handler.put(text="task", tags=["topic:x"])
    todo_id = _id_of(r)
    resp = handler.tag(id=todo_id, remove=["topic:x"])
    assert resp.body.startswith("untagged ")


def test_tag_add_and_remove_together_names_both_verbs(handler: TodoHandler) -> None:
    r = handler.put(text="task", tags=["topic:x"])
    todo_id = _id_of(r)
    resp = handler.tag(id=todo_id, add=["topic:y"], remove=["topic:x"])
    assert "tagged" in resp.body
    assert "untagged" in resp.body


def test_tag_remove_noop_reports_no_such_tag(handler: TodoHandler) -> None:
    """Removing a tag that isn't present must not report blanket success
    — a bulk cleanup driven by the response shape needs to see that
    nothing actually changed."""
    r = handler.put(text="task")
    todo_id = _id_of(r)
    resp = handler.tag(id=todo_id, remove=["topic:never-set"])
    assert "no such tag" in resp.body
    assert "no change" in resp.body


def test_tag_status_flip_reports_truthfully(handler: TodoHandler) -> None:
    """gr293293: add=['STATUS:done'], remove=['STATUS:open'] both apply
    (the add's replace_prefix clears STATUS:open before the remove= loop
    runs), but the old response read "tagged todo id=N (no such tag,
    unchanged: STATUS:open)" — actively lying about the remove= half of a
    call that fully succeeded. Pins the honest wording."""
    r = handler.put(text="task")  # default_tags_on_create seeds STATUS:open
    todo_id = _id_of(r)
    resp = handler.tag(id=todo_id, add=["STATUS:done"], remove=["STATUS:open"])
    assert resp.body == (
        f"tagged/untagged todo id={todo_id} (replaced STATUS:open -> STATUS:done) "
        "(already cleared by the add=: STATUS:open)"
    )
    assert "no such tag" not in resp.body
    tags = {str(t) for t in handler.store.tags_for(todo_id)}
    assert "STATUS:done" in tags
    assert "STATUS:open" not in tags


def test_tag_status_flip_genuine_noop_still_reports_no_such_tag(
    handler: TodoHandler,
) -> None:
    """Same add=/remove= shape, but the remove= tag was never present
    (typo'd STATUS value the ref never carried) — must still read as a
    genuine no-op, not get swept into the subsumed bucket."""
    r = handler.put(text="task")  # seeds STATUS:open, not STATUS:blocked
    todo_id = _id_of(r)
    resp = handler.tag(id=todo_id, add=["STATUS:done"], remove=["STATUS:blocked"])
    assert resp.body == (
        f"tagged todo id={todo_id} (replaced STATUS:open -> STATUS:done) "
        "(no such tag, unchanged: STATUS:blocked)"
    )
    assert "already cleared" not in resp.body


# ── get: single + list views ─────────────────────────────────────────


def test_get_single(handler: TodoHandler) -> None:
    r = handler.put(text="finish the report")
    todo_id = _id_of(r)
    out = handler.get(id=todo_id)
    assert "finish the report" in out.body
    assert "STATUS:open" in out.body  # tags rendered


def test_get_missing_raises_not_found(handler: TodoHandler) -> None:
    with pytest.raises(NotFound, match="todo id=99999 not found"):
        handler.get(id=99999)


def test_get_absent_id_offers_recent_and_search(handler: TodoHandler) -> None:
    """gr593339: a truly-absent id keeps the plain ``NotFound`` head
    but the ``next=`` now leads with the ``/recent`` listing — the
    zero-input enumeration a caller holding a stale id needs —
    alongside the semantic-search door."""
    with pytest.raises(NotFound) as ei:
        handler.get(id=99999)
    nxt = str(ei.value.next)
    assert 'get {"path": "todo/get", "id": "/recent"}' in nxt
    assert 'search {"t": "todo"' in nxt


def test_get_foreign_id_names_the_real_kind(handler: TodoHandler) -> None:
    """gr593339: ids share one global ref space — a bare ``get`` on a
    *live ref of another kind* read as a bare "not found", so the
    caller repeated the identical call after the error. The miss now
    names the real kind and hands back the working get for it."""
    mem = handler.store.insert_ref(kind="memory", slug=None, title="m")
    with pytest.raises(NotFound) as ei:
        handler.get(id=mem.id)
    assert "not found" in ei.value.cause
    assert "'memory'" in ei.value.cause
    nxt = str(ei.value.next)
    assert f"{render_verb('get', 'memory', id=mem.id)}" in nxt


def test_get_foreign_tombstone_raises_gone(handler: TodoHandler) -> None:
    """A soft-deleted ref of another kind is ``Gone`` — it existed and
    was deleted — with the ``view='retired'`` tombstone read as the
    door, matching the same-kind soft-delete envelope split."""
    mem = handler.store.insert_ref(kind="memory", slug=None, title="m")
    handler.store.retire_ref(mem.id)
    with pytest.raises(Gone) as ei:
        handler.get(id=mem.id)
    assert "soft-deleted" in ei.value.cause
    assert "'memory'" in ei.value.cause
    assert render_verb("get", "memory", id=mem.id, view="retired") in str(ei.value.next)


def test_tree_view_miss_names_the_real_kind(handler: TodoHandler) -> None:
    """``view='tree'`` shared the bare "todo id=N not found" head —
    the same miss classifier applies there (foreign id named, absent
    id pointed at ``/recent`` + search)."""
    mem = handler.store.insert_ref(kind="memory", slug=None, title="m")
    with pytest.raises(NotFound) as ei:
        handler.get(id=mem.id, view="tree")
    assert "'memory'" in ei.value.cause
    with pytest.raises(NotFound) as ei2:
        handler.get(id=99999, view="tree")
    assert 'get {"path": "todo/get", "id": "/recent"}' in str(ei2.value.next)


# ── get: args={'wait': <seconds>} (gr570506) ────────────────────────


def test_get_wait_on_a_terminal_todo_returns_its_status(
    handler: TodoHandler,
) -> None:
    """gr570506: ``args={'wait': s}`` is the pull-only submitter's
    notification — a todo already terminal answers at once with a
    ``wait:`` reading naming the status it reached, then the card."""
    r = handler.put(text="finish the report")
    assert r.ref_id is not None
    handler.tag(id=r.ref_id, add=["STATUS:done"])
    out = handler.get(id=r.ref_id, wait=60)
    assert f"wait: td{r.ref_id} reached STATUS:done" in out.body
    assert "finish the report" in out.body


def test_get_wait_blocks_until_the_status_turns_terminal(
    handler: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node that closes mid-wait is caught on a later poll — the wait
    is the whole point (the factory has no push to the submitter)."""
    monkeypatch.setattr(todo_mod, "_WAIT_POLL_S", 0.05)
    r = handler.put(text="finish the report")
    assert r.ref_id is not None
    tid = r.ref_id
    closer = threading.Timer(0.1, lambda: handler.tag(id=tid, add=["STATUS:done"]))
    closer.start()
    try:
        out = handler.get(id=tid, wait=10)
    finally:
        closer.join()
    assert f"wait: td{tid} reached STATUS:done" in out.body


def test_get_wait_times_out_with_a_reissue_hint(handler: TodoHandler) -> None:
    """A still-open todo waits out the budget, then says
    ``still STATUS:open`` and to re-issue — a reading, not an error."""
    r = handler.put(text="finish the report")
    assert r.ref_id is not None
    out = handler.get(id=r.ref_id, wait=0.2)
    assert f"wait: td{r.ref_id} still STATUS:open" in out.body
    assert "re-issue" in out.body


def test_get_wait_on_a_missing_todo_raises_not_found(
    handler: TodoHandler,
) -> None:
    """A gone id ends the wait at once and falls through to the usual
    ``NotFound`` — no polling a ref that isn't there."""
    with pytest.raises(NotFound):
        handler.get(id=99999, wait=10)


@pytest.mark.parametrize("bad", ["abc", "soon", object()])
def test_get_wait_refuses_a_non_number(handler: TodoHandler, bad: Any) -> None:
    r = handler.put(text="finish the report")
    with pytest.raises(BadInput, match="not a number of seconds"):
        handler.get(id=r.ref_id, wait=bad)


@pytest.mark.parametrize("bad", [0, -5, 3601, "7200"])
def test_get_wait_refuses_out_of_range_seconds(handler: TodoHandler, bad: Any) -> None:
    """The one-shot wait is capped at an hour; over the cap the caller
    re-issues."""
    r = handler.put(text="finish the report")
    with pytest.raises(BadInput, match="0 < seconds"):
        handler.get(id=r.ref_id, wait=bad)


def test_get_wait_needs_a_single_numeric_id(handler: TodoHandler) -> None:
    """``wait`` polls one ref's STATUS tag — a list view, a bare get and
    a multi-id get all refuse instead of waiting on the wrong thing."""
    with pytest.raises(BadInput, match="single numeric id"):
        handler.get(id="/recent", wait=10)
    with pytest.raises(BadInput, match="single numeric id"):
        handler.get(wait=10)
    r = handler.put(text="finish the report")
    assert r.ref_id is not None
    with pytest.raises(BadInput, match="single numeric id"):
        handler.get(id=[r.ref_id, r.ref_id + 1], wait=10)


def test_list_recent(handler: TodoHandler) -> None:
    handler.put(text="a")
    handler.put(text="b")
    handler.put(text="c")
    out = handler.get(id="/recent")
    assert "recent todo (3)" in out.body
    assert "a" in out.body and "b" in out.body and "c" in out.body


def test_list_open_filters_by_status(handler: TodoHandler) -> None:
    r1 = handler.put(text="open one")
    id1 = _id_of(r1)
    r2 = handler.put(text="finished one")
    id2 = _id_of(r2)
    handler.tag(id=id2, add=["STATUS:done"])

    out = handler.get(id="/open")
    assert "open one" in out.body
    assert "finished one" not in out.body
    assert str(id1) in out.body
    # The hint trailer references the operations available.
    assert "Next:" in out.body


def test_list_done_only_shows_done(handler: TodoHandler) -> None:
    r1 = handler.put(text="will-finish")
    r2 = handler.put(text="still-open")
    id1 = _id_of(r1)
    handler.tag(id=id1, add=["STATUS:done"])
    out = handler.get(id="/done")
    assert "will-finish" in out.body
    assert "still-open" not in out.body


def test_list_empty_status(handler: TodoHandler) -> None:
    out = handler.get(id="/done")
    assert "no todos" in out.body


def test_bare_get_lists_recent(handler: TodoHandler) -> None:
    handler.put(text="something")
    out = handler.get()
    assert "recent todo" in out.body


# ── delete ─────────────────────────────────────────────────────────


def test_delete(handler: TodoHandler) -> None:
    r = handler.put(text="ephemeral")
    todo_id = _id_of(r)
    handler.delete(id=todo_id)
    # MCP critic MINOR-C (round 1): soft-deleted refs raise ``Gone``
    # (distinct from ``NotFound`` for never-existed ids) so the LLM
    # can tell a tombstone from a typo.
    with pytest.raises(Gone, match="soft-deleted"):
        handler.get(id=todo_id)


def test_delete_cascades_to_descendant_todos(handler: TodoHandler) -> None:
    """Deleting a todo takes its live subtree with it — a child left
    under a deleted parent evades the nursery orphan walk (which needs
    a live parent chain) and rots forever as a stuck-doable leaf."""
    root_id = handler.put(text="root").ref_id
    child_id = handler.put(text="child").ref_id
    grandchild_id = handler.put(text="grandchild").ref_id
    bystander_id = handler.put(text="unrelated").ref_id
    assert root_id and child_id and grandchild_id and bystander_id
    handler.link(id=child_id, target=f"todo:{root_id}", rel="parent")
    handler.link(id=grandchild_id, target=f"todo:{child_id}", rel="parent")

    r = handler.delete(id=root_id)
    assert "+2 descendant todos" in r.body
    for gone_id in (root_id, child_id, grandchild_id):
        with pytest.raises(Gone, match="soft-deleted"):
            handler.get(id=gone_id)
    # An unrelated root is untouched.
    assert handler.get(id=bystander_id)


# ── search ─────────────────────────────────────────────────────────


def test_search(handler: TodoHandler) -> None:
    handler.put(text="upgrade the postgres server")
    handler.put(text="something completely different")
    r = handler.search(q="postgres")
    assert "postgres" in r.body
    assert "1 todo match" in r.body


def test_search_no_match(handler: TodoHandler) -> None:
    handler.put(text="hello")
    r = handler.search(q="frobnicate")
    assert "no todo entries match" in r.body


def test_open_search_excludes_retired_todo(
    handler: TodoHandler, runtime_with_store: PrecisRuntime
) -> None:
    """gr684306: retiring a todo leaves its open tag for audit."""
    live_id = handler.put(text="Keep estimating").ref_id
    retired_id = handler.put(text="Obsolete estimate").ref_id
    assert live_id is not None and retired_id is not None

    query = {"kind": "todo", "status": "open", "page_size": 20}
    before = runtime_with_store.dispatch("search", query.copy())
    assert f"td{live_id}" in before and f"td{retired_id}" in before

    handler.delete(id=retired_id)
    assert any(str(tag) == "STATUS:open" for tag in handler.store.tags_for(retired_id))
    with pytest.raises(Gone, match="soft-deleted"):
        handler.get(id=retired_id)

    after = runtime_with_store.dispatch("search", query.copy())
    assert f"td{live_id}" in after
    assert f"td{retired_id}" not in after


# ── Next: trailer hint round-trips ─────────────────────────────────────


def test_recent_list_hint_round_trips(handler: TodoHandler) -> None:
    """Base-class instance: the shared ``NumericRefHandler._list_view``'s
    ``/recent`` trailer used to advertise a bareword ``id=N`` — ships
    on EVERY numeric-ref kind's
    ``/recent`` list. It now interpolates the first listed row's real
    id (todo exercises the base-class fallback for 'recent')."""
    from tests.hintcheck import assert_hints_round_trip, parse_hint

    handler.put(text="first todo")
    handler.put(text="second todo")
    resp = handler.get(id="/recent")
    # ``/recent`` is most-recent-first — the top row is whatever
    # ``_list_view`` actually rendered, not necessarily the first put.
    top_row_id = handler.store.list_refs(kind="todo", limit=20)[0].id

    def dispatch(verb: str, kwargs: dict[str, Any]) -> object:
        kwargs = dict(kwargs)
        kwargs.pop("kind", None)
        return getattr(handler, verb)(**kwargs)

    hints = assert_hints_round_trip(resp.body, dispatch, whole_body=True)
    get_hints = [h for h in hints if parse_hint(h)[0] == "get"]
    assert get_hints, f'expected a get {{"path": "todo/get"}} hint: {hints!r}'
    assert _hint_id(get_hints[0]) == str(top_row_id)


def test_status_list_hints_round_trip(handler: TodoHandler) -> None:
    """``_render_status_list``'s two hints used to advertise a
    bareword ``id=N`` — a ``CommandParseError`` on copy-paste. Both
    now interpolate the first row's real id."""
    from tests.hintcheck import assert_hints_round_trip, parse_hint

    r = handler.put(text="an open todo")
    rid = r.ref_id
    resp = handler.get(id="/open")

    def dispatch(verb: str, kwargs: dict[str, Any]) -> object:
        kwargs = dict(kwargs)
        kwargs.pop("kind", None)
        return getattr(handler, verb)(**kwargs)

    hints = assert_hints_round_trip(resp.body, dispatch, whole_body=True)
    assert any(_hint_id(h) == str(rid) for h in hints), hints
    tag_hints = [h for h in hints if parse_hint(h)[0] == "tag"]
    assert tag_hints and _hint_id(tag_hints[0]) == str(rid)


def test_create_ack_states_minter_latency_only_for_executor_todos(
    handler: TodoHandler,
) -> None:
    """gr453861: the executor ack says the mint is minutes away."""
    plain = handler.put(text="plain todo")
    assert "minter" not in plain.body
    ex = handler.put(
        text="executor todo",
        meta={"executor": "claude_inproc", "job_type": "diagnose_gripe"},
    )
    assert "executor=claude_inproc" in ex.body
    assert "minter picks this up on its next pass" in ex.body
    assert "job-minted" in ex.body


def test_search_under_without_doable_names_the_combo(handler: TodoHandler) -> None:
    """M3 burn-down (gr494831): under= without view='doable' refuses."""
    import pytest

    from precis.errors import BadInput

    with pytest.raises(BadInput, match="requires view='doable'") as exc:
        handler.search(under=1)
    assert exc.value.next is not None
    assert 'search {"t": "todo", "view": "doable", "under": 1}' in str(exc.value.next)


def test_delete_without_id_names_search_then_delete(handler: TodoHandler) -> None:
    import pytest

    from precis.errors import BadInput

    with pytest.raises(BadInput, match="requires id=") as exc:
        handler.delete()
    assert exc.value.next is not None
    assert 'destroy {"path": "todo/delete", "id": ' in str(exc.value.next)


@pytest.mark.parametrize("nested", [False, True])
def test_search_ids_filters_to_listed_todos(handler: TodoHandler, nested: bool) -> None:
    first = handler.put(text="selected alpha", tags=["context:work"]).ref_id
    second = handler.put(text="selected beta").ref_id
    other = handler.put(text="unselected", tags=["context:work"]).ref_id
    assert first is not None and second is not None and other is not None
    selected: list[str | int] = [f"td{first}", second]
    kwargs: dict[str, Any] = (
        {"args": {"ids": selected}} if nested else {"ids": selected}
    )
    out = handler.search(tags=["context:work"], **kwargs)
    assert "selected alpha" in out.body
    assert "selected beta" not in out.body
    assert "unselected" not in out.body
    narrowed = handler.search(ids=selected, include_ref_ids=[second, other])
    assert "selected beta" in narrowed.body
    assert "selected alpha" not in narrowed.body
    assert "unselected" not in narrowed.body


# ── gr782951: chunk-pinned edges across body writes ──────────────────


def _todo_body_chunk_id(handler: TodoHandler, ref_id: int) -> int:
    with handler.store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s "
            "AND chunk_kind = 'todo_body'",
            (ref_id,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_edit_anchored_repoints_chunk_pinned_edge(
    handler: TodoHandler,
) -> None:
    """Review td784428: ``mode='find-replace'`` rewrites the
    ``todo_body`` chunk through the same DELETE + INSERT — the collision
    report must reach the ack, not drop silently (gr782951)."""
    handler.put(text="a task", body="alpha beta gamma")
    tid = _latest_todo_id(handler)
    src = handler.store.insert_ref(kind="paper", slug="gr782951-td-fr", title="s")
    handler.store.add_link(
        src_ref_id=src.id, dst_ref_id=tid, dst_pos=0, relation="derived-from"
    )

    resp = handler.edit(id=tid, mode="find-replace", find="beta", text="BETA")

    assert "re-pointed 1 pinned edge(s)" in resp.body
    with handler.store.pool.connection() as conn:
        link = conn.execute(
            "SELECT dst_chunk_id FROM links "
            "WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'derived-from'",
            (src.id, tid),
        ).fetchone()
    assert link is not None
    assert int(link[0]) == _todo_body_chunk_id(handler, tid)


def test_edit_dry_run_names_pinned_edge_rehome(
    handler: TodoHandler,
) -> None:
    """Review td784428: the ``edit`` preview names the re-home a plain
    'details body would be replaced' hides (gr782951)."""
    handler.put(text="a task", body="details here")
    tid = _latest_todo_id(handler)
    src = handler.store.insert_ref(kind="paper", slug="gr782951-td-dry", title="s")
    handler.store.add_link(
        src_ref_id=src.id, dst_ref_id=tid, dst_pos=0, relation="derived-from"
    )

    resp = handler.edit(id=tid, mode="replace", body="new details", dry_run=True)

    assert "details body would be replaced" in resp.body
    assert "1 would re-point onto the rewritten chunk" in resp.body


def test_edit_dry_run_names_pinned_edge_drop_on_clear(
    handler: TodoHandler,
) -> None:
    """Review td784428: previewing a body clear warns about the drop —
    a chunk-pinned edge de-grounds onto an identical ref-level edge and
    loses (with its evidence anchors), where the old preview said only
    'details body would be cleared'."""
    handler.put(text="a task", body="details to drop")
    tid = _latest_todo_id(handler)
    src = handler.store.insert_ref(kind="paper", slug="gr782951-td-clr", title="s")
    handler.store.add_link(src_ref_id=src.id, dst_ref_id=tid, relation="derived-from")
    handler.store.add_link(
        src_ref_id=src.id, dst_ref_id=tid, dst_pos=0, relation="derived-from"
    )

    resp = handler.edit(id=tid, mode="replace", body="", dry_run=True)

    assert "details body would be cleared" in resp.body
    assert "1 would drop — colliding with an identical ref-level edge" in resp.body


def test_edit_anchored_dry_run_names_pinned_edge(
    handler: TodoHandler,
) -> None:
    """The anchored preview carries the same disclosure: a bare diff
    never says an edge re-points (gr782951, review td784428)."""
    handler.put(text="a task", body="alpha beta gamma")
    tid = _latest_todo_id(handler)
    src = handler.store.insert_ref(kind="paper", slug="gr782951-td-adr", title="s")
    handler.store.add_link(
        src_ref_id=src.id, dst_ref_id=tid, dst_pos=0, relation="derived-from"
    )

    resp = handler.edit(
        id=tid, mode="find-replace", find="beta", text="BETA", dry_run=True
    )

    assert "chunk-pinned edges:" in resp.body
    assert "1 would re-point onto the rewritten chunk" in resp.body

"""Slice-1b auto-check tests: evaluators, poll-pass, timeout path.

Three layers:

* the evaluator registry's write-time validator
  (``validate_auto_check_spec``) catches typos and bad timeout shapes;
* each evaluator's positive and negative case;
* the poll pass flips ``STATUS:done`` on a true verdict and
  ``STATUS:auto-timeout`` when the spec's ``timeout_at`` has passed.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.todo import TodoHandler
from precis.store import Store
from precis.workers import auto_check
from precis.workers.auto_check import run_auto_check_pass
from precis.workers.auto_check_evaluators import (
    REGISTRY,
    derived_job_succeeded,
    discord_reply_received,
    paper_ingested,
    placement_legal,
    ref_done,
    route_complete,
    tag_present,
    time_past,
    validate_auto_check_spec,
)


@pytest.fixture
def handler(hub: Hub) -> TodoHandler:
    return TodoHandler(hub=hub)


def _id_of(body: str) -> int:
    m = re.search(r'"id": (\d+)', body)
    assert m is not None, body
    return int(m.group(1))


# ── validator ──────────────────────────────────────────────────────


def test_validate_rejects_non_dict() -> None:
    with pytest.raises(BadInput, match="must be a dict"):
        validate_auto_check_spec("not a dict")


def test_validate_rejects_unknown_type() -> None:
    with pytest.raises(BadInput, match="not a registered evaluator"):
        validate_auto_check_spec({"type": "frobnicate"})


def test_validate_accepts_known_type() -> None:
    validate_auto_check_spec({"type": "time_past", "at": "2099-01-01T00:00:00"})


def test_validate_rejects_bad_timeout_at() -> None:
    with pytest.raises(BadInput, match="timeout_at"):
        validate_auto_check_spec(
            {
                "type": "time_past",
                "at": "2099-01-01T00:00:00",
                "timeout_at": "not a date",
            }
        )


def test_validate_known_registry_keys() -> None:
    assert set(REGISTRY) == {
        "paper_ingested",
        "discord_reply_received",
        "time_past",
        "tag_present",
        "ref_done",
        "child_job_succeeded",
        "derived_job_succeeded",
        "all_child_findings_resolved",
        "placement_legal",
        "route_complete",
        "netlist_drc_clean",
        "checklist_clean",
    }


# ── put-time validation surfaces through TodoHandler ───────────────


def test_validate_paper_ingested_requires_identifier() -> None:
    # The shape an agent reaches for first (a paper ref id) is not an
    # identifier the evaluator can resolve — refuse it at write time
    # instead of raising on every runner pass (td338232).
    with pytest.raises(BadInput, match="needs an identifier"):
        validate_auto_check_spec({"type": "paper_ingested", "paper": "pa338225"})
    validate_auto_check_spec({"type": "paper_ingested", "doi": "10.1/x"})
    validate_auto_check_spec({"type": "paper_ingested", "arxiv": "2401.00001"})


def test_pass_parks_unevaluable_spec_once(store: Store) -> None:
    # A row written before the per-evaluator validator existed: the
    # runner must park it ONCE (auto-timeout + spec-error event), not
    # log an ERROR and retry it on every pass.
    ref = store.insert_ref(
        kind="todo",
        slug=None,
        title="wait for pa1",
        meta={"auto_check": {"type": "paper_ingested", "paper": "pa1"}},
    )
    result = run_auto_check_pass(store, limit=50)
    assert result.failed >= 1
    tags = {str(t) for t in store.tags_for(ref.id)}
    assert "STATUS:auto-timeout" in tags
    events = [e for e in store.events_for(ref.id) if e.event == "spec-error"]
    assert len(events) == 1
    # Parked rows leave the candidate set: a second pass is a no-op.
    run_auto_check_pass(store, limit=50)
    events = [e for e in store.events_for(ref.id) if e.event == "spec-error"]
    assert len(events) == 1


def test_put_with_unknown_auto_check_type_rejected(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="not a registered evaluator"):
        handler.put(
            text="bad spec",
            meta={"auto_check": {"type": "doesnotexist"}},
        )


def test_put_with_valid_auto_check_stores_meta(handler: TodoHandler) -> None:
    r = handler.put(
        text="wait on something",
        meta={
            "auto_check": {
                "type": "time_past",
                "at": "2099-01-01T00:00:00+00:00",
            }
        },
    )
    rid = _id_of(r.body)
    ref = handler.store.get_ref(kind="todo", id=rid)
    assert ref is not None
    assert ref.meta.get("auto_check", {}).get("type") == "time_past"


# ── derived_job_succeeded + compute-lane failure bubble ──


def _requested_job(store: Store, *, status: str) -> tuple[int, int]:
    """A structure artifact owning a ``struct_relax`` job at ``status``, plus a
    todo that ``requested`` it. Returns ``(todo_id, job_id)``. Built with raw
    store inserts so the test doesn't drag in the ssh_node executor."""
    from precis.store.types import Tag

    art = store.insert_ref(kind="structure", slug="pd-req", title="pd", meta={})
    todo = store.insert_ref(kind="todo", slug=None, title="wants relax", meta={})
    job = store.insert_ref(
        kind="job",
        slug=None,
        title="struct_relax",
        meta={"job_type": "struct_relax"},
        parent_id=art.id,
    )
    store.add_tag(
        job.id, Tag.parse_strict(f"STATUS:{status}", kind="job"), set_by="agent"
    )
    store.add_link(src_ref_id=todo.id, dst_ref_id=job.id, relation="requested")
    return todo.id, job.id


def test_derived_job_succeeded_waits_then_resolves(store: Store) -> None:
    from precis.store.types import Tag

    todo_id, job_id = _requested_job(store, status="running")
    spec = {"type": "derived_job_succeeded"}
    # Not yet — the requested job is still running.
    assert derived_job_succeeded.evaluate(store, spec, ref_id=todo_id) is False
    # It converges: flip the job to succeeded.
    store.add_tag(
        job_id,
        Tag.parse_strict("STATUS:succeeded", kind="job"),
        set_by="agent",
        replace_prefix=True,
    )
    assert derived_job_succeeded.evaluate(store, spec, ref_id=todo_id) is True


def test_derived_job_succeeded_ignores_unrelated_jobs(store: Store) -> None:
    # A todo with no ``requested`` link never resolves off someone else's job.
    todo = store.insert_ref(kind="todo", slug=None, title="idle", meta={})
    spec = {"type": "derived_job_succeeded"}
    assert derived_job_succeeded.evaluate(store, spec, ref_id=todo.id) is False


def test_compute_lane_failure_bubbles_to_requester(store: Store) -> None:
    """A derived job parents on its artifact, so its failure has no todo to
    tag directly — the bubble follows the ``requested`` link to the requester."""
    from precis.utils.job_bubble import bubble_job_failure

    todo_id, job_id = _requested_job(store, status="failed")
    bubble_job_failure(store, job_id)
    tags = {str(t) for t in store.tags_for(todo_id)}
    assert f"child-failed:{job_id}" in tags


def test_compute_lane_failure_without_requester_is_noop(store: Store) -> None:
    """A pure direct-manipulation build (no requester todo) has nowhere to
    bubble — the failure just sits on the artifact's runs. No crash, no tag."""
    from precis.utils.job_bubble import bubble_job_failure

    art = store.insert_ref(kind="structure", slug="pd-noreq", title="pd", meta={})
    job = store.insert_ref(
        kind="job", slug=None, title="struct_relax", meta={}, parent_id=art.id
    )
    bubble_job_failure(store, job.id)  # must not raise
    assert not store.tags_for(art.id)


# ── time_past evaluator ────────────────────────────────────────────


def test_time_past_true_when_at_in_past(store: Store) -> None:
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert time_past.evaluate(store, {"type": "time_past", "at": past}) is True


def test_time_past_false_when_at_in_future(store: Store) -> None:
    future = (datetime.now(UTC) + timedelta(days=365)).isoformat()
    assert time_past.evaluate(store, {"type": "time_past", "at": future}) is False


def test_time_past_rejects_missing_at(store: Store) -> None:
    with pytest.raises(BadInput, match="time_past"):
        time_past.evaluate(store, {"type": "time_past"})


# ── tag_present evaluator ──────────────────────────────────────────


def test_tag_present_open_tag_match(handler: TodoHandler, store: Store) -> None:
    r = handler.put(text="t", tags=["topic:co2-capture"])
    rid = _id_of(r.body)
    assert (
        tag_present.evaluate(store, {"type": "tag_present", "tag": "topic:co2-capture"})
        is True
    )
    _ = rid


def test_tag_present_kind_narrowing(handler: TodoHandler, store: Store) -> None:
    handler.put(text="t", tags=["topic:beta"])
    # No paper carries the tag → False with kind='paper'.
    assert (
        tag_present.evaluate(
            store, {"type": "tag_present", "tag": "topic:beta", "kind": "paper"}
        )
        is False
    )
    # Match against the todo kind.
    assert (
        tag_present.evaluate(
            store, {"type": "tag_present", "tag": "topic:beta", "kind": "todo"}
        )
        is True
    )


def test_tag_present_false_when_no_match(store: Store) -> None:
    assert (
        tag_present.evaluate(
            store, {"type": "tag_present", "tag": "topic:no-such-thing"}
        )
        is False
    )


# ── ref_done evaluator ─────────────────────────────────────────────


@pytest.mark.parametrize("status", [None, "open", "done", "won't-do"])
def test_ref_done_checks_named_target(
    handler: TodoHandler, store: Store, status: str | None
) -> None:
    from precis.store.types import Tag

    target = store.insert_ref(kind="todo", slug=None, title="Target", meta={})
    if status is not None:
        store.add_tag(
            target.id, Tag.closed("STATUS", status), set_by="agent", replace_prefix=True
        )
    spec = {"type": "ref_done", "ref": f"td{target.id}"}
    waiting = handler.put(text="Wait for target", meta={"auto_check": spec})

    assert ref_done.evaluate(store, spec) is (status == "done")
    run_auto_check_pass(store, limit=auto_check._open_auto_check_total(store))
    expected = "STATUS:done" if status == "done" else "STATUS:open"
    assert expected in {str(tag) for tag in store.tags_for(_id_of(waiting.body))}


def test_ref_done_requires_handle() -> None:
    with pytest.raises(BadInput, match="needs a ref handle"):
        validate_auto_check_spec({"type": "ref_done"})


def test_ref_done_put_refuses_missing_target(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="must name a live record"):
        handler.put(
            text="Wait for missing target",
            meta={"auto_check": {"type": "ref_done", "ref": "gr999999999"}},
        )


# ── discord_reply_received evaluator ───────────────────────────────


def test_discord_reply_false_until_memory_tagged(store: Store) -> None:
    spec = {"type": "discord_reply_received", "ask_message_id": "999"}
    assert discord_reply_received.evaluate(store, spec) is False
    mem = store.insert_ref(kind="memory", slug=None, title="answer text", meta={})
    from precis.store.types import Tag

    store.add_tag(mem.id, Tag.open("replied-to:999"), set_by="agent")
    assert discord_reply_received.evaluate(store, spec) is True


# ── paper_ingested evaluator ───────────────────────────────────────


def test_paper_ingested_requires_chunk_embedding(store: Store) -> None:
    # Mint a stub paper with the DOI but no embedded chunk → False.
    paper = store.insert_ref(
        kind="paper", slug="test-2026", title="A test paper", meta={}
    )
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
            "VALUES (%s, %s, %s)",
            ("doi", "10.1234/test-paper", paper.id),
        )
        conn.commit()
    spec = {"type": "paper_ingested", "doi": "10.1234/test-paper"}
    assert paper_ingested.evaluate(store, spec) is False

    # Add a chunk with an embedding → True.
    with store.pool.connection() as conn:
        chunk_row = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
            "VALUES (%s, 0, 'paragraph', 'body') RETURNING chunk_id",
            (paper.id,),
        ).fetchone()
        assert chunk_row is not None
        # The embedders table seeds 'bge-m3' as the default; the FK
        # constraint rejects anything that isn't registered.
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, status) "
            "VALUES (%s, %s, 'ok')",
            (int(chunk_row[0]), "bge-m3"),
        )
        conn.commit()
    assert paper_ingested.evaluate(store, spec) is True


def test_paper_ingested_rejects_card_only_stub(store: Store) -> None:
    """gr338195/gr338551: a fetch-attempted stub must NOT satisfy the check.

    ``precis add --doi`` / chase mints a metadata-only stub whose *card*
    chunks (``ord < 0`` — title/abstract) get embedded independently of
    any real fetch. An embedded card must not flip a waiting todo done;
    only a body chunk (``ord >= 0``) counts as "ingested".
    """
    paper = store.insert_ref(
        kind="paper", slug="test-2026-stub", title="A stub paper", meta={}
    )
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
            "VALUES (%s, %s, %s)",
            ("doi", "10.1234/stub-paper", paper.id),
        )
        chunk_row = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
            "VALUES (%s, -1, 'card_title', 'A stub paper') RETURNING chunk_id",
            (paper.id,),
        ).fetchone()
        assert chunk_row is not None
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, status) "
            "VALUES (%s, %s, 'ok')",
            (int(chunk_row[0]), "bge-m3"),
        )
        conn.commit()
    spec = {"type": "paper_ingested", "doi": "10.1234/stub-paper"}
    # Card-only, zero body chunks — the fetch-attempted/stub state from
    # both incidents. Must stay open.
    assert paper_ingested.evaluate(store, spec) is False

    # Real ingestion lands a body chunk (ord >= 0) → now it flips.
    with store.pool.connection() as conn:
        body_row = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
            "VALUES (%s, 0, 'paragraph', 'body') RETURNING chunk_id",
            (paper.id,),
        ).fetchone()
        assert body_row is not None
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, status) "
            "VALUES (%s, %s, 'ok')",
            (int(body_row[0]), "bge-m3"),
        )
        conn.commit()
    assert paper_ingested.evaluate(store, spec) is True


def test_paper_ingested_rejects_no_identifier(store: Store) -> None:
    with pytest.raises(BadInput, match="paper_ingested needs an identifier"):
        paper_ingested.evaluate(store, {"type": "paper_ingested"})


# ── child_job_succeeded evaluator ──────────────────────────────────


def test_child_job_succeeded_false_with_no_child(
    handler: TodoHandler, store: Store
) -> None:
    from precis.workers.auto_check_evaluators import child_job_succeeded

    r = handler.put(text="parent todo")
    rid = _id_of(r.body)
    assert (
        child_job_succeeded.evaluate(store, {"type": "child_job_succeeded"}, ref_id=rid)
        is False
    )


def test_child_job_succeeded_false_when_child_is_queued(
    handler: TodoHandler, store: Store
) -> None:
    from precis.store.types import Tag
    from precis.workers.auto_check_evaluators import child_job_succeeded

    r = handler.put(text="parent")
    rid = _id_of(r.body)
    # Mint a job under it (bypass JobHandler so we don't need
    # repo / executor setup).
    job = store.insert_ref(
        kind="job", slug=None, title="child job", meta={}, parent_id=rid
    )
    store.add_tag(
        job.id,
        Tag.closed("STATUS", "queued"),
        set_by="agent",
        replace_prefix=True,
    )
    assert (
        child_job_succeeded.evaluate(store, {"type": "child_job_succeeded"}, ref_id=rid)
        is False
    )


def test_child_job_succeeded_true_when_child_succeeded(
    handler: TodoHandler, store: Store
) -> None:
    from precis.store.types import Tag
    from precis.workers.auto_check_evaluators import child_job_succeeded

    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job = store.insert_ref(
        kind="job", slug=None, title="child job", meta={}, parent_id=rid
    )
    store.add_tag(
        job.id,
        Tag.closed("STATUS", "succeeded"),
        set_by="agent",
        replace_prefix=True,
    )
    assert (
        child_job_succeeded.evaluate(store, {"type": "child_job_succeeded"}, ref_id=rid)
        is True
    )


def test_child_job_succeeded_skips_planner_coroutine(
    handler: TodoHandler, store: Store
) -> None:
    """A meta.llm_tier-set parent (plan_tick coroutine) is never
    auto-closed by a succeeded child job — it drives its own STATUS.
    Guard 1."""
    from precis.store.types import Tag
    from precis.workers.auto_check_evaluators import child_job_succeeded

    r = handler.put(text="planner brief", meta={"llm_tier": "opus"})
    rid = _id_of(r.body)
    job = store.insert_ref(kind="job", slug=None, title="tick", meta={}, parent_id=rid)
    store.add_tag(
        job.id,
        Tag.closed("STATUS", "succeeded"),
        set_by="agent",
        replace_prefix=True,
    )
    assert (
        child_job_succeeded.evaluate(store, {"type": "child_job_succeeded"}, ref_id=rid)
        is None
    )


def test_child_job_succeeded_skips_with_live_child_todo(
    handler: TodoHandler, store: Store
) -> None:
    """A succeeded child job does not resolve the parent while a sibling
    child todo is still open. Guard 2 (mirrors the STATUS:done guardrail)."""
    from precis.store.types import Tag
    from precis.workers.auto_check_evaluators import child_job_succeeded

    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job = store.insert_ref(kind="job", slug=None, title="job", meta={}, parent_id=rid)
    store.add_tag(
        job.id,
        Tag.closed("STATUS", "succeeded"),
        set_by="agent",
        replace_prefix=True,
    )
    # An open child todo still in flight (no STATUS tag → COALESCE 'open').
    store.insert_ref(kind="todo", slug=None, title="open child", meta={}, parent_id=rid)
    assert (
        child_job_succeeded.evaluate(store, {"type": "child_job_succeeded"}, ref_id=rid)
        is None
    )


def test_child_job_succeeded_resolves_when_child_todos_done(
    handler: TodoHandler, store: Store
) -> None:
    """Guard 2 only blocks on *live* child todos — a done child todo
    alongside a succeeded job still resolves a deterministic parent."""
    from precis.store.types import Tag
    from precis.workers.auto_check_evaluators import child_job_succeeded

    r = handler.put(text="parent")
    rid = _id_of(r.body)
    job = store.insert_ref(kind="job", slug=None, title="job", meta={}, parent_id=rid)
    store.add_tag(
        job.id, Tag.closed("STATUS", "succeeded"), set_by="agent", replace_prefix=True
    )
    child = store.insert_ref(
        kind="todo", slug=None, title="finished child", meta={}, parent_id=rid
    )
    store.add_tag(
        child.id, Tag.closed("STATUS", "done"), set_by="agent", replace_prefix=True
    )
    assert (
        child_job_succeeded.evaluate(store, {"type": "child_job_succeeded"}, ref_id=rid)
        is True
    )


def test_child_job_succeeded_skips_recurring_watch(
    handler: TodoHandler, store: Store
) -> None:
    """A recurring watch (``meta.schedule`` set) is never
    auto-closed by its first spawned child job succeeding — it owns its
    own terminal state (cron never resolves; a one-shot self-tags
    STATUS:done). Regression for the 2-day news_poll / cast-watch
    outage: guard 3."""
    from precis.store.types import Tag
    from precis.workers.auto_check_evaluators import child_job_succeeded

    r = handler.put(text="news_poll watch", meta={"schedule": {"cron": "*/30 * * * *"}})
    rid = _id_of(r.body)
    job = store.insert_ref(kind="job", slug=None, title="tick", meta={}, parent_id=rid)
    store.add_tag(
        job.id,
        Tag.closed("STATUS", "succeeded"),
        set_by="agent",
        replace_prefix=True,
    )
    assert (
        child_job_succeeded.evaluate(store, {"type": "child_job_succeeded"}, ref_id=rid)
        is False
    )
    # Sanity: the ordinary one-shot deterministic-parent case still
    # resolves — this guard must not regress the intended behaviour.
    r2 = handler.put(text="plain parent")
    rid2 = _id_of(r2.body)
    job2 = store.insert_ref(kind="job", slug=None, title="job", meta={}, parent_id=rid2)
    store.add_tag(
        job2.id,
        Tag.closed("STATUS", "succeeded"),
        set_by="agent",
        replace_prefix=True,
    )
    assert (
        child_job_succeeded.evaluate(
            store, {"type": "child_job_succeeded"}, ref_id=rid2
        )
        is True
    )


def test_child_job_succeeded_ignores_other_kinds(
    handler: TodoHandler, store: Store
) -> None:
    """A child todo with STATUS:succeeded doesn't count — must be kind='job'."""
    from precis.store.types import Tag
    from precis.workers.auto_check_evaluators import child_job_succeeded

    r = handler.put(text="parent")
    rid = _id_of(r.body)
    other = store.insert_ref(
        kind="memory", slug=None, title="memory", meta={}, parent_id=rid
    )
    store.add_tag(other.id, Tag.closed("STATUS", "succeeded"), set_by="agent")
    assert (
        child_job_succeeded.evaluate(store, {"type": "child_job_succeeded"}, ref_id=rid)
        is False
    )


def test_pass_resolves_via_child_job_succeeded(
    handler: TodoHandler, store: Store
) -> None:
    """End-to-end: parent todo with meta.auto_check resolves on job success."""
    from precis.store.types import Tag

    r = handler.put(
        text="dispatch me",
        meta={"auto_check": {"type": "child_job_succeeded"}},
    )
    rid = _id_of(r.body)
    job = store.insert_ref(kind="job", slug=None, title="ok", meta={}, parent_id=rid)
    store.add_tag(
        job.id,
        Tag.closed("STATUS", "succeeded"),
        set_by="agent",
        replace_prefix=True,
    )
    result = run_auto_check_pass(store, limit=50)
    assert result.ok >= 1
    tags = {str(t) for t in store.tags_for(rid)}
    assert "STATUS:done" in tags


def test_pass_resolves_via_child_job_succeeded_clears_stale_bubbles(
    handler: TodoHandler, store: Store
) -> None:
    """Acceptance (parked-leaf-recovery, docs/backlog/parked-leaf-
    recovery.md): a parent can carry ``child-failed:<job_id>`` tags from
    EARLIER failed siblings even though the child that resolves this leaf
    succeeded — the ``child_job_succeeded`` resolve path must clear them
    instead of leaving a done-but-parked-looking row."""
    from precis.store.types import Tag

    r = handler.put(
        text="dispatch me, retried after an earlier failure",
        meta={"auto_check": {"type": "child_job_succeeded"}},
    )
    rid = _id_of(r.body)
    failed_job = store.insert_ref(
        kind="job", slug=None, title="earlier failure", meta={}, parent_id=rid
    )
    store.add_tag(rid, Tag.open(f"child-failed:{failed_job.id}"), set_by="system")
    ok_job = store.insert_ref(
        kind="job", slug=None, title="ok retry", meta={}, parent_id=rid
    )
    store.add_tag(
        ok_job.id,
        Tag.closed("STATUS", "succeeded"),
        set_by="agent",
        replace_prefix=True,
    )

    result = run_auto_check_pass(store, limit=50)

    assert result.ok >= 1
    tags = {str(t) for t in store.tags_for(rid)}
    assert "STATUS:done" in tags
    assert f"child-failed:{failed_job.id}" not in tags


# ── poll pass ──────────────────────────────────────────────────────


def test_pass_resolves_time_past_leaf(handler: TodoHandler, store: Store) -> None:
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    r = handler.put(
        text="should resolve",
        meta={"auto_check": {"type": "time_past", "at": past}},
    )
    rid = _id_of(r.body)
    result = run_auto_check_pass(store, limit=50)
    assert result.claimed >= 1
    assert result.ok >= 1
    tags = {str(t) for t in store.tags_for(rid)}
    assert "STATUS:done" in tags
    assert "STATUS:open" not in tags
    events = store.events_for(rid)
    assert any(e.event == "auto-resolved" and e.source == "auto-check" for e in events)


def test_pass_skips_pending_leaf(handler: TodoHandler, store: Store) -> None:
    future = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    r = handler.put(
        text="still pending",
        meta={"auto_check": {"type": "time_past", "at": future}},
    )
    rid = _id_of(r.body)
    run_auto_check_pass(store, limit=50)
    tags = {str(t) for t in store.tags_for(rid)}
    assert "STATUS:open" in tags
    assert "STATUS:done" not in tags


def test_pass_flips_to_auto_timeout(handler: TodoHandler, store: Store) -> None:
    timed_out = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    future = (datetime.now(UTC) + timedelta(days=365)).isoformat()
    r = handler.put(
        text="timed out",
        meta={
            "auto_check": {
                "type": "time_past",
                # `at` is in the future so the evaluator alone wouldn't
                # resolve — but the timeout has passed.
                "at": future,
                "timeout_at": timed_out,
            }
        },
    )
    rid = _id_of(r.body)
    result = run_auto_check_pass(store, limit=50)
    assert result.failed >= 1  # = timeout count under the BatchResult naming
    tags = {str(t) for t in store.tags_for(rid)}
    assert "STATUS:auto-timeout" in tags
    events = store.events_for(rid)
    assert any(e.event == "auto-timeout" and e.source == "auto-check" for e in events)


def test_pass_skips_done_leaves(handler: TodoHandler, store: Store) -> None:
    """An already-resolved leaf must not be touched even if the spec still matches."""
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    r = handler.put(
        text="already done",
        meta={"auto_check": {"type": "time_past", "at": past}},
    )
    rid = _id_of(r.body)
    handler.tag(id=rid, add=["STATUS:done"])
    # Capture event count before the pass; the pass should not append
    # another auto-resolved event.
    events_before = [e for e in store.events_for(rid) if e.source == "auto-check"]
    run_auto_check_pass(store, limit=50)
    events_after = [e for e in store.events_for(rid) if e.source == "auto-check"]
    assert len(events_after) == len(events_before)


# ── all_child_findings_resolved evaluator ────────────────────────────
# Acquisition-mode AC #4: a lit-hunt todo whose children
# are all `acquiring` is NOT resolved (poll-again), same as `tracing`;
# a todo whose children reached a terminal finding status resolves
# exactly as before. No code change was needed for the exclusion (any
# status outside the resolved set already polls again by construction)
# — these tests verify that, they don't exercise a new branch.


def _seed_child_finding(store: Store, *, parent_id: int, status: str | None) -> int:
    from precis.store.types import Tag

    ref = store.insert_ref(
        kind="finding", slug=None, title="child claim", meta={}, parent_id=parent_id
    )
    if status is not None:
        store.add_tag(
            ref.id, Tag.closed("STATUS", status), set_by="agent", replace_prefix=True
        )
    return ref.id


def test_all_child_findings_resolved_false_when_acquiring(
    handler: TodoHandler, store: Store
) -> None:
    from precis.workers.auto_check_evaluators import all_child_findings_resolved

    r = handler.put(text="lit hunt")
    rid = _id_of(r.body)
    _seed_child_finding(store, parent_id=rid, status="acquiring")
    assert (
        all_child_findings_resolved.evaluate(
            store, {"type": "all_child_findings_resolved"}, ref_id=rid
        )
        is False
    )


def test_all_child_findings_resolved_false_when_mixed_acquiring_and_established(
    handler: TodoHandler, store: Store
) -> None:
    """One resolved child does not outvote a still-acquiring sibling."""
    from precis.workers.auto_check_evaluators import all_child_findings_resolved

    r = handler.put(text="lit hunt")
    rid = _id_of(r.body)
    _seed_child_finding(store, parent_id=rid, status="established")
    _seed_child_finding(store, parent_id=rid, status="acquiring")
    assert (
        all_child_findings_resolved.evaluate(
            store, {"type": "all_child_findings_resolved"}, ref_id=rid
        )
        is False
    )


def test_all_child_findings_resolved_true_when_all_terminal(
    handler: TodoHandler, store: Store
) -> None:
    """Unchanged behaviour: established / dead_chain / multi_candidate
    children resolve the todo exactly as before."""
    from precis.workers.auto_check_evaluators import all_child_findings_resolved

    r = handler.put(text="lit hunt")
    rid = _id_of(r.body)
    _seed_child_finding(store, parent_id=rid, status="established")
    _seed_child_finding(store, parent_id=rid, status="dead_chain")
    _seed_child_finding(store, parent_id=rid, status="multi_candidate")
    assert (
        all_child_findings_resolved.evaluate(
            store, {"type": "all_child_findings_resolved"}, ref_id=rid
        )
        is True
    )


# ── candidate sampling: no leaf may be starved by the ones ahead of it ──


def _stuck_leaf(store: Store, title: str) -> int:
    """An open todo carrying `child_job_succeeded` with NO succeeded child job
    — it evaluates "pending" on every pass and so never leaves the candidate
    set. This is the shape that piled up at the head of the old ref_id
    ordering."""
    from precis.store.types import Tag

    r = store.insert_ref(
        kind="todo",
        slug=None,
        title=title,
        meta={"auto_check": {"type": "child_job_succeeded"}},
    )
    store.add_tag(r.id, Tag.closed("STATUS", "open"), set_by="system")
    return int(r.id)


def _resolvable_leaf(store: Store, title: str) -> int:
    """An open todo whose child job has already succeeded — the pass MUST
    resolve it once it actually looks at it."""
    from precis.store.types import Tag

    todo = _stuck_leaf(store, title)
    job = store.insert_ref(
        kind="job",
        slug=None,
        title="done work",
        meta={"job_type": "fix_gripe"},
        parent_id=todo,
    )
    store.add_tag(
        job.id, Tag.parse_strict("STATUS:succeeded", kind="job"), set_by="agent"
    )
    return todo


def test_resolvable_leaf_behind_the_batch_limit_is_not_starved(
    store: Store,
) -> None:
    """Regression (2026-08-07): the candidate query was `ORDER BY ref_id LIMIT
    n`, so an oversized population meant the pass re-read the same lowest-ranked
    leaves forever and never looked past the cutoff. The leaves that pile up at
    the head are precisely the ones that never resolve, so the block was
    permanent: prod had 169 open leaves against a limit of 50, with the
    morning-brief tick stranded at rank 161 — its job had succeeded, but the
    tick never flipped to STATUS:done, and a recurring watch won't spawn its
    next tick while the last one is open. Both daily casts silently stopped.

    Here: many never-resolving leaves are created FIRST (so they hold every low
    ref_id), then one resolvable leaf last. Under the old ordering it sat
    outside every batch and could never resolve; with random sampling the pass
    reaches it.
    """
    for i in range(12):
        _stuck_leaf(store, f"never resolves {i}")
    target = _resolvable_leaf(store, "has a succeeded job")

    # A limit smaller than the stuck population — under ref_id ordering the
    # target is unreachable no matter how many passes run. The pass budget is
    # sized off the LIVE population rather than a constant: this suite shares
    # one DB, so sibling tests add auto_check leaves and lengthen the odds of
    # any single sampled batch containing the target. At `limit` of N drawn
    # from a population of P, each pass hits it with probability N/P, so
    # 40 * P/N passes makes a false red vanishingly unlikely while a genuine
    # regression (target unreachable, probability 0) still fails every time.
    limit = 4
    population = auto_check._open_auto_check_total(store)
    for _ in range(40 * max(1, -(-population // limit))):
        run_auto_check_pass(store, limit=limit)
        tags = {str(t) for t in store.tags_for(target)}
        if "STATUS:done" in tags:
            break

    assert "STATUS:done" in {str(t) for t in store.tags_for(target)}, (
        "a resolvable leaf behind the batch cutoff must still get evaluated"
    )


# ── placement_legal / route_complete (pcb-guided-place-route Slice 10) ────


def _pcb_hub(store: Store) -> Hub:
    return Hub(store=store)


def _seed_pcb(store: Store, slug: str) -> int:
    from precis.handlers.pcb import PcbHandler

    handler = PcbHandler(hub=_pcb_hub(store))
    handler.put(
        id=slug,
        args={
            "components": [
                {
                    "refdes": "U1",
                    "label": "mcu",
                    "part": "C001",
                    "x": 0.0,
                    "y": 0.0,
                    "pins": [{"name": "1"}],
                },
                {
                    "refdes": "R1",
                    "label": "r",
                    "part": "C002",
                    "x": 5.0,
                    "y": 0.0,
                    "pins": [{"name": "1"}],
                },
            ],
            "nets": [{"name": "N1"}],
            "connections": [
                {"net": "N1", "refdes": "U1", "pin": "1"},
                {"net": "N1", "refdes": "R1", "pin": "1"},
            ],
        },
    )
    ref = store.get_ref(kind="pcb", id=slug)
    assert ref is not None
    return ref.id


def test_placement_legal_missing_pcb_spec_rejected() -> None:
    with pytest.raises(BadInput, match="needs a pcb design"):
        placement_legal.evaluate(None, {})  # type: ignore[arg-type]


def test_placement_legal_false_when_unplaced(store: Store) -> None:
    ref_id = _seed_pcb(store, "gate-unplaced")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE pcb_instances SET x = NULL, y = NULL "
            "WHERE ref_id = %s AND refdes = 'U1'",
            (ref_id,),
        )
        conn.commit()
    assert placement_legal.evaluate(store, {"pcb": "gate-unplaced"}) is False


def test_placement_legal_true_when_placed_no_footprint_data(store: Store) -> None:
    _seed_pcb(store, "gate-placed")
    # Neither part has a cached footprint courtyard — the overlap/outline
    # checks are best-effort and skip both, per the module docstring.
    assert placement_legal.evaluate(store, {"pcb": "gate-placed"}) is True


def test_placement_legal_false_on_courtyard_overlap(store: Store) -> None:
    ref_id = _seed_pcb(store, "gate-overlap")
    # Both parts sit at x=0/x=5 with a courtyard box wide enough to overlap.
    store.part_footprint_put("C001", {"courtyard": {"bbox": [-3, -3, 3, 3]}})
    store.part_footprint_put("C002", {"courtyard": {"bbox": [-3, -3, 3, 3]}})
    assert placement_legal.evaluate(store, {"pcb": "gate-overlap"}) is False
    # Ref-id addressing works too.
    assert placement_legal.evaluate(store, {"pcb": ref_id}) is False


def test_placement_legal_false_outside_outline(store: Store) -> None:
    ref_id = _seed_pcb(store, "gate-outline")
    store.part_footprint_put("C001", {"courtyard": {"bbox": [-1, -1, 1, 1]}})
    store.part_footprint_put("C002", {"courtyard": {"bbox": [-1, -1, 1, 1]}})
    board_id = store.pcb_ensure_board(ref_id)
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO pcb_features (ref_id, board_id, ftype, geom) "
            "VALUES (%s, %s, 'outline', %s)",
            (
                ref_id,
                board_id,
                Jsonb({"path": [[-2, -2], [2, -2], [2, 2], [-2, 2]]}),
            ),
        )
        conn.commit()
    # R1 sits at x=5, well outside the drawn [-2,2]x[-2,2] outline.
    assert placement_legal.evaluate(store, {"pcb": "gate-outline"}) is False


def test_route_complete_missing_pcb_spec_rejected() -> None:
    with pytest.raises(BadInput, match="needs a pcb design"):
        route_complete.evaluate(None, {})  # type: ignore[arg-type]


def test_route_complete_none_with_no_routes(store: Store) -> None:
    # route_state NOT_STARTED: no route run yet is "not yet", not a failure.
    _seed_pcb(store, "route-none")
    assert route_complete.evaluate(store, {"pcb": "route-none"}) is None


def test_route_complete_false_when_any_net_unrealized(store: Store) -> None:
    ref_id = _seed_pcb(store, "route-partial")
    board_id = store.pcb_ensure_board(ref_id)
    with store.pool.connection() as conn:
        net_row = conn.execute(
            "SELECT net_id FROM pcb_nets WHERE ref_id = %s AND name = 'N1'",
            (ref_id,),
        ).fetchone()
        assert net_row is not None
        net_id = net_row[0]
        conn.execute(
            "INSERT INTO pcb_routes (board_id, net_id, status) VALUES (%s, %s, %s)",
            (board_id, net_id, "sketched"),
        )
        conn.commit()
    assert route_complete.evaluate(store, {"pcb": "route-partial"}) is False


def test_route_complete_true_when_all_realized(store: Store) -> None:
    ref_id = _seed_pcb(store, "route-done")
    board_id = store.pcb_ensure_board(ref_id)
    with store.pool.connection() as conn:
        net_row = conn.execute(
            "SELECT net_id FROM pcb_nets WHERE ref_id = %s AND name = 'N1'",
            (ref_id,),
        ).fetchone()
        assert net_row is not None
        net_id = net_row[0]
        conn.execute(
            "INSERT INTO pcb_routes (board_id, net_id, status) VALUES (%s, %s, %s)",
            (board_id, net_id, "realized"),
        )
        conn.commit()
    assert route_complete.evaluate(store, {"pcb": "route-done"}) is True
    assert route_complete.evaluate(store, {"pcb": ref_id}) is True


# ── on_resolve='open' (snooze / wake) ──────────────────────────────


def test_pass_wakes_leaf_with_on_resolve_open(
    handler: TodoHandler, store: Store
) -> None:
    """The snooze shape: a waiting-for-parked leaf with
    ``on_resolve='open'`` WAKES on resolve — STATUS:open, park tag
    dropped, spec consumed (fire-once), ``auto-woken`` event — instead
    of completing. The pre-``on_resolve`` workaround was done-flipping
    the leaf and writing a sibling."""
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    r = handler.put(
        text="Revisit the rate-limit decision",
        tags=["waiting-for:next-week"],
        meta={"auto_check": {"type": "time_past", "at": past, "on_resolve": "open"}},
    )
    rid = _id_of(r.body)
    assert "Revisit the rate-limit" not in handler.search(view="doable").body

    result = run_auto_check_pass(store, limit=50)
    assert result.ok >= 1
    tags = {str(t) for t in store.tags_for(rid)}
    assert "STATUS:open" in tags
    assert not any(t.startswith("waiting-for:") for t in tags)
    ref = store.get_ref(kind="todo", id=rid)
    assert ref is not None and "auto_check" not in ref.meta  # consumed
    assert "Revisit the rate-limit" in handler.search(view="doable").body

    # Fire-once: the consumed spec drops the leaf from the candidate set.
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id FROM refs WHERE kind='todo' AND retired_at IS NULL"
            "  AND meta ? 'auto_check' AND ref_id = %s",
            (rid,),
        ).fetchall()
    assert rows == []


def test_validator_rejects_bad_on_resolve(handler: TodoHandler) -> None:
    with pytest.raises(BadInput, match="on_resolve"):
        handler.put(
            text="bad spec",
            meta={
                "auto_check": {
                    "type": "time_past",
                    "at": "2099-01-01T00:00:00+00:00",
                    "on_resolve": "reopen",
                }
            },
        )


def test_on_resolve_done_default_still_completes(
    handler: TodoHandler, store: Store
) -> None:
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    r = handler.put(
        text="default resolve",
        meta={"auto_check": {"type": "time_past", "at": past}},
    )
    rid = _id_of(r.body)
    run_auto_check_pass(store, limit=50)
    tags = {str(t) for t in store.tags_for(rid)}
    assert "STATUS:done" in tags

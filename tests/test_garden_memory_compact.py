"""The compact detector, apply_compact and undo_compact on the dev fixtures.

gr561025: no node retires and no sentence drops before a per-sentence
compaction plan — edits into the pinned neighbourhood, atomic puts, and
the shell's fate — runs as one undoable unit.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from typing import Any

import pytest

from precis.cli import garden
from precis.embedder import MockEmbedder
from precis.errors import BadInput
from precis.graph.garden import apply as doors
from precis.graph.garden import candidates as cand
from precis.graph.garden.apply import MergeRefused
from precis.graph.garden.consumer import ConsumerVerdict, consume_proposals
from precis.graph.garden.proposals import (
    emit_proposal,
    pending_proposals,
    proposal_holds,
    resolve_proposal,
)
from precis.graph.garden.proposer import Verdict
from precis.graph.garden.runner import run_garden_tick
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.store.types import ChunkInsert, Tag

_EMB = MockEmbedder(dim=1024)
_EMBEDDER = "bge-m3"  # the migration-seeded default embedder


def _memory(
    store: Store,
    body: str,
    *,
    origin: str = "generated",
    meta: dict[str, Any] | None = None,
) -> int:
    with revision_context(
        "compact fixture",
        actor="fixture",
        trust_origin=origin,
        trust_actor_type="human" if origin == "human" else "agent",
    ):
        ref = store.insert_ref(
            kind="memory", slug=None, title="Memory", meta=meta or {}
        )
        store.chunks.insert_chunks(
            ref.id, [ChunkInsert(ord=0, text=body, meta={"chunk_kind": "memory_body"})]
        )
    return int(ref.id)


def _body(store: Store, target: int) -> str:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s "
            "AND chunk_kind = 'memory_body' AND retired_at IS NULL ORDER BY ord",
            (target,),
        ).fetchone()
    assert row is not None
    return str(row[0])


def _refs_row(store: Store, target: int) -> tuple[Any, ...]:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT retired_at IS NOT NULL, meta->>'superseded_by', meta "
            "FROM refs WHERE ref_id = %s",
            (target,),
        ).fetchone()
    assert row is not None
    return row


def _compact_candidate(store: Store, target: int) -> cand.GardenCandidate:
    found = [c for c in cand.compact_candidates(store) if c.target_id == target]
    assert len(found) == 1
    return found[0]


def _dispositions(
    candidate: cand.GardenCandidate, *entries: dict[str, Any]
) -> list[dict[str, Any]]:
    """One plan.sentences entry per evidence sentence, echoing its span."""
    sentences = candidate.evidence["sentences"]
    assert len(entries) == len(sentences)
    return [
        dict(entry, span=s["span"]) for entry, s in zip(entries, sentences, strict=True)
    ]


def _card(store: Store, ref_id: int, text: str) -> None:
    """A ``card_combined`` chunk plus its default-embedder vector."""
    cid = store.chunks.upsert_card_combined(ref_id, text)
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status, "
            "attempts) VALUES (%s, %s, %s, 'ok', 1)",
            (cid, _EMBEDDER, _EMB.embed_one(text)),
        )


def _proposal(
    store: Store,
    body: str,
    *,
    origin: str = "generated",
    meta: dict[str, Any] | None = None,
    plan: Any = None,
) -> tuple[int, int, cand.GardenCandidate]:
    target = _memory(store, body, origin=origin, meta=meta)
    candidate = _compact_candidate(store, target)
    assert candidate.action == "compact"
    if callable(plan):
        plan = plan(candidate)
    if plan is not None:
        candidate.payload["plan"] = plan
    review_id = emit_proposal(store, candidate, rationale="Checked the node.")
    assert review_id is not None
    return target, review_id, candidate


SHELL_BODY = (
    "The cache must be flushed after every schema migration.\n"
    "The worker never calls fill_embeddings from ingest.\n"
    "This restates the hub's standing gotcha verbatim.\n"
    "2026-01-03 the migration landed.\n"
    "2026-01-05 the backfill shipped at 932364d.\n"
    "Done: the watcher ran on 2026-01-07.\n"
)


def test_compact_detector_expired_trigger(store: Store) -> None:
    target = _memory(
        store, "A standing fact.\n", meta={"expires": "2020-01-01T00:00:00+00:00"}
    )
    candidate = _compact_candidate(store, target)
    assert candidate.evidence["reasons"] == ["expired"]
    assert candidate.evidence["expiry_source"] == "meta.expires"
    assert candidate.payload["base_sha"]
    assert candidate.payload["plan"] is None
    assert candidate.evidence["sentences"]


def test_expired_trigger_skips_rulings_and_open_dependants(store: Store) -> None:
    """An expired node that is a standing record (ruling/spec tag) or
    mid-work (an open todo/gripe/quest links to it) gets no ``expired``
    trigger; closing the todo un-shields it (gr676320)."""
    meta = {"expires": "2020-01-01T00:00:00+00:00"}
    ruling = _memory(store, "A standing fact.\n", meta=meta)
    store.add_tag(ruling, Tag.open("ruling"), set_by="system")
    spec = _memory(store, "A standing fact.\n", meta=meta)
    store.add_tag(spec, Tag.open("spec:expiry-test"), set_by="system")
    linked = _memory(store, "A standing fact.\n", meta=meta)
    task = store.insert_ref(kind="todo", slug=None, title="Follow up", meta={})
    store.add_link(src_ref_id=int(task.id), dst_ref_id=linked, relation="related-to")
    plain = _memory(store, "A standing fact.\n", meta=meta)

    targets = {ruling, spec, linked}
    found = {c.target_id for c in cand.compact_candidates(store)}
    assert targets.isdisjoint(found)
    assert plain in found

    store.add_tag(int(task.id), Tag.closed("STATUS", "done"), set_by="system")
    found_after = {c.target_id for c in cand.compact_candidates(store)}
    assert linked in found_after


def test_compact_detector_cold_trigger(store: Store) -> None:
    target = _memory(store, "A decaying note nobody reads.\n")
    store.add_tag(target, Tag.open("section:threads"), set_by="system")
    standing = _memory(store, "A standing fact nobody reads.\n")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - interval '100 days' "
            "WHERE ref_id IN (%s, %s)",
            (target, standing),
        )
    candidate = _compact_candidate(store, target)
    assert "cold" in candidate.evidence["reasons"]
    assert candidate.evidence["reads"]["last_read_at"] is None
    # gr732284: a standing fact is not decaying state; cold alone is no reason.
    assert standing not in {c.target_id for c in cand.compact_candidates(store)}


@pytest.mark.parametrize("cold", [False, True])
def test_compact_detector_history_trigger(store: Store, cold: bool) -> None:
    body = (
        "2026-01-03 the migration landed.\n"
        "2026-01-05 the backfill shipped at 932364d.\n"
        "Done: the watcher ran on 2026-01-07.\n"
        "One live claim without a date.\n"
    )
    target = _memory(store, body)
    store.add_tag(target, Tag.open("section:workflow"), set_by="system")
    if cold:
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET created_at = now() - interval '100 days' "
                "WHERE ref_id = %s",
                (target,),
            )
    candidate = _compact_candidate(store, target)
    assert candidate.evidence["section_tags"] == ["section:workflow"]
    if cold:
        assert candidate.evidence["reasons"] == ["cold", "history"]
        assert candidate.evidence["reads"]["last_read_at"] is None
    else:
        assert candidate.evidence["reasons"] == ["history"]
        assert "reads" not in candidate.evidence
    assert candidate.evidence["history_density"] == 0.75


def test_compact_detector_retire_proposal_trigger(store: Store) -> None:
    target = _memory(store, "Dated snapshot: the campaign started.\n")
    store.add_tag(target, Tag.open("section:threads"), set_by="system")
    retire = next(
        c
        for c in cand.thread_shape_candidates(store)
        if c.target_id == target and c.action == "retire"
    )
    review_id = emit_proposal(store, retire, rationale="stale thread snapshot")
    assert review_id is not None
    candidate = _compact_candidate(store, target)
    assert candidate.evidence["reasons"] == ["retire_proposal"]
    assert candidate.evidence["retire_proposals"] == [review_id]


def test_compact_decided_check_probes_the_resolves_index(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr800411 (review td800465): decided-ness rides the resolves
    anti-join inside the target-scoped read — a decided retire proposal
    still clears the trigger, and each probe is a
    reviews_garden_resolves_idx dive keyed on the proposal's own id, so
    no other ref's reviews enter the scan."""
    from psycopg import Connection

    firing = _memory(store, "Dated snapshot: the campaign started.\n")
    store.add_tag(firing, Tag.open("section:threads"), set_by="system")
    quiet = _memory(store, "A live claim.\n")
    resolved = _memory(store, "A resolved claim.\n")
    retire = next(
        c
        for c in cand.thread_shape_candidates(store)
        if c.target_id == firing and c.action == "retire"
    )
    pending_id = emit_proposal(store, retire, rationale="stale thread snapshot")
    assert pending_id is not None
    decided = emit_proposal(
        store,
        cand.GardenCandidate(
            detector="griped",
            action="retire",
            target_kind="ref",
            target_id=resolved,
            title=f"me{resolved} retires",
            evidence={},
            payload={"base_sha": "x"},
        ),
        rationale="retire it",
    )
    assert decided is not None
    assert (
        resolve_proposal(store, decided, actor="fixture", verdict="rejected")
        is not None
    )
    issued: list[tuple[str, Any]] = []
    real_execute = Connection.execute

    def spy(self: Connection, query: Any, params: Any = None, **kw: Any) -> Any:
        if (
            isinstance(query, str)
            and "NOT EXISTS" in query
            and '"action": "retire"' in query
        ):
            issued.append((query, params))
        return real_execute(self, query, params, **kw)

    monkeypatch.setattr(Connection, "execute", spy)
    found = {c.target_id for c in cand.compact_candidates(store)}
    assert firing in found
    assert resolved not in found
    assert quiet not in found
    # The pending-retire read is scoped to the firing refs and filters
    # decided rows inside the probe — the resolved ref's proposal row
    # still reads 'proposed' on the append-only ledger, but its resolves
    # row drops it before it can fire.
    assert issued and all(
        '"resolves": (\\d+)\') = p.review_id::text' in q for q, _p in issued
    )
    # On a representative ledger the anti-join is an index dive keyed on
    # the proposal id, not a per-target review scan (profiling evidence
    # review td800465 asked for).
    _seed_reviews_corpus(store)
    _seed_busy_target(store, firing)
    positions: dict[str, int] = {}
    assert cand._pending_retire_proposals(store, [firing], next_cursors=positions) == {}
    assert positions[f"compact:retire:{firing}"] > pending_id
    assert cand._pending_retire_proposals(
        store, [firing], cursors=positions, next_cursors={}
    ) == {firing: [pending_id]}
    sql, params = issued[-2]
    with store.pool.connection() as conn:
        plan = "\n".join(
            str(r[0]) for r in conn.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params)
        )
    assert "reviews_garden_retire_target_idx" in plan, plan
    assert f"rows={cand.COMPACT_KEEPER_HISTORY_CAP} loops=1" in plan, plan
    assert "reviews_garden_resolves_idx" in plan, plan
    assert "Seq Scan on reviews" not in plan, plan
    assert _exec_ms(plan) < cand.DETECTOR_DEADLINE_S * 1000
    assert cand._pending_retire_proposals(store, [firing]) == {firing: [pending_id]}


def test_compact_apply_put_retire_then_undo_round_trip(store: Store) -> None:
    hub = _memory(store, "Left: keep watching the campaign\n")
    sibling = _memory(store, "Cache discipline: flush on schema change.\n")
    target = _memory(store, SHELL_BODY, meta={"expires": "2020-01-01T00:00:00+00:00"})
    store.add_link(src_ref_id=target, dst_ref_id=hub, relation="part-of")
    store.add_link(src_ref_id=sibling, dst_ref_id=hub, relation="part-of")
    candidate = _compact_candidate(store, target)
    assert hub in candidate.evidence["related"]["parents"]
    assert sibling in candidate.evidence["related"]["siblings"]
    prior_sibling = _body(store, sibling)
    candidate.payload["plan"] = {
        "edits": [
            {
                "ref": sibling,
                "ops": [
                    {
                        "find": "Cache discipline: flush on schema change.",
                        "text": "Cache discipline: flush on schema change. "
                        "The cache must be flushed after every schema migration.",
                    }
                ],
                "reason": "the standing gotcha belongs with its sibling",
            }
        ],
        "puts": [
            {
                "title": "Ingest never calls fill_embeddings",
                "body": "The worker never calls fill_embeddings from ingest "
                f"(carried out of me{target}).",
                "section": "section:gotchas",
                "qualifies": [hub],
                "links": [{"dst": sibling, "relation": "related-to"}],
            }
        ],
        "sentences": _dispositions(
            candidate,
            {"disposition": "move", "ref": sibling},
            {"disposition": "mint", "put": 0},
            {"disposition": "drop", "reason": "restatement"},
            {"disposition": "drop", "reason": "history"},
            {"disposition": "drop", "reason": "history"},
            {"disposition": "drop", "reason": "history"},
        ),
        "shell": {"fate": "retire", "successor": {"put": 0}},
    }
    review_id = emit_proposal(store, candidate, rationale="compact the shell")
    assert review_id is not None

    rec = doors.apply_compact(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )
    child = rec["puts"][0]["ref_id"]
    assert "fill_embeddings" in _body(store, child)
    retired, superseded_by, meta = _refs_row(store, target)
    assert retired is True
    assert superseded_by == f"me{child}"
    assert (
        "flush on schema change. The cache must be flushed after every "
        "schema migration." in _body(store, sibling)
    )
    with store.pool.connection() as conn:
        edges = conn.execute(
            "SELECT relation, dst_ref_id FROM links WHERE src_ref_id = %s "
            "ORDER BY relation",
            (child,),
        ).fetchall()
    assert ("part-of", hub) in [(str(r), int(d)) for r, d in edges]
    assert ("qualifies", hub) in [(str(r), int(d)) for r, d in edges]

    counts = doors.undo_compact(store, rec["compact_id"], actor="fixture")
    assert counts["puts_retired"] == 1
    assert counts["edits_restored"] == 1
    retired, superseded_by, meta = _refs_row(store, target)
    assert retired is False
    assert "garden_compact" not in meta
    assert _body(store, target) == SHELL_BODY
    assert _body(store, sibling) == prior_sibling
    assert _refs_row(store, child)[0] is True
    reviews = [
        json.loads(note)["garden"]
        for _rid, _actor, verdict, note in _review_rows(store, target)
        if verdict == "rejected"
    ]
    assert any(g.get("reason") == "undone" for g in reviews)


def _review_rows(store: Store, target: int) -> list[tuple[Any, ...]]:
    with store.pool.connection() as conn:
        return conn.execute(
            "SELECT review_id, actor, verdict, note FROM reviews "
            "WHERE target_kind = 'ref' AND target_id = %s ORDER BY review_id",
            (target,),
        ).fetchall()


def test_compact_keep_summary_rearms_expiry_and_undoes(store: Store) -> None:
    body = "Live state: the campaign is still running.\nMore context lines.\n"
    target, review_id, _candidate = _proposal(
        store,
        body,
        meta={"expires": "2020-01-01T00:00:00+00:00"},
        plan=lambda c: {
            "edits": [],
            "puts": [],
            "sentences": _dispositions(
                c,
                {"disposition": "keep"},
                {"disposition": "keep"},
            ),
            "shell": {
                "fate": "keep",
                "summary": "Live state: the campaign is still running.\nOwner: ops.",
                "expires_days": 14,
            },
        },
    )
    rec = doors.apply_compact(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )
    assert (
        _body(store, target)
        == "Live state: the campaign is still running.\nOwner: ops."
    )
    _retired, _sup, meta = _refs_row(store, target)
    assert meta["expires"] > "2020-01-02"

    doors.undo_compact(store, rec["compact_id"], actor="fixture")
    assert _body(store, target) == body
    _retired, _sup, meta = _refs_row(store, target)
    assert meta["expires"] == "2020-01-01T00:00:00+00:00"
    assert "garden_compact" not in meta


def test_compact_refuses_edit_outside_related(store: Store) -> None:
    outsider = _memory(store, "Unrelated live memory.\n")
    _target, review_id, _candidate = _proposal(
        store,
        SHELL_BODY,
        meta={"expires": "2020-01-01T00:00:00+00:00"},
        plan=lambda c: {
            "edits": [
                {
                    "ref": outsider,
                    "ops": [{"find": "Unrelated live memory.", "text": "Rewritten."}],
                }
            ],
            "puts": [],
            "sentences": _dispositions(
                c,
                {"disposition": "keep"},
                {"disposition": "keep"},
                {"disposition": "keep"},
                {"disposition": "drop", "reason": "history"},
                {"disposition": "drop", "reason": "history"},
                {"disposition": "drop", "reason": "history"},
            ),
            "shell": {"fate": "keep", "summary": "Summary.", "expires_days": 7},
        },
    )
    with pytest.raises(BadInput, match="related live memory"):
        doors.apply_compact(
            store, review_id, actor="garden-consumer", model="fixture-reviewer"
        )
    assert _body(store, outsider) == "Unrelated live memory.\n"


def test_compact_requires_a_plan(store: Store) -> None:
    _target, review_id, _candidate = _proposal(
        store,
        SHELL_BODY,
        meta={"expires": "2020-01-01T00:00:00+00:00"},
    )
    with pytest.raises(BadInput, match="well-formed payload.plan"):
        doors.apply_compact(
            store, review_id, actor="garden-consumer", model="fixture-reviewer"
        )


def test_apply_retire_refuses_undecided_compact(store: Store) -> None:
    """A pending retire proposal is itself a compact trigger (compact first)."""
    target = _memory(store, "Dated snapshot: the campaign started.\n")
    store.add_tag(target, Tag.open("section:threads"), set_by="system")
    retire = next(
        c
        for c in cand.thread_shape_candidates(store)
        if c.target_id == target and c.action == "retire"
    )
    review_id = emit_proposal(store, retire, rationale="stale thread snapshot")
    assert review_id is not None
    _seed_busy_target(store, target)
    with pytest.raises(MergeRefused, match="compaction"):
        doors.apply_retire(
            store, review_id, actor="garden-consumer", model="fixture-reviewer"
        )
    assert _refs_row(store, target)[0] is False


def test_apply_retire_refuses_pending_compact(store: Store) -> None:
    hub = _memory(store, "Left: parent hub\n")
    target = _memory(store, SHELL_BODY, meta={"expires": "2020-01-01T00:00:00+00:00"})
    store.add_link(src_ref_id=target, dst_ref_id=hub, relation="part-of")
    compact_candidate = _compact_candidate(store, target)
    emit_proposal(store, compact_candidate, rationale="compact first")
    # A pending compact proposal blocks a retirement of the same node even
    # when the retire proposal's own detector check still holds.
    store.add_tag(target, Tag.open("section:threads"), set_by="system")
    retire = next(
        c
        for c in cand.thread_shape_candidates(store)
        if c.target_id == target and c.action == "retire"
    )
    review_id = emit_proposal(store, retire, rationale="stale thread snapshot")
    assert review_id is not None
    with pytest.raises(MergeRefused, match="pending compaction"):
        doors.apply_retire(
            store, review_id, actor="garden-consumer", model="fixture-reviewer"
        )
    assert _refs_row(store, target)[0] is False


def _keep_plan(c: cand.GardenCandidate) -> dict[str, Any]:
    return {
        "edits": [],
        "puts": [],
        "sentences": _dispositions(
            c, *({"disposition": "keep"} for _ in c.evidence["sentences"])
        ),
        "shell": {"fate": "keep", "summary": "Summary.", "expires_days": 7},
    }


def test_compact_plan_needs_full_sentence_accounting(store: Store) -> None:
    """Empty edits/puts plus a summary cannot silently discard claims."""
    _t1, review_id, _c = _proposal(
        store,
        SHELL_BODY,
        meta={"expires": "2020-01-01T00:00:00+00:00"},
        plan=lambda c: {
            "edits": [],
            "puts": [],
            "shell": {"fate": "keep", "summary": "Summary.", "expires_days": 7},
        },
    )
    with pytest.raises(BadInput, match="well-formed payload.plan"):
        doors.apply_compact(store, review_id, actor="fixture")

    _t2, review_id, _c = _proposal(
        store,
        SHELL_BODY,
        meta={"expires": "2020-01-01T00:00:00+00:00"},
        plan=lambda c: {
            "edits": [],
            "puts": [],
            "sentences": _dispositions(
                c,
                *({"disposition": "drop", "reason": "history"} for _ in range(5)),
                {"disposition": "drop"},
            ),
            "shell": {"fate": "keep", "summary": "Summary.", "expires_days": 7},
        },
    )
    with pytest.raises(BadInput, match="drops need reason"):
        doors.apply_compact(store, review_id, actor="fixture")

    _t3, review_id, _c = _proposal(
        store,
        SHELL_BODY,
        meta={"expires": "2020-01-01T00:00:00+00:00"},
        plan=lambda c: {
            "edits": [],
            "puts": [],
            "sentences": [{"disposition": "keep"}],
            "shell": {"fate": "keep", "summary": "Summary.", "expires_days": 7},
        },
    )
    with pytest.raises(BadInput, match="one plan.sentences disposition"):
        doors.apply_compact(store, review_id, actor="fixture")


def test_compact_rejected_plan_is_not_preservation(store: Store) -> None:
    """A rejected compaction decides a question; it preserves nothing."""
    target = _memory(store, SHELL_BODY, meta={"expires": "2020-01-01T00:00:00+00:00"})
    review_id = emit_proposal(
        store, _compact_candidate(store, target), rationale="try it"
    )
    assert review_id is not None
    assert (
        resolve_proposal(store, review_id, actor="reviewer", verdict="rejected")
        is not None
    )
    store.add_tag(target, Tag.open("section:threads"), set_by="system")
    retire = next(
        c
        for c in cand.thread_shape_candidates(store)
        if c.target_id == target and c.action == "retire"
    )
    retire_id = emit_proposal(store, retire, rationale="stale thread snapshot")
    assert retire_id is not None
    with pytest.raises(MergeRefused, match="compaction"):
        doors.apply_retire(
            store, retire_id, actor="garden-consumer", model="fixture-reviewer"
        )
    assert _refs_row(store, target)[0] is False


def test_apply_supersede_also_requires_completed_compaction(store: Store) -> None:
    """A supersede is a retirement: the compact-first gate covers it too."""
    target = _memory(store, "Dated snapshot: the campaign started.\n")
    store.add_tag(target, Tag.open("section:threads"), set_by="system")
    successor = _memory(store, "Left: finish campaign\nEarlier: campaign started.")
    store.add_tag(successor, Tag.open("section:threads"), set_by="system")
    store.add_link(src_ref_id=target, dst_ref_id=successor, relation="part-of")
    sup = next(
        c
        for c in cand.thread_shape_candidates(store)
        if c.target_id == target and c.action == "supersede"
    )
    review_id = emit_proposal(store, sup, rationale="ancestor holds the line")
    assert review_id is not None
    # A pending retire proposal is itself a compact trigger — the supersede
    # may not retire the node before that question is answered.
    emit_proposal(
        store,
        cand.GardenCandidate(
            detector="thread_shape",
            action="retire",
            target_kind="ref",
            target_id=target,
            title="fixture retire trigger",
            evidence={"content_sha": "x"},
            payload={"base_sha": sup.payload.get("base_sha")},
        ),
        rationale="fixture",
    )
    with pytest.raises(MergeRefused, match="compaction"):
        doors.apply_supersede(
            store, review_id, actor="garden-consumer", model="fixture-reviewer"
        )
    assert _refs_row(store, target)[0] is False


def test_completed_compact_permits_retire(store: Store) -> None:
    """An applied compaction covering the current content is preservation."""
    target, compact_id, _candidate = _proposal(
        store,
        SHELL_BODY,
        meta={"expires": "2020-01-01T00:00:00+00:00"},
        plan=_keep_plan,
    )
    rec = doors.apply_compact(store, compact_id, actor="garden-consumer")
    assert rec["shell"]["fate"] == "keep"
    store.add_tag(target, Tag.open("section:threads"), set_by="system")
    retire = next(
        c
        for c in cand.thread_shape_candidates(store)
        if c.target_id == target and c.action == "retire"
    )
    review_id = emit_proposal(store, retire, rationale="stale thread snapshot")
    assert review_id is not None
    out = doors.apply_retire(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )
    assert out["target"] == target
    assert _refs_row(store, target)[0] is True


def test_compact_undo_restores_hub_edited_and_retired_into(store: Store) -> None:
    """Edit the hub, retire into it: undo must reverse in dependency order."""
    hub_body = "Hub index.\nThe standing gotcha lives here.\n"
    hub = _memory(store, hub_body)
    target = _memory(store, SHELL_BODY, meta={"expires": "2020-01-01T00:00:00+00:00"})
    store.add_link(src_ref_id=target, dst_ref_id=hub, relation="part-of")
    candidate = _compact_candidate(store, target)
    assert hub in candidate.evidence["related"]["parents"]
    candidate.payload["plan"] = {
        "edits": [
            {
                "ref": hub,
                "ops": [
                    {
                        "find": "The standing gotcha lives here.",
                        "text": "The standing gotcha lives here. "
                        "The cache must be flushed after every schema "
                        "migration.",
                    }
                ],
                "reason": "the claim belongs on the hub",
            }
        ],
        "puts": [],
        "sentences": _dispositions(
            candidate,
            {"disposition": "move", "ref": hub},
            {"disposition": "drop", "reason": "restatement"},
            {"disposition": "drop", "reason": "restatement"},
            {"disposition": "drop", "reason": "history"},
            {"disposition": "drop", "reason": "history"},
            {"disposition": "drop", "reason": "history"},
        ),
        "shell": {"fate": "retire", "successor": hub},
    }
    review_id = emit_proposal(store, candidate, rationale="fold into the hub")
    assert review_id is not None

    rec = doors.apply_compact(store, review_id, actor="garden-consumer")
    assert "schema\nmigration." in _body(store, hub) or "schema migration." in _body(
        store, hub
    )
    retired, superseded_by, _meta = _refs_row(store, target)
    assert retired is True
    assert superseded_by == f"me{hub}"

    counts = doors.undo_compact(store, rec["compact_id"], actor="fixture")
    assert counts["edits_restored"] == 1
    retired, superseded_by, _meta = _refs_row(store, target)
    assert retired is False
    assert _body(store, target) == SHELL_BODY
    assert _body(store, hub) == hub_body


def test_compact_related_includes_recall_and_restated(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The brief's move destinations: +recall neighbours, restated matches."""
    keeper = _memory(store, "The keeper holds the claim.\n")
    target = _memory(store, SHELL_BODY, meta={"expires": "2020-01-01T00:00:00+00:00"})
    neighbour = _memory(store, "A neighbouring memory body.\n")
    _card(store, target, "the same card text")
    _card(store, neighbour, "the same card text")
    rid = emit_proposal(
        store,
        cand.GardenCandidate(
            detector="restated_claim",
            action="rewrite",
            target_kind="ref",
            target_id=target,
            other_id=keeper,
            title=f"me{target} restates a claim in me{keeper}",
            evidence={"hub": "me0", "matches": []},
            payload={"base_sha": "x", "keeper": f"me{keeper}", "ops": []},
        ),
        rationale="sentence match",
    )
    assert rid is not None
    from psycopg import Connection

    from precis.store._chunks_ops import _prepare_filtered_ann

    issued: list[tuple[str, Any]] = []
    real_execute = Connection.execute

    def spy(self: Connection, query: Any, params: Any = None, **kw: Any) -> Any:
        if isinstance(query, str) and "AS q(rid, v)" in query:
            issued.append((query, params))
        return real_execute(self, query, params, **kw)

    monkeypatch.setattr(Connection, "execute", spy)
    # Include retired memories and body chunks to exercise both ANN filters.
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO refs (kind, title, retired_at) "
            "SELECT CASE WHEN g % 4 = 0 THEN 'paper' ELSE 'memory' END, "
            "'compact profile ' || g, CASE WHEN g % 4 = 1 THEN now() END "
            "FROM generate_series(1, 6000) g",
        )
        conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
            "SELECT ref_id, CASE WHEN g % 4 = 2 THEN 0 ELSE -1 END, "
            "CASE WHEN g % 4 = 2 THEN 'memory_body' ELSE 'card_combined' END, "
            "title, '{}'::jsonb FROM generate_series(1, 6000) g "
            "JOIN refs ON title = 'compact profile ' || g",
        )
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status, attempts) "
            "SELECT c.chunk_id, em.name, "
            "('[10,' || ((c.ref_id % 700) * 0.002)::text || "
            "repeat(',0.02', em.dim - 2) || ']')::vector, 'ok', 1 "
            "FROM chunks c CROSS JOIN embedders em "
            "WHERE em.is_default AND c.text LIKE 'compact profile %'",
        )
        # Give the closest ineligible rows the same vector as the target.
        # The equality lookup must honor the same scope as the ANN leg.
        conn.execute(
            "UPDATE chunk_embeddings ce SET vector = ("
            "SELECT te.vector FROM chunk_embeddings te "
            "JOIN chunks tc ON tc.chunk_id = te.chunk_id "
            "WHERE tc.ref_id = %s AND tc.chunk_kind = 'card_combined') "
            "FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
            "WHERE ce.chunk_id = c.chunk_id "
            "AND r.title IN ('compact profile 1', 'compact profile 2', "
            "'compact profile 4')",
            (target,),
        )
        conn.execute("ANALYZE refs; ANALYZE chunks; ANALYZE chunk_embeddings")
    candidate = _compact_candidate(store, target)
    assert candidate.evidence["related"]["recall"] == [neighbour]
    assert keeper in candidate.evidence["related"]["restated"]
    ((sql, params),) = issued
    with store.pool.connection() as conn:
        _prepare_filtered_ann(conn, cand._COMPACT_RECALL_PROBE)
        plan = "\n".join(
            str(row[0])
            for row in conn.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params)
        )
    assert "Index Scan using chunk_embeddings_vec_hnsw" in plan, plan
    assert "chunk_embeddings_memory_exact_idx" in plan, plan
    assert "Seq Scan on chunk_embeddings" not in plan, plan
    assert _exec_ms(plan) < cand.DETECTOR_DEADLINE_S * 1000


def _zero_card_vector(store: Store, ref_id: int) -> None:
    """Overwrite a memory's stored card vector with all zeros (cosine -> NaN).

    The mock embedder never yields a zero vector, so go through SQL.
    ``enable_indexscan = off`` is not needed here: the fixture corpus is tiny,
    so the planner scans sequentially and returns the zero row.
    """
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunk_embeddings ce SET vector = "
            "('[' || array_to_string(array_fill(0, ARRAY[em.dim]), ',') || ']')"
            "::vector FROM chunks c, embedders em "
            "WHERE ce.chunk_id = c.chunk_id AND c.ref_id = %s "
            "AND c.chunk_kind = 'card_combined' AND em.name = ce.embedder",
            (ref_id,),
        )


def _expired_memory(store: Store) -> int:
    return _memory(store, SHELL_BODY, meta={"expires": "2020-01-01T00:00:00+00:00"})


def test_compact_recall_empty_for_zero_vector_target(store: Store) -> None:
    """A firing memory whose card vector is all zeros recalls nothing (NaN)."""
    target = _expired_memory(store)
    neighbour = _memory(store, "A neighbouring memory body.\n")
    _card(store, target, "the same card text")
    _card(store, neighbour, "the same card text")
    _zero_card_vector(store, target)
    candidate = _compact_candidate(store, target)
    assert candidate.evidence["related"]["recall"] == []


def test_compact_recall_drops_zero_vector_neighbour(store: Store) -> None:
    """A zero-vector neighbour (NaN distance) is not recalled; a normal one is."""
    target = _expired_memory(store)
    good = _memory(store, "A good neighbouring body.\n")
    zero = _memory(store, "A zero-vector neighbouring body.\n")
    _card(store, target, "the same card text")
    _card(store, good, "the same card text")
    _card(store, zero, "the same card text")
    _zero_card_vector(store, zero)
    recall = _compact_candidate(store, target).evidence["related"]["recall"]
    assert good in recall
    assert zero not in recall


def test_compact_related_restated_keeper_side(store: Store) -> None:
    """The keeper half of a restated_claim match — the proposal targets
    another memory but names this ref as its keeper — still lands in
    related.restated. gr800411 moved that lookup off the corpus-wide OR
    scan onto a keeper-keyed index probe scoped to the firing refs."""
    keeper = _memory(
        store,
        "The keeper holds the claim.\n",
        meta={"expires": "2020-01-01T00:00:00+00:00"},
    )
    restating = _memory(store, "A memory restating the keeper's claim.\n")
    rid = emit_proposal(
        store,
        cand.GardenCandidate(
            detector="restated_claim",
            action="rewrite",
            target_kind="ref",
            target_id=restating,
            other_id=keeper,
            title=f"me{restating} restates a claim in me{keeper}",
            evidence={"hub": "me0", "matches": []},
            payload={"base_sha": "x", "keeper": f"me{keeper}", "ops": []},
        ),
        rationale="sentence match",
    )
    assert rid is not None
    candidate = _compact_candidate(store, keeper)
    assert restating in candidate.evidence["related"]["restated"]


def _seed_busy_target(store: Store, target: int) -> None:
    """Unrelated target reviews and newer, resolved retirement proposals."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO reviews (target_kind, target_id, actor, content_sha, "
            "verdict, note) SELECT 'ref', %s, 'graph-garden', 'sha', "
            "'proposed', 'unrelated proposal' FROM generate_series(1, 20000)",
            (target,),
        )
        conn.execute(
            "WITH proposals AS ("
            "INSERT INTO reviews (target_kind, target_id, actor, content_sha, "
            "verdict, note) SELECT 'ref', %s, 'graph-garden', 'sha', "
            '\'proposed\', \'{"garden": {"action": "retire"}}\' '
            " FROM generate_series(1, %s) RETURNING review_id) "
            "INSERT INTO reviews (target_kind, target_id, actor, content_sha, "
            "verdict, note) SELECT 'ref', %s, 'garden-consumer', 'sha', "
            "'rejected', '{\"garden\": {\"resolves\": ' || review_id || '}}' "
            "FROM proposals",
            (target, cand.COMPACT_KEEPER_HISTORY_CAP + 1, target),
        )
        conn.execute("ANALYZE reviews")


def _seed_reviews_corpus(store: Store) -> None:
    """A prod-shaped ``reviews`` ledger for plan evidence (gr800411):
    tens of thousands of unrelated rows, decided garden history (the
    'proposed' verdict survives a decision — it appends a resolves row),
    and keeper-bearing proposals naming other refs."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO reviews (target_kind, target_id, actor, content_sha, "
            "verdict, note) SELECT 'ref', g, 'other-agent', 'sha', 'approved', "
            "'unrelated review ' || g FROM generate_series(1, 30000) g"
        )
        conn.execute(
            "INSERT INTO reviews (target_kind, target_id, actor, content_sha, "
            "verdict, note) SELECT 'ref', 900000 + g, 'graph-garden', 'sha', "
            '\'proposed\', \'{"garden":{"v":1,"key":"k\' || g || \'",'
            '"detector":"dup_pair"}}\' FROM generate_series(1, 3000) g'
        )
        conn.execute(
            "INSERT INTO reviews (target_kind, target_id, actor, content_sha, "
            "verdict, note) SELECT 'ref', 950000 + g, 'graph-garden', 'sha', "
            '\'proposed\', \'{"garden":{"v":1,"detector": "restated_claim",'
            '"payload":{"keeper": "me\' || (800000 + g) || \'"}}}\' '
            "FROM generate_series(1, 1500) g"
        )
        conn.execute("ANALYZE reviews")


def _exec_ms(analyzed_plan: str) -> float:
    match = re.search(r"Execution Time: ([0-9.]+) ms", analyzed_plan)
    assert match is not None
    return float(match.group(1))


def test_compact_related_keeper_lookup_scoped_to_firing_refs(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr800411: the keeper half of the restated match probes
    reviews_garden_keeper_idx by the firing refs' handles — the
    actor-scoped read it replaced re-read every 'proposed' garden row,
    decided ones included (decisions append rows; they never rewrite
    the proposal's verdict)."""
    from psycopg import Connection

    keeper = _memory(
        store,
        "The keeper holds the claim.\n",
        meta={"expires": "2020-01-01T00:00:00+00:00"},
    )
    restating = _memory(store, "A memory restating the keeper's claim.\n")
    bystander = _memory(store, "A memory another proposal keeps.\n")
    restating2 = _memory(store, "A memory restating the bystander's claim.\n")

    def emit_restated(target: int, keep: int) -> None:
        rid = emit_proposal(
            store,
            cand.GardenCandidate(
                detector="restated_claim",
                action="rewrite",
                target_kind="ref",
                target_id=target,
                other_id=keep,
                title=f"me{target} restates a claim in me{keep}",
                evidence={"hub": "me0", "matches": []},
                payload={"base_sha": "x", "keeper": f"me{keep}", "ops": []},
            ),
            rationale="sentence match",
        )
        assert rid is not None

    emit_restated(restating, keeper)
    emit_restated(restating2, bystander)
    issued: list[tuple[str, Any]] = []
    real_execute = Connection.execute

    def spy(self: Connection, query: Any, params: Any = None, **kw: Any) -> Any:
        if isinstance(query, str) and "CROSS JOIN LATERAL" in query:
            issued.append((query, params))
        return real_execute(self, query, params, **kw)

    monkeypatch.setattr(Connection, "execute", spy)
    candidate = _compact_candidate(store, keeper)
    assert restating in candidate.evidence["related"]["restated"]
    assert restating2 not in candidate.evidence["related"]["restated"]
    assert issued and all(
        p is not None and p["keepers"] == [f"me{keeper}"] for _q, p in issued
    )
    # The lookup is CHOSEN by the keeper index under normal planner
    # settings once the ledger carries a representative mix — the
    # profiling evidence gr800411 asked for (review td800465).
    _seed_reviews_corpus(store)
    sql, params = issued[0]
    with store.pool.connection() as conn:
        plan = "\n".join(
            str(r[0]) for r in conn.execute("EXPLAIN " + sql, params).fetchall()
        )
        analyzed = "\n".join(
            str(r[0])
            for r in conn.execute("EXPLAIN (ANALYZE) " + sql, params).fetchall()
        )
    assert "reviews_garden_keeper_idx" in plan, plan
    assert "Seq Scan on reviews" not in plan, plan
    assert _exec_ms(analyzed) < cand.DETECTOR_DEADLINE_S * 1000
    # Detector level: the whole compact pass over the seeded ledger stays
    # inside the deadline the 100%-skip alerts measured it missing — and
    # the firing candidate comes back, not just an empty pass.
    start = time.monotonic()
    got = {c.target_id for c in cand.compact_candidates(store)}
    assert time.monotonic() - start < cand.DETECTOR_DEADLINE_S
    assert keeper in got


def test_compact_related_keeper_history_capped_at_live_undecided(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr800411 (review td800465): the busy keeper — the firing keeper's
    own decided history sits in the keeper-index span. The lateral read
    pages the composite (keeper, target_id, review_id) index in its own
    order and the LIMIT stops it at COMPACT_KEEPER_HISTORY_CAP raw rows
    regardless of how many partners qualify — decided rows die per page
    row in the resolves-index subplan, duplicate proposals cost no extra
    fetches, and the 400-row history tail past the page is never read.
    The partner LIMIT still caps reported partners at
    COMPACT_RELATED_CAP."""
    from psycopg import Connection

    keeper = _memory(
        store,
        "The keeper holds the claim.\n",
        meta={"expires": "2020-01-01T00:00:00+00:00"},
    )
    # Decided-only partners come first so their ids sit at the bottom of
    # the keeper's target order — the scan must read and reject them
    # inside the plan. A live non-memory ref with an undecided proposal
    # exercises the liveness half of the partner filter.
    decided_partners = [
        _memory(store, f"A decided restating memory ({i}).\n") for i in range(8)
    ]
    task = store.insert_ref(kind="todo", slug=None, title="Follow up", meta={})
    partners = [
        _memory(store, f"A memory restating the keeper's claim ({i}).\n")
        for i in range(cand.COMPACT_RELATED_CAP + 6)
    ]

    def emit_restated(target: int, keep: int, *, key: str | None = None) -> int:
        rid = emit_proposal(
            store,
            cand.GardenCandidate(
                detector="restated_claim",
                action="rewrite",
                target_kind="ref",
                target_id=target,
                other_id=keep,
                title=f"me{target} restates a claim in me{keep}",
                evidence={"hub": "me0", "matches": []},
                payload={"base_sha": "x", "keeper": f"me{keep}", "ops": []},
            ),
            rationale="sentence match",
            key=key,
        )
        assert rid is not None
        return rid

    for target in decided_partners:
        rid = emit_restated(target, keeper)
        assert (
            resolve_proposal(store, rid, actor="fixture", verdict="rejected")
            is not None
        )
    emit_restated(int(task.id), keeper, key="task-restated")
    for target in partners:
        emit_restated(target, keeper)
    # Repeated proposals for the same partner (review td800465): two more
    # undecided rows under fresh keys, plus a decided duplicate on
    # partners[10] — the partner still qualifies once via its undecided
    # row, and each partner may only ever be returned once.
    for i in range(2):
        emit_restated(partners[3], keeper, key=f"restated-dup-{i}")
    dup_decided = emit_restated(partners[10], keeper, key="restated-dec-dup")
    assert (
        resolve_proposal(store, dup_decided, actor="fixture", verdict="rejected")
        is not None
    )
    # Bulk decided history naming the firing keeper on long-gone targets —
    # the ledger profile a long-lived keeper accumulates. These ids sit
    # past the partner cutoff, so a bounded scan never reaches them.
    # Each proposal carries its resolves row on the same target.
    with store.pool.connection() as conn:
        conn.execute(
            "WITH props AS (INSERT INTO reviews (target_kind, target_id, "
            "actor, content_sha, verdict, note) SELECT 'ref', 700000 + g, "
            "'graph-garden', 'sha', 'proposed', "
            '\'{"garden":{"v":1,"key":"kh\' || g || \'",'
            '"detector": "restated_claim","payload": {"keeper": "me\' || %s '
            "|| '\"}}}' FROM generate_series(1, %s) g "
            "RETURNING review_id, target_id) "
            "INSERT INTO reviews (target_kind, target_id, actor, content_sha, "
            "verdict, note) SELECT 'ref', p.target_id, 'garden-consumer', "
            "'sha', 'rejected', "
            '\'{"garden":{"v":1,"resolves": \' || p.review_id || \'}}\' '
            "FROM props p",
            (keeper, 400),
        )
        conn.execute("ANALYZE reviews")
    issued: list[tuple[str, Any]] = []
    real_execute = Connection.execute

    def spy(self: Connection, query: Any, params: Any = None, **kw: Any) -> Any:
        if isinstance(query, str) and "CROSS JOIN LATERAL" in query:
            issued.append((query, params))
        return real_execute(self, query, params, **kw)

    monkeypatch.setattr(Connection, "execute", spy)
    candidate = _compact_candidate(store, keeper)
    restated = candidate.evidence["related"]["restated"]
    # The CAP smallest live, undecided partners — decided proposals on
    # live partners and the bulk decided history contribute nothing.
    assert restated == sorted(partners)[: cand.COMPACT_RELATED_CAP]
    assert issued
    sql, params = issued[0]
    assert params["keepers"] == [f"me{keeper}"]
    with store.pool.connection() as conn:
        fetched = conn.execute(sql, params).fetchall()
    # The fetch itself is bounded — the LIMIT cap, not Python — and each
    # partner comes back exactly once regardless of duplicate proposals.
    assert len(fetched) <= cand.COMPACT_RELATED_CAP * len(params["keepers"])
    assert len({row[1] for row in fetched}) == len(fetched)
    # On the representative ledger both halves ride their indexes: the
    # keeper span and a resolves-index dive per candidate row.
    _seed_reviews_corpus(store)
    with store.pool.connection() as conn:
        plan = "\n".join(
            str(r[0]) for r in conn.execute("EXPLAIN " + sql, params).fetchall()
        )
        analyzed = "\n".join(
            str(r[0])
            for r in conn.execute("EXPLAIN (ANALYZE) " + sql, params).fetchall()
        )
    assert "reviews_garden_keeper_idx" in plan, plan
    assert "reviews_garden_resolves_idx" in plan, plan
    assert "Seq Scan on reviews" not in plan, plan
    assert _exec_ms(analyzed) < cand.DETECTOR_DEADLINE_S * 1000
    # How many index entries the outer scan actually reads (review
    # td800465): the inner LIMIT binds the walk at
    # COMPACT_KEEPER_HISTORY_CAP raw rows — the fixture's keeper span is
    # hundreds of rows, so the bound bites and the history tail past it
    # is never reached. The first 42 entries hold the eight decided
    # partners' rows, the todo proposal, and the 33 proposal rows on the
    # 30 partners (30 base + two undecided dups on partners[3] + a
    # decided dup on partners[10]); the remaining entries up to the cap
    # are bulk-history rows on refs that do not exist.
    scan = next(
        line
        for line in analyzed.splitlines()
        if "Index Scan using reviews_garden_keeper_idx" in line
        and "on reviews p" in line
    )
    match = re.search(r"actual time=[0-9.]+ rows=(\d+)", scan)
    assert match is not None, scan
    assert int(match.group(1)) == cand.COMPACT_KEEPER_HISTORY_CAP
    # Detector level: the compact pass returns the firing keeper's
    # candidate inside the deadline over the busy-keeper ledger.
    start = time.monotonic()
    got = {c.target_id for c in cand.compact_candidates(store)}
    assert time.monotonic() - start < cand.DETECTOR_DEADLINE_S
    assert keeper in got


def test_compact_related_keeper_row_bound_with_few_partners(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr800411 (review td800465, second half): the early-stop hole the
    partner cap could not close — a keeper whose eligible partners
    number under COMPACT_RELATED_CAP but whose decided history exceeds
    COMPACT_KEEPER_HISTORY_CAP raw rows. The probe must read at most the
    row bound even though every partner inside it qualifies, report all
    of them (fewer than the cap), and never touch the decided tail."""
    from psycopg import Connection

    keeper = _memory(
        store,
        "The keeper holds the claim.\n",
        meta={"expires": "2020-01-01T00:00:00+00:00"},
    )
    partners = [
        _memory(store, f"A memory restating the keeper's claim ({i}).\n")
        for i in range(3)
    ]
    for target in partners:
        rid = emit_proposal(
            store,
            cand.GardenCandidate(
                detector="restated_claim",
                action="rewrite",
                target_kind="ref",
                target_id=target,
                other_id=keeper,
                title=f"me{target} restates a claim in me{keeper}",
                evidence={"hub": "me0", "matches": []},
                payload={"base_sha": "x", "keeper": f"me{keeper}", "ops": []},
            ),
            rationale="sentence match",
        )
        assert rid is not None
    # Decided history several times larger than the row bound, naming
    # the keeper on long-gone targets — the ledger profile the alert
    # measured. Each proposal carries its resolves row on the same
    # target.
    with store.pool.connection() as conn:
        conn.execute(
            "WITH props AS (INSERT INTO reviews (target_kind, target_id, "
            "actor, content_sha, verdict, note) SELECT 'ref', 700000 + g, "
            "'graph-garden', 'sha', 'proposed', "
            '\'{"garden":{"v":1,"key":"kh\' || g || \'",'
            '"detector": "restated_claim","payload": {"keeper": "me\' || %s '
            "|| '\"}}}' FROM generate_series(1, %s) g "
            "RETURNING review_id, target_id) "
            "INSERT INTO reviews (target_kind, target_id, actor, content_sha, "
            "verdict, note) SELECT 'ref', p.target_id, 'garden-consumer', "
            "'sha', 'rejected', "
            '\'{"garden":{"v":1,"resolves": \' || p.review_id || \'}}\' '
            "FROM props p",
            (keeper, cand.COMPACT_KEEPER_HISTORY_CAP * 3),
        )
        conn.execute("ANALYZE reviews")
    issued: list[tuple[str, Any]] = []
    real_execute = Connection.execute

    def spy(self: Connection, query: Any, params: Any = None, **kw: Any) -> Any:
        if isinstance(query, str) and "CROSS JOIN LATERAL" in query:
            issued.append((query, params))
        return real_execute(self, query, params, **kw)

    monkeypatch.setattr(Connection, "execute", spy)
    candidate = _compact_candidate(store, keeper)
    # Every eligible partner sits inside the bound, so all report — the
    # run reports fewer than the cap because the history is capped, not
    # because partners were cut.
    assert candidate.evidence["related"]["restated"] == sorted(partners)
    assert issued
    sql, params = issued[0]
    assert params["history"] == cand.COMPACT_KEEPER_HISTORY_CAP
    _seed_reviews_corpus(store)
    with store.pool.connection() as conn:
        analyzed = "\n".join(
            str(r[0])
            for r in conn.execute("EXPLAIN (ANALYZE) " + sql, params).fetchall()
        )
    scan = next(
        line
        for line in analyzed.splitlines()
        if "Index Scan using reviews_garden_keeper_idx" in line
        and "on reviews p" in line
    )
    match = re.search(r"actual time=[0-9.]+ rows=(\d+)", scan)
    assert match is not None, scan
    # The span is ~3x the bound, yet the walk stops at the bound —
    # measured rows, not the planner's estimate.
    assert int(match.group(1)) == cand.COMPACT_KEEPER_HISTORY_CAP
    assert _exec_ms(analyzed) < cand.DETECTOR_DEADLINE_S * 1000
    # Detector level: the pass returns the firing keeper inside the
    # deadline over the bounded-history ledger.
    start = time.monotonic()
    got = {c.target_id for c in cand.compact_candidates(store)}
    assert time.monotonic() - start < cand.DETECTOR_DEADLINE_S
    assert keeper in got


def test_compact_related_keeper_pages_past_decided_history(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr800411 (review td800465, pre-land FIX): the two holes a fixed
    prefix could not close. One live partner carries decided history
    deeper than the page bound — qualification must cost its page rows
    only, not a second walk of its whole span (the reviews u probe is
    gone). And a pending partner whose rows sit beyond the first page
    must surface on a later pass: the saved cursor resumes mid-span
    instead of re-reading an unchanged prefix forever."""
    from psycopg import Connection

    keeper = _memory(
        store,
        "The keeper holds the claim.\n",
        meta={"expires": "2020-01-01T00:00:00+00:00"},
    )
    decided = _memory(store, "A live partner on old proposals.\n")
    pending = _memory(store, "A live partner past the first page.\n")
    # Index order is (target_id, review_id): decided's lower id puts its
    # span ahead of pending's row, so a page's worth of decided history
    # fills the first page before pending's proposal is reached.
    assert decided < pending
    with store.pool.connection() as conn:
        conn.execute(
            "WITH props AS (INSERT INTO reviews (target_kind, target_id, "
            "actor, content_sha, verdict, note) SELECT 'ref', %s, "
            "'graph-garden', 'sha', 'proposed', "
            '\'{"garden":{"v":1,"key":"kd\' || g || \'",'
            '"detector": "restated_claim","payload": {"keeper": "me\' || %s '
            "|| '\"}}}' FROM generate_series(1, %s) g "
            "RETURNING review_id) "
            "INSERT INTO reviews (target_kind, target_id, actor, content_sha, "
            "verdict, note) SELECT 'ref', %s, 'garden-consumer', 'sha', "
            "'rejected', "
            '\'{"garden":{"v":1,"resolves": \' || p.review_id || \'}}\' '
            "FROM props p",
            (decided, keeper, cand.COMPACT_KEEPER_HISTORY_CAP + 10, decided),
        )
        conn.execute("ANALYZE reviews")
    rid = emit_proposal(
        store,
        cand.GardenCandidate(
            detector="restated_claim",
            action="rewrite",
            target_kind="ref",
            target_id=pending,
            other_id=keeper,
            title=f"me{pending} restates a claim in me{keeper}",
            evidence={"hub": "me0", "matches": []},
            payload={"base_sha": "x", "keeper": f"me{keeper}", "ops": []},
        ),
        rationale="sentence match",
    )
    assert rid is not None
    issued: list[tuple[str, Any]] = []
    real_execute = Connection.execute

    def spy(self: Connection, query: Any, params: Any = None, **kw: Any) -> Any:
        if isinstance(query, str) and "CROSS JOIN LATERAL" in query:
            issued.append((query, params))
        return real_execute(self, query, params, **kw)

    monkeypatch.setattr(Connection, "execute", spy)
    # Pass 1: the page holds only decided's first CAP rows — every row
    # decided, so no partner reports — and the cursor still advances to
    # the page edge instead of re-reading the same prefix next pass.
    nxt: dict[str, int] = {}
    related = cand._compact_related(store, [keeper], cursors={}, next_cursors=nxt)
    assert related[keeper]["restated"] == []
    assert nxt[f"compact:restated:{keeper}:t"] == decided
    assert nxt[f"compact:restated:{keeper}:r"] > 0
    # Pass 2: the window resumes mid-span — decided's ten-row tail is
    # rejected inside the new page and the pending partner beyond the
    # first batch finally reports. A short page wraps the cursor.
    nxt2: dict[str, int] = {}
    related2 = cand._compact_related(store, [keeper], cursors=nxt, next_cursors=nxt2)
    assert related2[keeper]["restated"] == [pending]
    assert nxt2[f"compact:restated:{keeper}:t"] == 0
    # Plan level: the keeper-index read is the page scan on reviews p —
    # the per-partner reviews u re-walk is gone, and the resolves dives
    # run once per page row, bounded by the same row cap.
    assert issued
    sql, params = issued[0]
    _seed_reviews_corpus(store)
    with store.pool.connection() as conn:
        analyzed = "\n".join(
            str(r[0])
            for r in conn.execute("EXPLAIN (ANALYZE) " + sql, params).fetchall()
        )
    assert "on reviews u" not in analyzed, analyzed
    scan = next(
        line
        for line in analyzed.splitlines()
        if "Index Scan using reviews_garden_keeper_idx" in line
        and "on reviews p" in line
    )
    match = re.search(r"actual time=[0-9.]+ rows=(\d+)", scan)
    assert match is not None, scan
    assert int(match.group(1)) == cand.COMPACT_KEEPER_HISTORY_CAP
    dive = next(
        line
        for line in analyzed.splitlines()
        if "Index Scan using reviews_garden_resolves_idx" in line
    )
    loops = re.search(r"loops=(\d+)", dive)
    assert loops is not None, dive
    assert int(loops.group(1)) <= cand.COMPACT_KEEPER_HISTORY_CAP
    assert _exec_ms(analyzed) < cand.DETECTOR_DEADLINE_S * 1000


@pytest.mark.parametrize("target_matches", [0, cand.COMPACT_RELATED_CAP])
def test_compact_tick_reopens_for_a_new_keeper_page(
    store: Store, monkeypatch: pytest.MonkeyPatch, target_matches: int
) -> None:
    """The proposer sees later restated matches even after rejecting page one.

    The digest-scoped rejection re-asks whenever the visible restated
    page differs and suppresses the re-ask once a page combination
    repeats. The target side is a bounded page too (gr800411, review
    td800465), so with ``target_matches`` proposals on the firing ref
    every pass brings one fresh target-side row — a new digest each
    tick, each asked once — while an empty target side leaves only the
    keeper page cycling, so a wrap reaches a recorded digest and the
    re-ask is skipped."""
    monkeypatch.setattr(cand, "COMPACT_KEEPER_HISTORY_CAP", 1)
    older_keepers = [_memory(store, "An older keeper.") for _ in range(target_matches)]
    target = _memory(
        store, "The paged keeper.", meta={"expires": "2020-01-01T00:00:00+00:00"}
    )
    decided = _memory(store, "A decided partner.")
    pending = _memory(store, "A pending partner.")

    def restated(restating: int, keeper: int) -> int:
        review_id = emit_proposal(
            store,
            cand.GardenCandidate(
                detector="restated_claim",
                action="rewrite",
                target_kind="ref",
                target_id=restating,
                other_id=keeper,
                payload={"keeper": f"me{keeper}"},
            ),
            rationale="sentence match",
        )
        assert review_id is not None
        return review_id

    for keeper in older_keepers:
        restated(target, keeper)
    assert resolve_proposal(
        store, restated(decided, target), actor="fixture", verdict="rejected"
    )
    restated(pending, target)

    seen: list[list[int]] = []

    def reject(_store: Store, candidate: cand.GardenCandidate) -> Verdict:
        assert candidate.detector == "compact" and candidate.target_id == target
        related = candidate.evidence["related"]["restated"]
        assert set(map(str, related)) <= candidate.payload["shas"].keys()
        seen.append(related)
        return Verdict(accept=False, rationale="Keep the memory.")

    cursors: dict[str, int] = {}
    outcomes = []
    for _ in range(4):
        tick = run_garden_tick(
            store, passes=("memory",), cursors=cursors, propose=reject
        )
        outcomes.append(tick)
        cursors.update(tick.cursors)

    assert [tick.rejected for tick in outcomes] == (
        [1, 1, 0, 0] if target_matches == 0 else [1, 1, 1, 1]
    )
    assert [tick.skipped_rejected for tick in outcomes] == (
        [0, 0, 1, 1] if target_matches == 0 else [0, 0, 0, 0]
    )
    # One raw target row per pass at the monkeypatched history cap: the
    # empty case repeats page-one evidence on the wrap (skipped), the
    # busy target pages a fresh keeper-side row per pass.
    assert seen == (
        [older_keepers, older_keepers[: cand.COMPACT_RELATED_CAP - 1] + [pending]]
        if target_matches == 0
        else [
            [older_keepers[0]],
            [older_keepers[1], pending],
            [older_keepers[2]],
            [older_keepers[3]],
        ]
    )


def test_compact_related_bounded_to_firing_rows(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr732283: the window's per-ref neighbourhood work (an ANN card
    probe plus a pending-proposal scan per ref) outruns the 60 s
    detector deadline at scan_cap scale — it must run only for rows a
    trigger fires on."""
    firing = _memory(store, SHELL_BODY, meta={"expires": "2020-01-01T00:00:00+00:00"})
    quiet = [_memory(store, "A live claim.\n") for _ in range(3)]
    calls: dict[str, list[int]] = {}
    real_related = cand._compact_related
    real_dependants = cand._open_work_dependants

    def spy_related(store: Store, ids: list[int], **kw: Any) -> Any:
        calls["related"] = list(ids)
        return real_related(store, ids, **kw)

    def spy_dependants(store: Store, ids: list[int]) -> Any:
        calls["dependants"] = list(ids)
        return real_dependants(store, ids)

    monkeypatch.setattr(cand, "_compact_related", spy_related)
    monkeypatch.setattr(cand, "_open_work_dependants", spy_dependants)
    found = {c.target_id for c in cand.compact_candidates(store)}
    assert firing in found
    assert set(quiet).isdisjoint(found)
    # The neighbourhood and open-work scans may only ever see the rows a
    # trigger fired on — the quiet fixtures are proof non-firing window
    # rows stay out.
    assert firing in calls["related"]
    assert set(quiet).isdisjoint(calls["related"])
    assert firing in calls["dependants"]
    assert set(quiet).isdisjoint(calls["dependants"])


def test_compact_resumes_inside_window_when_candidate_cap_fills(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = {"expires": "2020-01-01T00:00:00+00:00"}
    first = _memory(store, SHELL_BODY, meta=meta)
    second = _memory(store, SHELL_BODY, meta=meta)
    monkeypatch.setattr(cand, "COMPACT_CANDIDATE_CAP", 1)
    cursors: dict[str, int] = {}
    found = cand.compact_candidates(store, next_cursors=cursors)
    assert [candidate.target_id for candidate in found] == [first]
    assert cursors == {"compact:memory": first}
    found = cand.compact_candidates(store, cursors=cursors)
    assert [candidate.target_id for candidate in found] == [second]


def test_compact_starved_budget_parks_the_page(store: Store) -> None:
    """gr800411 (review td800465): a compact candidate the proposal
    budget cannot reach must not lose the page its detector consumed —
    the restated cursors park at their incoming positions and the memory
    window rewinds, so the next tick retries the same evidence instead
    of walking a fresh page past unseen partners every starved tick."""
    firing = _memory(
        store,
        "A memory owing compaction.\n",
        meta={"expires": "2020-01-01T00:00:00+00:00"},
    )
    restating = _memory(store, "A memory restating the firing claim.\n")
    rid = emit_proposal(
        store,
        cand.GardenCandidate(
            detector="restated_claim",
            action="rewrite",
            target_kind="ref",
            target_id=restating,
            other_id=firing,
            payload={"keeper": f"me{firing}"},
        ),
        rationale="sentence match",
    )
    assert rid is not None

    def never(_store: Store, _c: cand.GardenCandidate) -> Verdict:
        raise AssertionError("the starved budget must not reach the proposer")

    tick = run_garden_tick(
        store, passes=("memory",), max_proposals=0, propose=never, cursors={}
    )
    assert tick.candidates == 1
    assert tick.proposals == 0
    # The window rewinds to just before the starved candidate so the next
    # tick re-emits it, and both restated pages park at their incoming
    # (empty) positions — the page rows are retried, not passed unseen.
    assert tick.cursors["compact:memory"] == firing - 1
    for suffix in ("t", "r", "tr"):
        assert f"compact:restated:{firing}:{suffix}" not in tick.cursors
    # An incoming page position is restored verbatim, not zeroed: the
    # keeper page read past restating+1 finds nothing, wraps, and the
    # park puts the saved position back.
    tick2 = run_garden_tick(
        store,
        passes=("memory",),
        max_proposals=0,
        propose=never,
        cursors={f"compact:restated:{firing}:t": restating + 1},
    )
    assert tick2.cursors[f"compact:restated:{firing}:t"] == restating + 1
    assert tick2.cursors["compact:memory"] == firing - 1


@pytest.mark.parametrize("origin", ["generated", "human"])
def test_compact_consumer_approves_but_never_applies(
    store: Store, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    """The consumer records the approval and holds for the explicit door."""
    monkeypatch.setenv("PRECIS_GARDEN_MEMORY_APPLY", "1")
    target, review_id, _candidate = _proposal(
        store,
        SHELL_BODY,
        origin=origin,
        meta={"expires": "2020-01-01T00:00:00+00:00"},
        plan=_keep_plan,
    )

    def approve(_store: Store, _prop: Any) -> ConsumerVerdict:
        return ConsumerVerdict(
            verdict="approve", why="the plan preserves every claim", model="fx"
        )

    report = consume_proposals(store, review=approve)
    assert report.applied == 0
    assert report.held == 1
    assert {p.review_id for p in pending_proposals(store)} == {review_id}
    retired, _sup, meta = _refs_row(store, target)
    assert retired is False
    assert "garden_compact" not in meta
    assert _body(store, target) == SHELL_BODY

    hold = proposal_holds(store, [review_id])[review_id]
    if origin == "generated":
        assert hold["held"] == "explicit_apply"
        assert report.digest_todo is None
        return

    assert hold["held"] == "human"
    assert hold["verdict"] == "approve"
    assert hold["judge_why"] == "the plan preserves every claim"
    assert report.digest_todo is not None
    with pytest.raises(MergeRefused, match="needs a human"):
        doors.apply_compact(store, review_id, actor="fixture")

    garden._accept(
        argparse.Namespace(review_id=str(review_id), by="reto", why="read the plan"),
        store,
    )
    assert _body(store, target).strip() == "Summary."
    assert pending_proposals(store) == []
    (decision,) = [
        item
        for _, _, _, note in _review_rows(store, target)
        if note
        and (item := json.loads(note).get("garden", {})).get("resolves") == review_id
    ]
    assert decision["why"] == "human ruling by reto: read the plan"


def test_compact_both_restatement_pages_keep_unsurfaced_matches(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from psycopg import Connection

    monkeypatch.setattr(cand, "COMPACT_RELATED_CAP", 2)
    target = _memory(store, "The firing memory.")
    keepers = [_memory(store, "A keeper.") for _ in range(3)]
    restating = [_memory(store, "A restating memory.") for _ in range(3)]
    _seed_busy_target(store, target)
    for source, keeper in [(target, k) for k in keepers] + [
        (r, target) for r in restating
    ]:
        assert emit_proposal(
            store,
            cand.GardenCandidate(
                detector="restated_claim",
                action="rewrite",
                target_kind="ref",
                target_id=source,
                other_id=keeper,
                payload={"keeper": f"me{keeper}"},
            ),
            rationale="sentence match",
        )
    _seed_reviews_corpus(store)
    issued: list[tuple[str, Any]] = []
    real_execute = Connection.execute

    def spy(self: Connection, query: Any, params: Any = None, **kw: Any) -> Any:
        if isinstance(query, str) and "p.review_id > k.at" in query:
            issued.append((query, params))
        return real_execute(self, query, params, **kw)

    monkeypatch.setattr(Connection, "execute", spy)
    cursors: dict[str, int] = {}
    for keeper, restater in zip(keepers, restating, strict=True):
        nxt: dict[str, int] = {}
        related = cand._compact_related(
            store, [target], cursors=cursors, next_cursors=nxt
        )
        assert related[target]["restated"] == [keeper, restater]
        cursors = nxt
    assert not any(cursors.values())
    query, params = issued[0]
    with store.pool.connection() as conn:
        plan = "\n".join(
            str(r[0])
            for r in conn.execute("EXPLAIN (ANALYZE, BUFFERS) " + query, params)
        )
    assert "reviews_garden_restated_target_idx" in plan, plan
    assert "Seq Scan on reviews" not in plan, plan
    assert _exec_ms(plan) < cand.DETECTOR_DEADLINE_S * 1000


def test_compact_proposer_error_retries_page_after_later_window(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cand, "COMPACT_CANDIDATE_CAP", 1)
    first, later = [
        _memory(
            store, "An expired memory.", meta={"expires": "2020-01-01T00:00:00+00:00"}
        )
        for _ in range(2)
    ]
    keeper = _memory(store, "A keeper.")
    assert emit_proposal(
        store,
        cand.GardenCandidate(
            detector="restated_claim",
            action="rewrite",
            target_kind="ref",
            target_id=first,
            other_id=keeper,
            payload={"keeper": f"me{keeper}"},
        ),
        rationale="sentence match",
    )
    attempts: list[tuple[int, list[int]]] = []

    def propose(_store: Store, candidate: cand.GardenCandidate) -> Verdict:
        attempts.append(
            (candidate.target_id, candidate.evidence["related"]["restated"])
        )
        if candidate.target_id == first:
            raise RuntimeError("persistent proposer failure")
        return Verdict(accept=False, rationale="Keep the memory.")

    cursors: dict[str, int] = {}
    for _ in range(4):
        tick = run_garden_tick(
            store, passes=("memory",), cursors=cursors, propose=propose
        )
        cursors.update(tick.cursors)
    assert attempts == [(first, [keeper]), (later, []), (first, [keeper])]

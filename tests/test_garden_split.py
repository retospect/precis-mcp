"""grab_bag split detection, apply_split and undo_split on dev-DB fixtures."""

from __future__ import annotations

import argparse
import json
import re
import time
from typing import Any

import pytest

from precis.cli.garden import _undo
from precis.embedder import MockEmbedder
from precis.errors import BadInput
from precis.graph.garden import apply as doors
from precis.graph.garden import candidates as cand
from precis.graph.garden import proposer, runner
from precis.graph.garden.proposals import (
    emit_proposal,
    key_block,
    pending_proposals,
    record_rejection,
)
from precis.graph.garden.proposer import Verdict
from precis.handlers.python import PythonHandler
from precis.store import Store
from precis.store.types import ChunkInsert, Tag
from tests.test_garden_memory_apply import _body, _links

# Three topics in four bullets: rg, scheduler/embedder, semanticscholar.
TOPIC_A = (
    "- rg -rn mangles ripgrep output because -r means replace text; "
    "always use rg -n for line numbers.\n"
)
TOPIC_B = (
    "- queue latency spikes came from the scheduler's per-cadence bound, "
    "not from pgbouncer saturation.\n"
)
TOPIC_B2 = (
    "- the embedder 429 response falls back to lexical search for that "
    "one scheduler tick only.\n"
)
TOPIC_C = (
    "- semanticscholar DOI lookup takes the bare doi string, never "
    "a doi.org prefixed URL.\n"
)
BODY = "# Cleanup notes\n" + TOPIC_A + TOPIC_B + TOPIC_B2 + TOPIC_C


def _hub(store: Store) -> int:
    ref = store.insert_ref(kind="memory", slug=None, title="Hub index")
    store.chunks.insert_chunks(
        ref.id,
        [ChunkInsert(ord=0, text="Index.\n", meta={"chunk_kind": "memory_body"})],
    )
    store.add_tag(ref.id, Tag.open("section:index"), set_by="system")
    store.add_tag(ref.id, Tag.open("SPACE:repo-dev"), set_by="system")
    return int(ref.id)


def _grab_bag(
    store: Store, body: str = BODY, *, title: str = "Cleanup notes", hub: int | None
) -> int:
    from precis.store.revision_context import revision_context

    with revision_context(
        "split fixture",
        actor="fixture",
        trust_origin="generated",
        trust_actor_type="agent",
    ):
        ref = store.insert_ref(kind="memory", slug=None, title=title)
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=body, meta={"chunk_kind": "memory_body"})],
        )
    store.add_tag(ref.id, Tag.open("section:gotchas"), set_by="system")
    store.add_tag(ref.id, Tag.open("SPACE:repo-dev"), set_by="system")
    if hub is not None:
        store.add_link(src_ref_id=ref.id, dst_ref_id=hub, relation="part-of")
    return int(ref.id)


class _StubEmbedder(MockEmbedder):
    def __init__(self, model: str, dim: int) -> None:
        super().__init__(model=model, dim=dim)
        self.batches: list[list[str]] = []
        self.vectors: dict[str, list[float]] = {}

    @property
    def is_production(self) -> bool:
        return True

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.batches.append(list(texts))
        return [
            self.vectors.get(text, [1.0] + [0.0] * (self.dim - 1)) for text in texts
        ]


@pytest.fixture
def embedder(store: Store, monkeypatch: pytest.MonkeyPatch) -> _StubEmbedder:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT name, dim FROM embedders WHERE is_default = TRUE ORDER BY name LIMIT 1"
        ).fetchone()
    assert row is not None
    stub = _StubEmbedder(str(row[0]), int(row[1]))
    monkeypatch.setattr(
        "precis.embedder.make_embedder_from_config", lambda *a, **kw: stub
    )
    return stub


def _topic_vectors(embedder: _StubEmbedder) -> None:
    """Three orthogonal topics; the scheduler sentences share one."""
    embedder.vectors[TOPIC_A.rstrip()] = [1.0, 0.0, 0.0] + [0.0] * (embedder.dim - 3)
    embedder.vectors[TOPIC_B.rstrip()] = [0.0, 1.0, 0.0] + [0.0] * (embedder.dim - 3)
    embedder.vectors[TOPIC_B2.rstrip()] = [0.0, 0.99, 0.14] + [0.0] * (embedder.dim - 3)
    embedder.vectors[TOPIC_C.rstrip()] = [0.0, 0.0, 1.0] + [0.0] * (embedder.dim - 3)


def _candidate(store: Store, target: int) -> cand.GardenCandidate:
    return next(c for c in cand.grab_bag_candidates(store) if c.target_id == target)


def _children(candidate: cand.GardenCandidate) -> list[dict[str, object]]:
    s = [sent["span"] for sent in candidate.evidence["sentences"]]
    return [
        {
            "title": "rg -rn rewrites matches to n; always use rg -n",
            "section": "gotchas",
            "spans": [s[0]],
        },
        {
            "title": "scheduler cadence bound caused the latency and 429",
            "section": "reference",
            "spans": [s[1], s[2]],
        },
        {
            "title": "semanticscholar takes the bare DOI, not a doi.org URL",
            "section": "gotchas",
            "spans": [s[3]],
        },
    ]


def _propose(
    store: Store, candidate: cand.GardenCandidate, *, fate: str | None = None
) -> int:
    candidate.payload["children"] = _children(candidate)
    if fate is not None:
        candidate.payload["parent_fate"] = fate
    if fate == "keep":
        candidate.payload["keep_body"] = "Index of three claims; see children."
    review_id = emit_proposal(
        store, candidate, rationale="Each child states one claim."
    )
    assert review_id is not None
    return review_id


def test_grab_bag_is_memory_pass_not_default(store: Store) -> None:
    assert "grab_bag" in cand.detectors_for(("memory",))
    assert "grab_bag" not in cand.detectors_for(("all",))
    assert "grab_bag" in cand.detectors_for(("all", "memory"))


def test_title_leg_flags_multi_claim_titles(store: Store) -> None:
    hub = _hub(store)
    flagged = [
        _grab_bag(store, "A body.\n", title=t, hub=hub)
        for t in (
            "Two things, kept separate",
            "draft conversion method and gotchas",
            "ingest/worker notes",
            "waves 1-3 cleanup",
        )
    ]
    clean = _grab_bag(store, "A body.\n", title="rg flag gotcha", hub=hub)
    found = {c.target_id for c in cand.grab_bag_candidates(store)}
    assert set(flagged) <= found
    assert clean not in found


def test_body_leg_clusters_three_topics(store: Store, embedder: _StubEmbedder) -> None:
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    found = _candidate(store, target)
    assert found.detector == "grab_bag"
    assert found.action == "split"
    assert found.evidence["items"] == 5
    assert found.evidence["clusters"] == [[0], [1, 2], [3]]
    assert found.evidence["parents"] == [hub]
    assert found.payload["base_sha"] == found.evidence["content_sha"]
    assert found.payload["hub"] == hub
    assert len(embedder.batches) == 1
    spans = found.evidence["sentences"]
    assert _body(store, target) == BODY
    for sent in spans:
        assert BODY[sent["span"][0] : sent["span"][1]] == sent["text"]


def test_single_topic_body_is_not_a_candidate(
    store: Store, embedder: _StubEmbedder
) -> None:
    hub = _hub(store)
    target = _grab_bag(
        store,
        TOPIC_B + TOPIC_B + TOPIC_B2 + TOPIC_B2,
        title="Scheduler gotchas",
        hub=hub,
    )
    assert [c.target_id for c in cand.grab_bag_candidates(store)] == []
    assert target is not None


def test_apply_split_retire_mints_children_and_tombstone(
    store: Store, embedder: _StubEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    children = _children(candidate)
    children[0]["links"] = [{"target": f"me{hub}", "relation": "cites"}]
    candidate.payload["children"] = children
    review_id = emit_proposal(
        store, candidate, rationale="Each child states one claim."
    )
    assert review_id is not None
    before = _links(store, target)

    # The apply recheck's restated-claim detector loads service
    # configuration for its embeddings (main's 7ebe659048); the no-config
    # rule this test guards is the split-link resolution's own.
    from precis.config import load_config as real_load_config

    real_split_link_target = doors._split_link_target
    resolving_link = False

    def guarded_split_link_target(store: Store, raw: Any) -> tuple[int, int | None]:
        nonlocal resolving_link
        resolving_link = True
        try:
            return real_split_link_target(store, raw)
        finally:
            resolving_link = False

    def unexpected_config_load() -> Any:
        if resolving_link:
            pytest.fail(
                "A memory split link should resolve without service configuration"
            )
        return real_load_config()

    monkeypatch.setattr(doors, "_split_link_target", guarded_split_link_target)
    monkeypatch.setattr("precis.config.load_config", unexpected_config_load)
    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )

    assert rec.split_id == f"garden-split:{target}:{review_id}"
    assert rec.parent_fate == "retire"
    assert len(rec.children) == 3
    assert (rec.children[0]["id"], hub, "cites") in {
        (link[1], link[3], link[5]) for link in _links(store, rec.children[0]["id"])
    }
    for child in rec.children:
        ref = store.get_ref(kind="memory", id=child["id"])
        assert ref is not None and ref.retired_at is None
        assert ref.title == next(
            c["title"]
            for c in candidate.payload["children"]
            if c["spans"] == child["spans"]
        )
        links = _links(store, child["id"])
        rels = {(link[1], link[3], link[5]) for link in links}
        assert (child["id"], hub, "part-of") in rels
        assert (child["id"], target, "derived-from") in rels
        acts = store.trust_acts_for("ref", child["id"])
        assert any(
            a["action"] == "consider"
            and a["reason"].startswith("kg-review:fixture-reviewer:")
            and a["reason"].endswith(":ok")
            for a in acts
        )
        tags = {str(t) for t in store.tags_for(child["id"])}
        assert "space:repo-dev" in tags
    assert _body(store, rec.children[0]["id"]) == TOPIC_A.rstrip()
    tomb = store.get_ref(kind="memory", id=target, include_deleted=True)
    assert tomb is not None and tomb.retired_at is not None
    assert tomb.meta["split_into"] == [c["id"] for c in rec.children]
    assert tomb.meta["superseded_by"] == f"me{hub}"
    assert tomb.meta["garden_retirement"]["retirement_id"] == rec.split_id
    assert tomb.meta["garden_retirement"]["children"] == [c["id"] for c in rec.children]
    assert not any(p.review_id == review_id for p in pending_proposals(store))
    # The parent's edges migrated onto the hub through the delete door.
    assert before
    assert all(link[1] != target for link in _links(store, target))


def test_apply_split_child_links_to_full_python_symbol(
    store: Store, embedder: _StubEmbedder
) -> None:
    store.upsert_kinds([PythonHandler.spec])
    intended = store.ensure_python_ref("pkg.runner.target", alias="r", file="runner.py")
    store.ensure_python_ref("target", alias="r", file="target.py")
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=_hub(store))
    candidate = _candidate(store, target)
    children = _children(candidate)
    children[0]["links"] = [
        {"target": "python:pkg.runner.target", "relation": "derived-from"}
    ]
    candidate.payload["children"] = children
    review_id = emit_proposal(
        store, candidate, rationale="Each child states one claim."
    )
    assert review_id is not None

    rec = doors.apply_split(store, review_id, actor="garden-consumer")

    links = store.links_for(rec.children[0]["id"], direction="out")
    assert {link.dst_ref_id for link in links if link.relation == "derived-from"} == {
        target,
        intended,
    }


def test_apply_split_child_links_dotted_python_alias_to_stored_anchor(
    store: Store, embedder: _StubEmbedder
) -> None:
    # td777008 review: split apply keeps its stored-anchor resolution. A
    # reviewed proposal naming a dotted root alias resolves by the stored
    # right-hand qualname — the same resolution the live doors give a
    # registered alias — so a valid proposal is not refused just because
    # the reviewer's spelling carries a dotted prefix. The module::member
    # reinterpretation stays scoped to the live link doors, which have a
    # booted hub to decide it; the garden worker has none. Only the
    # right-hand anchor exists in the store.
    store.upsert_kinds([PythonHandler.spec])
    intended = store.ensure_python_ref(
        "pkg.runner.target", alias="root.a", file="pkg/runner.py"
    )
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=_hub(store))
    candidate = _candidate(store, target)
    children = _children(candidate)
    children[0]["links"] = [
        {"target": "python:root.a::pkg.runner.target", "relation": "derived-from"}
    ]
    candidate.payload["children"] = children
    review_id = emit_proposal(
        store, candidate, rationale="Each child states one claim."
    )
    assert review_id is not None

    rec = doors.apply_split(store, review_id, actor="garden-consumer")

    links = store.links_for(rec.children[0]["id"], direction="out")
    assert {link.dst_ref_id for link in links if link.relation == "derived-from"} == {
        target,
        intended,
    }


def test_undo_split_restores_parent_and_retires_children(
    store: Store, embedder: _StubEmbedder
) -> None:
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    review_id = _propose(store, candidate)
    before_links = _links(store, target)

    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )
    counts = doors.undo_split(store, rec.split_id, actor="operator")

    assert counts["children_deleted"] == 3
    for child in rec.children:
        ref = store.get_ref(kind="memory", id=child["id"], include_deleted=True)
        assert ref is not None and ref.retired_at is not None
        assert _links(store, child["id"]) == []
    restored = store.get_ref(kind="memory", id=target)
    assert restored is not None and restored.retired_at is None
    assert "garden_retirement" not in restored.meta
    assert "split_into" not in restored.meta
    assert "superseded_by" not in restored.meta
    assert _body(store, target).encode("utf-8") == BODY.encode("utf-8")
    assert _links(store, target) == before_links
    assert key_block(store, "ref", target, candidate.key) == "rejected"
    assert emit_proposal(store, candidate, rationale="re-ask") is None


def test_apply_split_keep_shrinks_parent_and_undoes(
    store: Store, embedder: _StubEmbedder
) -> None:
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    review_id = _propose(store, candidate, fate="keep")

    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )

    assert rec.parent_fate == "keep"
    parent = store.get_ref(kind="memory", id=target)
    assert parent is not None and parent.retired_at is None
    assert _body(store, target) == "Index of three claims; see children."
    assert parent.meta["garden_split"]["split_id"] == rec.split_id
    stamp = next(
        a
        for a in reversed(store.trust_acts_for("ref", target))
        if a["action"] == "consider"
    )
    assert stamp["reason"].startswith("kg-review:fixture-reviewer:")
    assert stamp["reason"].endswith(":fixed")

    counts = doors.undo_split(store, rec.split_id, actor="operator")

    assert counts["children_deleted"] == 3
    assert _body(store, target).encode("utf-8") == BODY.encode("utf-8")
    parent = store.get_ref(kind="memory", id=target)
    assert parent is not None and "garden_split" not in parent.meta
    assert key_block(store, "ref", target, candidate.key) == "rejected"


def test_split_scope_refuses_foreign_spans_and_dup_spans(
    store: Store, embedder: _StubEmbedder
) -> None:
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    spans = [s["span"] for s in candidate.evidence["sentences"]]
    children = _children(candidate)
    children[0]["spans"] = [[spans[0][0], spans[0][1] + 1]]
    children[1]["spans"] = [spans[1], spans[1]]
    candidate.payload["children"] = children
    review_id = emit_proposal(store, candidate, rationale="bad spans")
    assert review_id is not None

    with pytest.raises(BadInput):
        doors.apply_split(
            store, review_id, actor="garden-consumer", model="fixture-reviewer"
        )
    assert _body(store, target).encode("utf-8") == BODY.encode("utf-8")
    assert store.get_ref(kind="memory", id=target) is not None


def test_reviewable_requires_a_children_plan(
    store: Store, embedder: _StubEmbedder
) -> None:
    from precis.graph.garden.consumer import _reviewable

    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    review_id = emit_proposal(store, candidate, rationale="no plan yet")
    assert review_id is not None
    (prop,) = [p for p in pending_proposals(store) if p.review_id == review_id]
    assert not _reviewable(prop)


def test_keep_split_without_a_named_hub_uses_the_index_ancestor(
    store: Store, embedder: _StubEmbedder
) -> None:
    """td626343: the children parent on the index hub, never the split parent."""
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    candidate.payload["hub"] = None
    review_id = _propose(store, candidate, fate="keep")

    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )

    assert rec.hub == hub
    for child in rec.children:
        rels = {(link[1], link[3], link[5]) for link in _links(store, child["id"])}
        assert (child["id"], hub, "part-of") in rels
        assert (child["id"], target, "part-of") not in rels


def test_retire_split_without_a_named_hub_uses_the_index_ancestor(
    store: Store, embedder: _StubEmbedder
) -> None:
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    candidate.payload["hub"] = None
    review_id = _propose(store, candidate)

    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )

    assert rec.hub == hub
    tomb = store.get_ref(kind="memory", id=target, include_deleted=True)
    assert tomb is not None and tomb.retired_at is not None
    assert tomb.meta["superseded_by"] == f"me{hub}"


def test_split_without_any_hub_ancestor_refuses(
    store: Store, embedder: _StubEmbedder
) -> None:
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=None)
    candidate = _candidate(store, target)
    assert candidate.payload["hub"] is None
    review_id = _propose(store, candidate)

    with pytest.raises(doors.MergeRefused):
        doors.apply_split(
            store, review_id, actor="garden-consumer", model="fixture-reviewer"
        )
    assert _body(store, target).encode("utf-8") == BODY.encode("utf-8")
    assert store.get_ref(kind="memory", id=target) is not None


def test_undo_split_refuses_a_relinked_child(
    store: Store, embedder: _StubEmbedder
) -> None:
    """td626343: an edge added after the split is intervening work undo
    may not delete."""
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    review_id = _propose(store, candidate)
    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )
    cid = int(rec.children[0]["id"])
    store.add_link(src_ref_id=hub, dst_ref_id=cid, relation="cites", set_by="agent")

    with pytest.raises(doors.MergeRefused):
        doors.undo_split(store, rec.split_id, actor="operator")

    assert store.get_ref(kind="memory", id=cid) is not None
    assert (hub, cid, "cites") in {
        (link[1], link[3], link[5]) for link in _links(store, hub)
    }
    assert store.get_ref(kind="memory", id=target) is None


def test_undo_split_refuses_an_edited_child(
    store: Store, embedder: _StubEmbedder
) -> None:
    from precis.store.revision_context import revision_context

    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    review_id = _propose(store, candidate, fate="keep")
    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )
    cid = int(rec.children[0]["id"])
    with revision_context(trust_origin="generated", trust_actor_type="agent"):
        store.chunks.replace_body_chunk(
            cid,
            "An intervening edit.",
            chunk_kind="memory_body",
            source="operator",
            reason="intervening edit",
        )

    with pytest.raises(doors.MergeRefused):
        doors.undo_split(store, rec.split_id, actor="operator")

    assert _body(store, cid) == "An intervening edit."
    assert _body(store, target) == "Index of three claims; see children."


def test_undo_split_refuses_a_retired_child(
    store: Store, embedder: _StubEmbedder
) -> None:
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    review_id = _propose(store, candidate)
    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )
    cid = int(rec.children[0]["id"])
    store.retire_ref(cid)

    with pytest.raises(doors.MergeRefused):
        doors.undo_split(store, rec.split_id, actor="operator")

    assert store.get_ref(kind="memory", id=cid) is None
    assert store.get_ref(kind="memory", id=target) is None


def _llm_result(text: str):
    from precis.utils.llm.router import LlmResult, Tier

    return LlmResult(
        text=text,
        cost_usd=None,
        turns_used=None,
        model="m",
        tier=Tier.MEDIUM,
        stop_reason="stop",
    )


def test_proposer_split_verdict_carries_the_plan(
    store: Store, embedder: _StubEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """td626343: a split verdict must keep the plan or the proposal can
    never become reviewable."""
    import json

    from precis.graph.garden import proposer
    from precis.utils.llm import router

    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    children = _children(candidate)
    reply = {
        "action": "split",
        "reason": "three independent claims",
        "children": children,
        "parent_fate": "keep",
        "keep_body": "Index of three claims; see children.",
        "hub": f"me{hub}",
    }
    monkeypatch.setattr(router, "route", lambda _req: _llm_result(json.dumps(reply)))
    verdict = proposer.propose_llm(store, candidate)
    assert verdict.accept and verdict.action == "split"
    assert verdict.payload_overrides == {
        "children": children,
        "parent_fate": "keep",
        "keep_body": "Index of three claims; see children.",
        "hub": f"me{hub}",
    }


def test_proposer_reads_nested_payload_overrides(
    store: Store, embedder: _StubEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt names payload_overrides.children — honour that shape too."""
    import json

    from precis.graph.garden import proposer
    from precis.utils.llm import router

    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    children = _children(candidate)
    reply = {
        "action": "split",
        "reason": "three independent claims",
        "payload_overrides": {"children": children},
    }
    monkeypatch.setattr(router, "route", lambda _req: _llm_result(json.dumps(reply)))
    verdict = proposer.propose_llm(store, candidate)
    assert verdict.accept and verdict.action == "split"
    assert verdict.payload_overrides == {"children": children}


def test_a_proposed_split_reaches_review_and_applies(
    store: Store, embedder: _StubEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real path: proposer verdict → merged payload → reviewable → apply."""
    import json
    from dataclasses import replace

    from precis.graph.garden import proposer
    from precis.graph.garden.consumer import _reviewable
    from precis.utils.llm import router

    monkeypatch.setenv("PRECIS_GARDEN_MEMORY_APPLY", "1")
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    monkeypatch.setattr(
        router,
        "route",
        lambda _req: _llm_result(
            json.dumps(
                {
                    "action": "split",
                    "reason": "three independent claims",
                    "children": _children(candidate),
                }
            )
        ),
    )
    verdict = proposer.propose_llm(store, candidate)
    merged = dict(candidate.payload)
    merged.update(verdict.payload_overrides)
    review_id = emit_proposal(
        store,
        replace(candidate, payload=merged),
        rationale=verdict.rationale,
    )
    assert review_id is not None
    (prop,) = [p for p in pending_proposals(store) if p.review_id == review_id]
    assert _reviewable(prop)

    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )

    assert len(rec.children) == 3
    tomb = store.get_ref(kind="memory", id=target, include_deleted=True)
    assert tomb is not None and tomb.retired_at is not None


def test_cli_dispatches_split_undo(
    store: Store, embedder: _StubEmbedder, capsys: pytest.CaptureFixture[str]
) -> None:
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    review_id = _propose(store, candidate)
    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )

    _undo(argparse.Namespace(apply_id=rec.split_id, by="operator"), store)

    assert rec.split_id in capsys.readouterr().out
    assert store.get_ref(kind="memory", id=target) is not None
    assert key_block(store, "ref", target, candidate.key) == "rejected"


# ── gr674663: each claim's home rides the evidence ───────────────────────


def _home(
    store: Store, embedder: _StubEmbedder, vector: list[float], *, hub: int
) -> int:
    """Another live memory under ``hub`` whose card embeds at ``vector``."""
    title = "semanticscholar takes the bare DOI, not a doi.org URL"
    ref = store.insert_ref(kind="memory", slug=None, title=title)
    store.chunks.insert_chunks(
        ref.id,
        [ChunkInsert(ord=0, text=f"{title}.\n", meta={"chunk_kind": "memory_body"})],
    )
    store.add_tag(ref.id, Tag.open("section:gotchas"), set_by="system")
    store.add_tag(ref.id, Tag.open("SPACE:repo-dev"), set_by="system")
    store.add_link(src_ref_id=ref.id, dst_ref_id=hub, relation="part-of")
    cid = store.chunks.upsert_card_combined(ref.id, title)
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status, "
            "attempts) VALUES (%s, %s, %s, 'ok', 1)",
            (cid, embedder.model, vector),
        )
    return int(ref.id)


def _part_of(store: Store, child: int) -> set[int]:
    return {link[3] for link in _links(store, child) if link[5] == "part-of"}


def test_span_with_home_links_instead_of_child(
    store: Store, embedder: _StubEmbedder
) -> None:
    """A claim another memory owns is named in evidence.homes, so the split
    links that home and mints no copy of it."""
    from precis.graph.garden import proposer

    hub, home_hub = _hub(store), _hub(store)
    _topic_vectors(embedder)
    home = _home(store, embedder, embedder.vectors[TOPIC_C.rstrip()], hub=home_hub)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    spans = [s["span"] for s in candidate.evidence["sentences"]]

    assert candidate.evidence["homes"] == [
        {
            "span": spans[3],
            "home": f"me{home}",
            "similarity": 1.0,
            "hub": f"me{home_hub}",
        }
    ]
    assert f"memory:{home}" in proposer.ref_excerpts(
        store, proposer._excerpt_ids(candidate)
    )
    assert "evidence.homes" in proposer._prompt_for(candidate)

    candidate.payload["children"] = _children(candidate)[:2]
    candidate.payload["parent_fate"] = "keep"
    candidate.payload["keep_body"] = f"Two claims; the DOI rule is [me{home}]."
    review_id = emit_proposal(store, candidate, rationale="me owns the DOI claim.")
    assert review_id is not None
    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )

    assert len(rec.children) == 2
    assert all(TOPIC_C.rstrip() not in str(c["body"]) for c in rec.children)
    assert f"[me{home}]" in _body(store, target)


def test_consumer_split_prompt_requires_affirmative_ownership(
    store: Store, embedder: _StubEmbedder
) -> None:
    """gr800411 (review td800465): the Opus split review knows
    evidence.homes is a bounded approximate probe — a span with no listed
    home may still have an owner the probe missed, so a child under the
    container's hub needs affirmative ownership evidence, not merely no
    listed home."""
    from precis.graph.garden import consumer

    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    review_id = _propose(store, _candidate(store, target))
    (prop,) = [p for p in pending_proposals(store) if p.review_id == review_id]
    prompt = consumer._prompt_for(prop, {})
    assert "approximate probe" in prompt
    assert "affirmatively" in prompt
    assert "inconclusive" in prompt


def test_span_without_home_stays_child_of_container(
    store: Store, embedder: _StubEmbedder
) -> None:
    """No other memory sits above the similarity floor: no homes, and every
    child hangs on the container's hub."""
    hub, other_hub = _hub(store), _hub(store)
    _topic_vectors(embedder)
    far = [0.0, 0.0, 0.0, 1.0] + [0.0] * (embedder.dim - 4)
    _home(store, embedder, far, hub=other_hub)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)

    assert candidate.evidence["homes"] == []

    review_id = _propose(store, candidate)
    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )
    assert len(rec.children) == 3
    for child in rec.children:
        assert _part_of(store, child["id"]) == {hub}


def test_child_hub_parents_a_homed_claim_on_its_home_hub(
    store: Store, embedder: _StubEmbedder
) -> None:
    """children[].hub: a claim whose subject lives under another hub is
    minted part-of that hub, not the container's; undo still retires it."""
    hub, home_hub = _hub(store), _hub(store)
    _topic_vectors(embedder)
    _home(store, embedder, embedder.vectors[TOPIC_C.rstrip()], hub=home_hub)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    children = _children(candidate)
    children[2]["hub"] = f"me{home_hub}"
    candidate.payload["children"] = children
    review_id = emit_proposal(store, candidate, rationale="the DOI claim's hub.")
    assert review_id is not None

    rec = doors.apply_split(
        store, review_id, actor="garden-consumer", model="fixture-reviewer"
    )

    assert rec.hub == hub
    assert [_part_of(store, c["id"]) for c in rec.children] == [
        {hub},
        {hub},
        {home_hub},
    ]
    counts = doors.undo_split(store, rec.split_id, actor="operator")
    assert counts["children_deleted"] == 3
    assert _body(store, target).encode("utf-8") == BODY.encode("utf-8")


def test_child_hub_must_be_another_live_memory(
    store: Store, embedder: _StubEmbedder
) -> None:
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    children = _children(candidate)
    children[2]["hub"] = f"me{target}"
    candidate.payload["children"] = children
    review_id = emit_proposal(store, candidate, rationale="bad child hub")
    assert review_id is not None

    with pytest.raises(BadInput):
        doors.apply_split(
            store, review_id, actor="garden-consumer", model="fixture-reviewer"
        )
    assert _body(store, target).encode("utf-8") == BODY.encode("utf-8")
    assert store.get_ref(kind="memory", id=target) is not None


def test_title_leg_candidate_carries_homes_and_needs_the_embedder(
    store: Store, embedder: _StubEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A title-only candidate has no cluster leg but its spans still get
    homes; without the embedder it reports not_checked, never a homeless
    candidate."""
    hub, home_hub = _hub(store), _hub(store)
    _topic_vectors(embedder)
    home = _home(store, embedder, embedder.vectors[TOPIC_C.rstrip()], hub=home_hub)
    target = _grab_bag(store, TOPIC_A + TOPIC_C, title="ingest/worker notes", hub=hub)
    found = _candidate(store, target)

    assert found.evidence["clusters"] is None
    assert [h["home"] for h in found.evidence["homes"]] == [f"me{home}"]

    def _down(*_args: object, **_kwargs: object) -> list[list[float]]:
        raise RuntimeError("default embedder unavailable")

    monkeypatch.setattr(cand, "_restated_embeddings", _down)
    unchecked: dict[str, str] = {}
    assert cand.grab_bag_candidates(store, not_checked=unchecked) == []
    assert unchecked == {"grab_bag": "embedder_unavailable"}


def test_grab_bag_resumes_after_last_evaluated_body(
    store: Store, embedder: _StubEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    _topic_vectors(embedder)
    first = _grab_bag(store, hub=None)
    second = _grab_bag(store, hub=None)
    key = "grab_bag:memory"
    # The first eligible body fits. Starting a second would leave less than
    # the embed allowance plus the time reserved for its home lookup.
    monkeypatch.setattr(cand, "deadline_at", lambda: 100.0)
    clock = iter((80.0, 90.0))
    monkeypatch.setattr(
        cand, "time", type("Clock", (), {"monotonic": lambda: next(clock)})
    )
    cursors: dict[str, int] = {}
    found = cand.grab_bag_candidates(store, next_cursors=cursors)
    assert [candidate.target_id for candidate in found] == [first]
    assert cursors == {key: first}
    assert len(embedder.batches) == 1

    monkeypatch.setattr(cand, "deadline_at", lambda: None)
    found = cand.grab_bag_candidates(store, cursors=cursors)
    assert [candidate.target_id for candidate in found] == [second]


def _seed_probe_corpus(store: Store) -> None:
    """A prod-shaped embedded corpus for the plan evidence gr800411 asked
    for (review td800465): thousands of embeddings across kinds, ANALYZEd
    so the planner sees real stats — at fixture scale even a seqscan wins,
    which would tell the plan check nothing."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO refs (kind, title) SELECT 'memory', 'probe noise m ' "
            "|| g FROM generate_series(1, 3000) g"
        )
        conn.execute(
            "INSERT INTO refs (kind, title) SELECT 'paper', 'probe noise p ' "
            "|| g FROM generate_series(1, 3000) g"
        )
        conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
            "SELECT ref_id, 0, 'memory_body', 'probe noise ' || ref_id, "
            "'{}'::jsonb FROM refs WHERE title LIKE 'probe noise %'"
        )
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status, "
            "attempts) SELECT c.chunk_id, em.name, "
            "('[' || '0,0,0,' || ((c.ref_id % 700) * 0.002)::text || "
            "repeat(',0.02', em.dim - 4) || ']')::vector, 'ok', 1 "
            "FROM chunks c CROSS JOIN ("
            "  SELECT name, dim FROM embedders WHERE is_default LIMIT 1"
            ") em WHERE c.text LIKE 'probe noise %'"
        )
        conn.execute("ANALYZE refs; ANALYZE chunks; ANALYZE chunk_embeddings")


def test_grab_bag_homes_probes_the_filtered_ann(
    store: Store, embedder: _StubEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr800411: the homes lookup runs one batched LATERAL probe under
    the filtered-ANN GUCs (and the kind route), not the materialized
    whole-corpus scan that outran the detector deadline. The probe
    orders by distance alone — HNSW cannot serve a second sort key, so a
    ``, ref_id`` tail would have PostgreSQL sort the whole filtered
    stream per span; the tie-break runs over the bounded probe rows."""
    from psycopg import Connection

    import precis.store._chunks_ops as chunks_ops

    calls = {"prep": 0, "route": 0}
    real_prep = chunks_ops._prepare_filtered_ann
    real_route = chunks_ops._ann_route

    def prep(conn: Any, limit: int) -> None:
        calls["prep"] += 1
        real_prep(conn, limit)

    def route(
        conn: Any, kind: str | None, kinds: list[str] | None
    ) -> tuple[str, str | None]:
        calls["route"] += 1
        return real_route(conn, kind, kinds)

    issued: list[tuple[str, Any]] = []
    real_execute = Connection.execute

    def spy(self: Connection, query: Any, params: Any = None, **kw: Any) -> Any:
        if isinstance(query, str) and "WITH ORDINALITY AS q(v, o)" in query:
            issued.append((query, params))
        return real_execute(self, query, params, **kw)

    monkeypatch.setattr(chunks_ops, "_prepare_filtered_ann", prep)
    monkeypatch.setattr(chunks_ops, "_ann_route", route)
    monkeypatch.setattr(Connection, "execute", spy)
    hub, home_hub = _hub(store), _hub(store)
    _topic_vectors(embedder)
    home = _home(store, embedder, embedder.vectors[TOPIC_C.rstrip()], hub=home_hub)
    target = _grab_bag(store, hub=hub)

    candidate = _candidate(store, target)
    assert [h["home"] for h in candidate.evidence["homes"]] == [f"me{home}"]
    assert calls == {"prep": 1, "route": 1}
    assert len(issued) == 1
    (sql, params) = issued[0]
    # The probe's ORDER BY must be distance-only for the index to serve it
    # (then LIMIT, no second key); the explicit tie-break sorts only the
    # bounded probe rows.
    assert re.search(r"ORDER BY ce\.vector <=> q\.v::vector\s+LIMIT", sql)
    assert "ORDER BY ce.vector <=> q.v::vector," not in sql
    assert re.search(r"ORDER BY p\.d, p\.ref_id LIMIT 1", sql)
    # The probe IS served by the HNSW index under normal planner settings —
    # against a representative corpus the distance ordering comes from the
    # index, and the analysed run stays far under the detector deadline.
    # The profiling checkout runs the same _prepare_filtered_ann GUCs the
    # detector installs on its own (review td800465: a fresh connection
    # would measure the wrong plan — no iterative scan, stock ef_search).
    _seed_probe_corpus(store)
    with store.pool.connection() as conn:
        real_prep(conn, cand._GRAB_BAG_HOME_PROBE)
        plan = "\n".join(
            str(r[0]) for r in conn.execute("EXPLAIN " + sql, params).fetchall()
        )
        analyzed = "\n".join(
            str(r[0])
            for r in conn.execute("EXPLAIN (ANALYZE) " + sql, params).fetchall()
        )
    assert "Index Scan using chunk_embeddings_vec_hnsw" in plan, plan
    assert "Seq Scan on chunk_embeddings" not in plan, plan
    match = re.search(r"Execution Time: ([0-9.]+) ms", analyzed)
    assert match is not None
    assert float(match.group(1)) < cand.DETECTOR_DEADLINE_S * 1000
    # Detector level: the seeded grab-bag candidate comes back inside the
    # deadline the 100%-skip alerts measured it missing — not merely an
    # empty pass that happens to be fast.
    start = time.monotonic()
    got = {c.target_id for c in cand.grab_bag_candidates(store)}
    assert time.monotonic() - start < cand.DETECTOR_DEADLINE_S
    assert target in got


def test_grab_bag_homes_tie_breaks_on_the_lower_ref_id(
    store: Store, embedder: _StubEmbedder
) -> None:
    """Two homes at the same distance resolve on the lower ref_id — the
    explicit (d, ref_id) sort over the probe rows, not index order."""
    hub, home_hub = _hub(store), _hub(store)
    _topic_vectors(embedder)
    homes = [
        _home(store, embedder, embedder.vectors[TOPIC_C.rstrip()], hub=home_hub)
        for _ in range(2)
    ]
    target = _grab_bag(store, hub=hub)

    candidate = _candidate(store, target)
    assert [h["home"] for h in candidate.evidence["homes"]] == [f"me{min(homes)}"]


def test_grab_bag_homes_skip_cross_referenced_memories(
    store: Store, embedder: _StubEmbedder
) -> None:
    """gr827695: a memory the target links to (or names by handle) is a
    cross-reference by design, not a home for its claims."""
    hub, home_hub = _hub(store), _hub(store)
    _topic_vectors(embedder)
    home = _home(store, embedder, embedder.vectors[TOPIC_C.rstrip()], hub=home_hub)
    target = _grab_bag(store, hub=hub)
    assert [h["home"] for h in _candidate(store, target).evidence["homes"]] == [
        f"me{home}"
    ]

    store.add_link(src_ref_id=target, dst_ref_id=home, relation="cites")

    assert _candidate(store, target).evidence["homes"] == []


def test_grab_bag_rejection_re_asks_under_its_own_prompt_version(
    store: Store, embedder: _StubEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr800411: grab_bag rejections ride their own prompt version. The
    homes reword ("no listed home" is inconclusive, not container-owned)
    re-asks rejections the flat memory version recorded under the old
    ownership rule — and a fresh rejection stamped
    GRAB_BAG_PROMPT_VERSION closes the key so the next tick skips."""
    hub = _hub(store)
    _topic_vectors(embedder)
    target = _grab_bag(store, hub=hub)
    candidate = _candidate(store, target)
    record_rejection(
        store,
        candidate,
        rationale="kept one memory",
        prompt_version=proposer.MEMORY_PROMPT_VERSION,
    )
    monkeypatch.setattr(
        runner,
        "run_detectors",
        lambda *_a, **_kw: cand.DetectorRun(candidates=[candidate]),
    )
    asked: list[str] = []

    def reject(_store: Store, c: cand.GardenCandidate) -> Verdict:
        asked.append(c.key)
        return Verdict(accept=False, rationale="still one memory")

    out = runner.run_garden_tick(store, propose=reject)

    assert asked == [candidate.key] and out.rejected == 1
    latest = store.reviews_for("ref", target)[0]
    assert latest.note is not None
    assert (
        json.loads(latest.note)["garden"]["prompt"] == proposer.GRAB_BAG_PROMPT_VERSION
    )
    again = runner.run_garden_tick(store, propose=reject)
    assert (again.skipped_rejected, again.rejected) == (1, 0)
    assert asked == [candidate.key]

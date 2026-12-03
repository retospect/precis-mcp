"""Historical prose can be audited and linked without rewriting it."""

from __future__ import annotations

import pytest

from precis.cli.mention_backfill import backfill_mentions
from precis.store import Store
from precis.store._secret_scope import ADMIN_ENV, viewing_as_authenticated_user
from precis.store.types import ChunkInsert
from precis.utils.handle_registry import format_handle


def test_mention_backfill_audits_admin_source_reads_once(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store.insert_ref(kind="memory", slug=None, title="First source")
    store.insert_ref(kind="memory", slug=None, title="Second source")
    monkeypatch.setenv(ADMIN_ENV, "backfill-admin")

    with viewing_as_authenticated_user("backfill-admin"):
        result = backfill_mentions(store, kind="memory")

    assert result.scanned["memory"] == 2
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "precis.secret_scope"
    ] == ["user_secret admin read past the gate: backfill-admin via get"]


def test_mention_backfill_counts_only_missing_endpoints(store: Store) -> None:
    target = store.insert_ref(kind="paper", slug="backfill-evidence", title="Evidence")
    paper = format_handle("paper", target.id)
    (chunk,) = store.chunks.insert_chunks(
        target.id, [ChunkInsert(ord=0, text="Evidence")]
    )
    passage = format_handle("paper", chunk.id, chunk=True)
    source = store.insert_ref(
        kind="memory",
        slug=None,
        title=f"Read {paper}",
    )
    store.chunks.insert_chunks(
        source.id, [ChunkInsert(ord=0, text=f"See {passage} twice: [{passage}].")]
    )
    prior = store.add_link(
        src_ref_id=source.id, dst_ref_id=target.id, meta={"reason": "Reviewed source"}
    )

    audit = backfill_mentions(store, kind="memory")
    assert audit.missing["memory"] == 1
    assert audit.written["memory"] == 0
    assert store.links_for(source.id, direction="out") == [prior]

    applied = backfill_mentions(store, kind="memory", apply=True)
    assert applied.missing["memory"] == applied.written["memory"] == 1
    existing, added = store.links_for(source.id, direction="out")
    assert existing == prior
    assert added.dst_chunk_id == chunk.id
    assert added.meta["auto"] == "mention"
    assert backfill_mentions(store, kind="memory", apply=True).missing["memory"] == 0


def test_mention_backfill_finds_unlinked_checklist_prose(store: Store) -> None:
    target = store.insert_ref(kind="memory", slug=None, title="Design evidence")
    handle = format_handle("memory", target.id)
    checklist = store.checklist_create(name="historic-checklist")
    checklist_id = checklist["id"]
    store.checklist_item_add_rev(
        checklist_id=checklist_id,
        name="evidence-check",
        rev=1,
        phase=None,
        severity="advisory",
        decidability="judgment",
        prevents=f"See {handle}",
        applies=None,
        body=None,
        origin="local",
    )

    assert backfill_mentions(store, kind="checklist").missing["checklist"] == 1
    assert store.checklist_graph_ref_id(checklist_id) is None
    applied = backfill_mentions(store, kind="checklist", apply=True)
    assert applied.written["checklist"] == 1
    ref_id = store.checklist_graph_ref_id(checklist_id)
    assert ref_id is not None
    (edge,) = store.links_for(ref_id, direction="out")
    assert edge.dst_ref_id == target.id
    assert backfill_mentions(store, kind="checklist").missing["checklist"] == 0


def test_mention_backfill_preserves_draft_source_chunks(store: Store) -> None:
    target = store.insert_ref(kind="paper", slug="draft-evidence", title="Evidence")
    handle = format_handle("paper", target.id)
    draft, _ = store.drafts.create_draft(name="historic-draft", title="Draft")
    (prose,) = store.drafts.add_chunks(
        ref_id=draft.id, chunk_kind="paragraph", text=f"Read [{handle}]."
    )
    store.drafts.add_chunks(
        ref_id=draft.id, chunk_kind="code", text=f"read('{handle}')"
    )

    assert backfill_mentions(store, kind="draft").missing["draft"] == 1
    assert backfill_mentions(store, kind="draft", apply=True).written["draft"] == 1
    (edge,) = store.links_for(draft.id, direction="out", relation="cites")
    assert edge.src_chunk_id == prose.chunk_id
    assert edge.dst_ref_id == target.id

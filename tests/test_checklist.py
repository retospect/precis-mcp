"""Contract tests for :class:`precis.handlers.checklist.ChecklistHandler`
(``checklist`` kind, docs/backlog/checklist-kind.md slice 1).

Covers every slice-1 acceptance-criteria bullet: put creates a local
checklist + items; edit's add_item/retire_item/verdict/add_note/
remove_note/assign/unassign ops; the shipped-rev edit rejection; the
append-only verdict ledger; the three-valued per-target status view
(not checked / stale / current); "no checklist assigned" honesty.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis.dispatch import Hub, InitError
from precis.errors import BadInput, NotFound
from precis.handlers.checklist import ChecklistHandler
from precis.mcpd.verbcall import render_verb
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.utils.handle_registry import format_handle


def _handler(store: Any) -> ChecklistHandler:
    return ChecklistHandler(hub=Hub(store=store))


def _make_target(store: Store, slug: str = "target-board") -> str:
    """A generic slug-addressed ref to use as a checklist target —
    checklist targets are kind-agnostic, so any existing slug kind works."""
    store.insert_ref(kind="paper", slug=slug, title="Target board")
    return f"paper:{slug}"


_ITEM = {
    "name": "item-one",
    "phase": "setup",
    "severity": "blocking",
    "decidability": "judgment",
    "prevents": "the thing breaks if this is skipped",
}


class TestInit:
    def test_missing_store_raises_init_error(self) -> None:
        with pytest.raises(InitError):
            ChecklistHandler(hub=Hub(store=None))


def test_checklist_definition_provenance(
    store: Store, runtime_with_store: PrecisRuntime
) -> None:
    h = _handler(store)
    name = "automated-loop-design"
    # Checklist names have their own namespace, including names that are
    # already paper cite keys.
    paper = store.insert_ref(kind="paper", slug=name, title="Batch design")
    memory = store.insert_ref(kind="memory", slug=None, title="Batch selection rule")
    h.put(id=name, items=[_ITEM])
    checklist = store.checklist_get(name)
    assert checklist is not None
    assert store.checklist_graph_ref_id(checklist["id"]) is None
    dispatch = runtime_with_store.dispatch
    # No graph ref yet: the links view still renders the recovery recipe,
    # addressed by registry name (the resolvable id).
    empty = dispatch("get", {"kind": "checklist", "id": name, "view": "links"})
    assert "(no links)" in empty
    assert render_verb("link", "checklist", id=name).removesuffix("}") in empty
    args = {"kind": "checklist", "id": name, "rel": "derived-from"}
    for source in (paper, memory, paper):
        target = format_handle(source.kind, source.id)
        assert "[error:" not in dispatch("link", {**args, "target": target})

    graph_ref = store.checklist_graph_ref_id(checklist["id"])
    assert graph_ref is not None
    handle = format_handle("checklist", graph_ref)
    definition = dispatch("get", {"id": handle})
    assert _ITEM["name"] in definition
    assert len(store.links_for(graph_ref)) == 2
    for source in (paper, memory):
        target = format_handle(source.kind, source.id)
        assert f"derived-from {target}" in definition
        assert handle in dispatch("get", {"id": target, "view": "links"})

    assert "[error:" not in dispatch(
        "link",
        {
            **args,
            "id": handle,
            "target": format_handle("paper", paper.id),
            "mode": "remove",
        },
    )
    assert store.links_for(paper.id) == []
    assert len(store.links_for(memory.id)) == 1

    # A graph ref whose edges are all filtered out, or all gone: the
    # headers and recovery hints name the ck handle — a bare ref_id
    # resolves nowhere on this name-addressed kind.
    filtered = dispatch(
        "get", {"id": handle, "view": "links", "__extras__": {"rel": "cites"}}
    )
    assert "(no links matching" in filtered
    assert (
        f"drop the filter: {render_verb('get', 'checklist', id=handle).removesuffix('}')}"
        in filtered
    )
    assert "[error:BadInput]" in dispatch(
        "get", {"id": handle, "view": "links", "__extras__": {"rel": "tuchd"}}
    )
    assert "[error:" not in dispatch(
        "link",
        {
            **args,
            "id": handle,
            "target": format_handle("memory", memory.id),
            "mode": "remove",
        },
    )
    empty = dispatch("get", {"id": handle, "view": "links"})
    assert f"# checklist {handle} - links" in empty
    assert "(no links)" in empty
    assert render_verb("link", "checklist", id=handle).removesuffix("}") in empty


def test_item_source_mentions_follow_current_revisions(
    store: Store, runtime_with_store: PrecisRuntime
) -> None:
    name = "checklist-source-revisions"
    paper = store.insert_ref(kind="paper", slug="checklist-evidence", title="Evidence")
    memory = store.insert_ref(kind="memory", slug=None, title="Review notes")
    paper_handle = format_handle("paper", paper.id)
    memory_handle = format_handle("memory", memory.id)
    h = _handler(store)
    h.put(
        id=name,
        items=[
            {**_ITEM, "prevents": f"Check the limits in [{paper_handle}]."},
            {**_ITEM, "name": "second-item", "body": f"Read {memory_handle}."},
        ],
    )
    checklist = store.checklist_get(name)
    assert checklist is not None
    ref_id = store.checklist_graph_ref_id(checklist["id"])
    assert ref_id is not None
    graph_handle = format_handle("checklist", ref_id)
    dispatch = runtime_with_store.dispatch
    assert paper_handle in dispatch("get", {"id": graph_handle, "view": "links"})
    assert graph_handle in dispatch("get", {"id": paper_handle, "view": "links"})
    h.link(id=name, target=paper_handle, rel="related-to")
    h.link(id=name, target=memory_handle, rel="derived-from")

    h.edit(id=name, op="add_item", item=_ITEM["name"], prevents="Check the limits.")
    (paper_edge,) = store.links_for(paper.id)
    assert paper_edge.meta.get("auto") is None
    assert {edge.relation for edge in store.links_for(ref_id)} == {
        "related-to",
        "derived-from",
    }

    h.edit(id=name, op="retire_item", item="second-item")
    # gr826807: the retired item's dropped mention keeps its generated
    # edge, alongside the explicit derived-from on the same target.
    assert sorted(edge.relation for edge in store.links_for(ref_id)) == [
        "derived-from",
        "related-to",
        "related-to",
    ]
    assert sorted(edge.relation for edge in store.links_for(memory.id)) == [
        "derived-from",
        "related-to",
    ]


def test_argument_prose_mentions_follow_notes_and_verdicts(store: Store) -> None:
    name = "checklist-argument-sources"
    paper = store.insert_ref(kind="paper", slug="argument-evidence", title="Evidence")
    paper_handle = format_handle("paper", paper.id)
    h = _handler(store)
    h.put(id=name, items=[_ITEM])
    target = _make_target(store, "argument-target")

    # A note body naming a held source links the definition to it.
    h.edit(
        id=name,
        op="add_note",
        target=target,
        name="q1",
        note_kind="question",
        body=f"Does [{paper_handle}] cover this case?",
    )
    (edge,) = store.links_for(paper.id)
    assert edge.relation == "related-to"
    assert edge.meta["auto"] == "mention"

    # A dead handle in a note body is named in the ack, not silent.
    ack = h.edit(
        id=name,
        op="add_note",
        target=target,
        name="q2",
        note_kind="question",
        body="Compare [me999999].",
    ).body
    assert "me999999" in ack and "does not resolve" in ack

    # Removing the note drops the mention; the generated link stays and
    # the ack hints at the kept edge (gr826807).
    ack = h.edit(id=name, op="remove_note", target=target, name="q1").body
    (edge,) = store.links_for(paper.id)
    assert edge.meta["auto"] == "mention"
    assert (
        f"this link came from a mention you just removed: {paper_handle}. "
        "Keep it (default) or drop it: "
        f"{render_verb('link', 'checklist', id=name, target='<handle>', rel='related-to', mode='remove')}"
    ) in ack

    # Verdict evidence is prose too; a re-check restates the current
    # ledger row, and its dropped mention keeps the edge the same way.
    h.edit(
        id=name,
        op="verdict",
        target=target,
        item=_ITEM["name"],
        verdict="pass",
        evidence={"rationale": f"within the limits of [{paper_handle}]"},
    )
    (edge,) = store.links_for(paper.id)
    assert edge.meta["auto"] == "mention"
    ack = h.edit(
        id=name,
        op="verdict",
        target=target,
        item=_ITEM["name"],
        verdict="pass",
        evidence={"rationale": "re-derived by hand"},
    ).body
    (edge,) = store.links_for(paper.id)
    assert edge.meta["auto"] == "mention"
    assert "came from a mention you just removed" in ack


# ── put ──────────────────────────────────────────────────────────────


class TestPut:
    def test_put_with_no_id_is_rejected(self, store: Store) -> None:
        h = _handler(store)
        with pytest.raises(BadInput):
            h.put(items=[_ITEM])

    def test_put_creates_local_checklist_with_items(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="my-checklist", items=[_ITEM])
        checklist = store.checklist_get("my-checklist")
        assert checklist is not None
        assert checklist["origin"] == "local"
        item = store.checklist_item_current(checklist["id"], "item-one")
        assert item is not None
        assert item["rev"] == 1
        assert item["origin"] == "local"
        assert item["prevents"] == _ITEM["prevents"]

    def test_put_with_empty_items_creates_empty_checklist(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="empty-checklist")
        checklist = store.checklist_get("empty-checklist")
        assert checklist is not None
        assert store.checklist_items_current(checklist["id"]) == []

    def test_put_duplicate_name_rejected(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="dupe-checklist", items=[_ITEM])
        with pytest.raises(BadInput):
            h.put(id="dupe-checklist", items=[_ITEM])

    def test_put_item_without_prevents_is_rejected(self, store: Store) -> None:
        h = _handler(store)
        bad_item = {"name": "no-prevents"}
        with pytest.raises(BadInput):
            h.put(id="cargo-cult-checklist", items=[bad_item])
        assert store.checklist_get("cargo-cult-checklist") is None

    def test_put_item_with_bad_severity_is_rejected(self, store: Store) -> None:
        h = _handler(store)
        bad_item = {**_ITEM, "severity": "urgent"}
        with pytest.raises(BadInput):
            h.put(id="bad-severity-checklist", items=[bad_item])


# ── edit: add_item / retire_item / shipped rejection ───────────────────


class TestEditItems:
    def test_add_item_creates_new_item(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        h.edit(
            id="cl",
            op="add_item",
            item="new-item",
            prevents="a failure this catches",
        )
        checklist = store.checklist_get("cl")
        assert checklist is not None
        item = store.checklist_item_current(checklist["id"], "new-item")
        assert item is not None
        assert item["rev"] == 1
        assert item["origin"] == "local"

    def test_add_item_revs_existing_local_item(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        h.edit(id="cl", op="add_item", item="item-one", body="new instructions")
        checklist = store.checklist_get("cl")
        assert checklist is not None
        item = store.checklist_item_current(checklist["id"], "item-one")
        assert item is not None
        assert item["rev"] == 2
        assert item["body"] == "new instructions"
        # unspecified fields carried forward from the prior rev
        assert item["prevents"] == _ITEM["prevents"]

    def test_add_item_missing_prevents_on_brand_new_item_rejected(
        self, store: Store
    ) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        with pytest.raises(BadInput):
            h.edit(id="cl", op="add_item", item="brand-new")

    def test_retire_item(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        h.edit(id="cl", op="retire_item", item="item-one")
        checklist = store.checklist_get("cl")
        assert checklist is not None
        assert store.checklist_item_current(checklist["id"], "item-one") is None

    def test_retire_nonexistent_item_raises_not_found(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        with pytest.raises(NotFound):
            h.edit(id="cl", op="retire_item", item="ghost")

    def test_edit_on_shipped_item_rejected_with_hint(self, store: Store) -> None:
        h = _handler(store)
        checklist = store.checklist_create(name="shipped-cl", origin="shipped")
        store.checklist_item_add_rev(
            checklist_id=checklist["id"],
            name="shipped-item",
            rev=1,
            phase=None,
            severity="blocking",
            decidability="judgment",
            prevents="a shipped failure",
            applies=None,
            body=None,
            origin="shipped",
        )
        with pytest.raises(BadInput, match="shipped"):
            h.edit(
                id="shipped-cl",
                op="add_item",
                item="shipped-item",
                body="trying to rewrite it",
            )
        with pytest.raises(BadInput, match="shipped"):
            h.edit(id="shipped-cl", op="retire_item", item="shipped-item")
        # unchanged
        current = store.checklist_item_current(checklist["id"], "shipped-item")
        assert current is not None
        assert current["rev"] == 1

    def test_edit_unknown_op_rejected(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        with pytest.raises(BadInput):
            h.edit(id="cl", op="bogus")

    def test_edit_unknown_checklist_raises_not_found(self, store: Store) -> None:
        h = _handler(store)
        with pytest.raises(NotFound):
            h.edit(id="does-not-exist", op="add_item", item="x", prevents="y")


# ── edit: verdict (append-only ledger) ─────────────────────────────────


class TestVerdict:
    def test_record_verdict_pins_rev_and_fingerprint(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        h.edit(
            id="cl",
            op="verdict",
            target=target,
            item="item-one",
            verdict="pass",
            fingerprint="fp-1",
            checked_by="agent-x",
        )
        checklist = store.checklist_get("cl")
        assert checklist is not None
        ref = store.get_ref(kind="paper", id="target-board")
        assert ref is not None
        v = store.checklist_verdict_latest(
            target_ref_id=ref.id, checklist_id=checklist["id"], item_name="item-one"
        )
        assert v is not None
        assert v["item_rev"] == 1
        assert v["fingerprint"] == "fp-1"
        assert v["verdict"] == "pass"
        assert v["checked_by"] == "agent-x"

    def test_verdict_bad_value_rejected(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        with pytest.raises(BadInput):
            h.edit(
                id="cl", op="verdict", target=target, item="item-one", verdict="maybe"
            )

    def test_not_checkable_requires_a_reason(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        for evidence in (None, {}, {"quote": "x"}):
            with pytest.raises(BadInput):
                h.edit(
                    id="cl",
                    op="verdict",
                    target=target,
                    item="item-one",
                    verdict="not checkable",
                    evidence=evidence,
                )

    def test_not_checkable_round_trips_and_keeps_the_gate_open(
        self, store: Store
    ) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        h.edit(id="cl", op="assign", target=target)
        h.edit(
            id="cl",
            op="verdict",
            target=target,
            item="item-one",
            verdict="not checkable",
            evidence={"reason": "no datasheet facts for U3"},
            origin="machine",
        )
        ref = store.get_ref(kind="paper", id="target-board")
        checklist = store.checklist_get("cl")
        assert ref is not None and checklist is not None
        v = store.checklist_verdict_latest(
            target_ref_id=ref.id, checklist_id=checklist["id"], item_name="item-one"
        )
        assert v is not None
        assert v["verdict"] == "not checkable"
        assert v["origin"] == "machine"
        body = h.get(id="cl", target=target).body
        assert "not checkable" in body
        assert "missing: no datasheet facts for U3" in body
        assert "not checked" not in body and "stale" not in body
        # Blocking and unsettled: the summary stays INCOMPLETE and says why.
        assert "INCOMPLETE" in body
        assert "1 not checkable" in body

    def test_second_verdict_is_append_only_old_row_retained(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        ref = store.get_ref(kind="paper", id="target-board")
        assert ref is not None
        checklist = store.checklist_get("cl")
        assert checklist is not None

        h.edit(id="cl", op="verdict", target=target, item="item-one", verdict="fail")
        h.edit(id="cl", op="verdict", target=target, item="item-one", verdict="pass")

        latest = store.checklist_verdict_latest(
            target_ref_id=ref.id, checklist_id=checklist["id"], item_name="item-one"
        )
        assert latest is not None
        assert latest["verdict"] == "pass"

        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT verdict FROM checklist_verdicts WHERE target_ref_id = %s "
                "AND checklist_id = %s AND item_name = %s ORDER BY id",
                (ref.id, checklist["id"], "item-one"),
            ).fetchall()
        assert [r[0] for r in rows] == ["fail", "pass"]


# ── get: three-valued status rendering ─────────────────────────────────


class TestStatusView:
    def test_unassigned_target_renders_no_checklist_assigned(
        self, store: Store
    ) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        resp = h.get(id="cl", target=target)
        assert "no checklist assigned" in resp.body

    def test_assigned_no_verdict_renders_not_checked(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        h.edit(id="cl", op="assign", target=target)
        resp = h.get(id="cl", target=target)
        assert "not checked" in resp.body

    def test_stale_when_item_rev_behind_current(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        h.edit(id="cl", op="assign", target=target)
        h.edit(id="cl", op="verdict", target=target, item="item-one", verdict="pass")
        # revise the item after the verdict was recorded
        h.edit(id="cl", op="add_item", item="item-one", body="revised instructions")
        resp = h.get(id="cl", target=target)
        assert "stale" in resp.body
        assert "item revised" in resp.body

    def test_stale_when_fingerprint_disagrees(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        h.edit(id="cl", op="assign", target=target)
        h.edit(
            id="cl",
            op="verdict",
            target=target,
            item="item-one",
            verdict="pass",
            fingerprint="fp-old",
        )
        resp = h.get(id="cl", target=target, fingerprint="fp-new")
        assert "stale" in resp.body
        assert "target changed" in resp.body

    def test_current_verdict_renders_when_rev_and_fingerprint_match(
        self, store: Store
    ) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        h.edit(id="cl", op="assign", target=target)
        h.edit(
            id="cl",
            op="verdict",
            target=target,
            item="item-one",
            verdict="pass",
            fingerprint="fp-1",
        )
        resp = h.get(id="cl", target=target, fingerprint="fp-1")
        assert "not checked" not in resp.body
        assert "stale" not in resp.body
        assert "pass" in resp.body

    def test_no_fingerprint_supplied_never_forces_stale(self, store: Store) -> None:
        """Fingerprints are opaque and comparison-optional in slice 1: a
        caller that never supplies one must never see a spurious stale."""
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        h.edit(id="cl", op="assign", target=target)
        h.edit(
            id="cl",
            op="verdict",
            target=target,
            item="item-one",
            verdict="pass",
            fingerprint="fp-1",
        )
        resp = h.get(id="cl", target=target)
        assert "stale" not in resp.body

    def test_unassign_then_get_reverts_to_no_checklist_assigned(
        self, store: Store
    ) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        h.edit(id="cl", op="assign", target=target)
        h.edit(id="cl", op="unassign", target=target)
        resp = h.get(id="cl", target=target)
        assert "no checklist assigned" in resp.body

    def test_definition_view_without_target(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        resp = h.get(id="cl")
        assert "item-one" in resp.body

    def test_unknown_checklist_raises_not_found(self, store: Store) -> None:
        h = _handler(store)
        with pytest.raises(NotFound):
            h.get(id="ghost-checklist")

    def test_list_view_with_no_id(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl-a", items=[])
        resp = h.get()
        assert "cl-a" in resp.body


# ── notes ────────────────────────────────────────────────────────────


class TestNotes:
    def test_add_and_remove_note(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        ref = store.get_ref(kind="paper", id="target-board")
        assert ref is not None
        checklist = store.checklist_get("cl")
        assert checklist is not None

        h.edit(
            id="cl",
            op="add_note",
            target=target,
            name="q1",
            note_kind="question",
            body="what bore?",
            item="item-one",
        )
        notes = store.checklist_notes_list(
            target_ref_id=ref.id, checklist_id=checklist["id"]
        )
        assert len(notes) == 1
        assert notes[0]["name"] == "q1"
        assert notes[0]["kind"] == "question"

        h.edit(id="cl", op="remove_note", target=target, name="q1")
        notes_after = store.checklist_notes_list(
            target_ref_id=ref.id, checklist_id=checklist["id"]
        )
        assert notes_after == []

    def test_add_note_bad_kind_rejected(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        with pytest.raises(BadInput):
            h.edit(
                id="cl",
                op="add_note",
                target=target,
                name="q1",
                note_kind="opinion",
                body="body",
            )

    def test_remove_note_nonexistent_raises_not_found(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[_ITEM])
        target = _make_target(store)
        with pytest.raises(NotFound):
            h.edit(id="cl", op="remove_note", target=target, name="ghost")


# ── assign / unassign ────────────────────────────────────────────────


class TestAssign:
    def test_assign_idempotent(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        target = _make_target(store)
        r1 = h.edit(id="cl", op="assign", target=target)
        r2 = h.edit(id="cl", op="assign", target=target)
        assert "assigned" in r1.body
        assert "already assigned" in r2.body

    def test_unassign_not_assigned_raises_not_found(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        target = _make_target(store)
        with pytest.raises(NotFound):
            h.edit(id="cl", op="unassign", target=target)

    def test_bare_ref_id_target_resolves(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        ref = store.insert_ref(kind="paper", slug="bare-id-target", title="Bare")
        h.edit(id="cl", op="assign", target=str(ref.id))
        resp = h.get(id="cl", target=str(ref.id))
        assert "no checklist assigned" not in resp.body

    def test_unknown_target_raises_not_found(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        with pytest.raises(NotFound):
            h.edit(id="cl", op="assign", target="paper:does-not-exist")

    def test_get_target_resolves_memory_handle(self, store: Store) -> None:
        """gr677471: ``memory:me<id>`` resolves as a checklist target —
        memory nodes have no slug, only the universal handle."""
        h = _handler(store)
        h.put(id="cl", items=[])
        ref = store.insert_ref(kind="memory", slug=None, title="Plan root")
        resp = h.get(target=f"memory:me{ref.id}")
        assert f"memory:{ref.id}" in resp.body
        with pytest.raises(NotFound) as excinfo:
            h.get(target="memory:me999999999")
        assert "memory:me" in str(excinfo.value)


# ── search ───────────────────────────────────────────────────────────


class TestSearch:
    def test_search_requires_q(self, store: Store) -> None:
        h = _handler(store)
        with pytest.raises(BadInput):
            h.search()

    def test_search_matches_name(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="tapeout-review", items=[])
        resp = h.search(q="tapeout")
        assert "tapeout-review" in resp.body

    def test_search_no_matches(self, store: Store) -> None:
        h = _handler(store)
        resp = h.search(q="nonexistent-xyz")
        assert "no checklist matches" in resp.body


# ── error contract: a refusal names the fix (gr494831 M3) ────────────────


class TestErrorContract:
    def test_missing_checklist_names_the_next_call(self, store: Store) -> None:
        h = _handler(store)
        with pytest.raises(NotFound, match="not found") as excinfo:
            h.get(id="no-such-checklist")
        assert 'get {"path": "checklist/get"}' in (excinfo.value.next or "")

    def test_unknown_edit_op_lists_the_op_vocabulary(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        with pytest.raises(BadInput, match="op=") as excinfo:
            h.edit(id="cl", op="explode")
        assert "add_item" in (excinfo.value.options or [])

    def test_missing_target_names_the_target_shape(self, store: Store) -> None:
        h = _handler(store)
        h.put(id="cl", items=[])
        with pytest.raises(BadInput, match="target=") as excinfo:
            h.edit(id="cl", op="assign")
        assert "target='pcb:" in (excinfo.value.next or "")

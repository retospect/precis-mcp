"""Tests for the ``link=`` / ``unlink=`` / ``rel=`` CRUD on numeric refs.

Covers four layers:

  1. ``parse_link_target`` — canonical syntax parser.
  2. ``Store.add_link`` / ``remove_link`` / ``links_for`` — the
     row-level operations and their idempotency / self-loop /
     direction semantics.
  3. ``MemoryHandler.put`` integration — link/unlink/rel kwargs end
     to end, including create-time and update-time wiring.
  4. ``MemoryHandler.get(view='links')`` — the rendered view.

A separate registration test pins that the relations migration
seeded every slug the ``Relation`` literal type claims, so the
literal stays a real schema mirror rather than drifting into
fiction.
"""

from __future__ import annotations

from typing import cast, get_args

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers.gripe import GripeHandler
from precis.handlers.memory import MemoryHandler
from precis.handlers.todo import TodoHandler
from precis.ingest.dedup import merge_refs
from precis.mcpd.calls import extract
from precis.mcpd.verbcall import render_verb
from precis.runtime import PrecisRuntime
from precis.store import ChunkInsert, Store
from precis.store.types import Relation
from precis.utils import handle_registry
from precis.utils.link_target import LinkTarget, parse_link_target
from tests.conftest import id_of

# ── unit: parse_link_target ─────────────────────────────────────────


@pytest.fixture
def memory_handler(hub: Hub) -> MemoryHandler:
    return MemoryHandler(hub=hub)


def _seed_paper(store: Store, slug: str = "wang2020state") -> int:
    ref = store.insert_ref(
        kind="paper",
        slug=slug,
        title=f"Test paper {slug}",
        provider="manual",
        meta={},
    )
    return ref.id


def _seed_paper_with_blocks(
    store: Store, slug: str = "wang2020state", n_blocks: int = 3
) -> int:
    ref_id = _seed_paper(store, slug=slug)
    store.chunks.insert_chunks(
        ref_id,
        [ChunkInsert(ord=i, text=f"block {i}", slug=f"b{i}") for i in range(n_blocks)],
    )
    return ref_id


def _seed_memory(store: Store, title: str = "test memory") -> int:
    ref = store.insert_ref(kind="memory", slug=None, title=title)
    return ref.id


class TestParseLinkTarget:
    def test_slug_kind_ref_level(self, store: Store) -> None:
        ref_id = _seed_paper(store)
        target = parse_link_target("paper:wang2020state", store=store)
        assert target == LinkTarget(
            ref_id=ref_id, pos=None, kind="paper", raw="paper:wang2020state"
        )

    def test_slug_kind_accepts_numeric_ref_id(self, store: Store) -> None:
        """``get`` footers say "cite as `web:462078`" (numeric ref id) for
        slug kinds too; both forms resolve, a wrong-kind id does not."""
        ref = store.insert_ref(kind="web", slug="webpage01", title="A page")
        by_slug = parse_link_target("web:webpage01", store=store)
        by_id = parse_link_target(f"web:{ref.id}", store=store)
        assert by_slug.ref_id == by_id.ref_id == ref.id
        assert by_id.kind == "web"
        paper_id = _seed_paper(store)
        with pytest.raises(NotFound, match="numeric ref id"):
            parse_link_target(f"web:{paper_id}", store=store)

    def test_numeric_kind_ref_level(self, store: Store) -> None:
        mem_id = _seed_memory(store)
        target = parse_link_target(f"memory:{mem_id}", store=store)
        assert target.ref_id == mem_id
        assert target.pos is None
        assert target.kind == "memory"

    def test_block_pos_selector(self, store: Store) -> None:
        ref_id = _seed_paper_with_blocks(store, n_blocks=5)
        target = parse_link_target("paper:wang2020state~3", store=store)
        assert target.ref_id == ref_id
        assert target.pos == 3

    def test_block_slug_selector(self, store: Store) -> None:
        ref_id = _seed_paper_with_blocks(store, n_blocks=3)
        target = parse_link_target("paper:wang2020state~b1", store=store)
        assert target.ref_id == ref_id
        assert target.pos == 1

    def test_missing_colon_rejected(self, store: Store) -> None:
        with pytest.raises(BadInput, match="missing required 'kind:' prefix"):
            parse_link_target("wang2020state", store=store)

    def test_empty_kind_rejected(self, store: Store) -> None:
        with pytest.raises(BadInput, match="empty kind"):
            parse_link_target(":wang2020state", store=store)

    def test_empty_identifier_rejected(self, store: Store) -> None:
        with pytest.raises(BadInput, match="empty identifier"):
            parse_link_target("paper:", store=store)

    def test_unknown_kind_rejected(self, store: Store) -> None:
        with pytest.raises(BadInput, match="unknown kind 'banana'"):
            parse_link_target("banana:something", store=store)

    def test_unknown_kind_options_excludes_handler_less_kinds(
        self, store: Store
    ) -> None:
        """The MCP critic 2026-05-02 flagged that the ``options:``
        list on the unknown-kind error path enumerated every row in
        the ``kinds`` schema table, including file kinds (markdown,
        plaintext, tex, docx, book, rmk) whose env-gated handler
        wasn't registered. A 7B caller picking ``markdown:foo`` from
        the options got a contradictory ``unknown kind: markdown``
        error from ``get(kind='markdown')``. The fix lists only
        kinds that have at least one live ref — the realistic link
        targets in this build — with the schema-table fallback only
        when no refs exist anywhere.
        """
        # Seed a paper so it shows up; nothing in the file kinds
        # schema rows.
        _seed_paper(store)
        with pytest.raises(BadInput) as exc:
            parse_link_target("does-not-exist:42", store=store)
        opts = exc.value.options or []
        # ``paper`` should appear (we seeded a ref).
        assert "paper" in opts
        # ``markdown`` is in the kinds table but has no refs in this
        # build — must NOT appear.
        assert "markdown" not in opts, (
            "options must filter to kinds with at least one live ref"
        )

    def test_relation_slug_in_kind_slot_points_at_rel(self, store: Store) -> None:
        """gr540979: ``put(link='part-of:me538195')`` read ``part-of``
        as the relation it is, but ``link=`` takes ``kind:identifier``
        only — the unknown-kind error dumped the kinds list, which
        cannot help because the prefix was never a kind. A relation
        slug in the kind slot now names the conflation and hands back
        the corrected ``link(...)`` call."""
        with pytest.raises(BadInput, match="is a relation, not a kind") as exc:
            parse_link_target("part-of:me538195", store=store)
        msg = str(exc.value)
        assert "rel=" in msg
        assert "kind:identifier" in msg
        by_path = {path: params for _, _, path, params in extract(msg)}
        link_call = by_path["<kind>/link"]
        assert link_call["target"] == "me538195"
        assert link_call["rel"] == "part-of"

    def test_numeric_kind_rejects_slug_id(self, store: Store) -> None:
        with pytest.raises(BadInput, match="numeric - identifier must be an integer"):
            parse_link_target("memory:not-an-int", store=store)

    def test_numeric_kind_accepts_own_prefixed_handle(self, store: Store) -> None:
        """``memory:me<id>`` — the handle spelling the surface itself
        mints — resolves like the bare int (gr484227)."""
        mem_id = _seed_memory(store)
        target = parse_link_target(f"memory:me{mem_id}", store=store)
        assert target.ref_id == mem_id
        assert target.pos is None
        assert target.kind == "memory"

    def test_numeric_kind_rejects_other_kind_handle(self, store: Store) -> None:
        """A well-formed handle of a *different* kind stays a BadInput —
        ``memory:gr5`` is a gripe handle, not a memory id."""
        with pytest.raises(BadInput, match="identifier must be an integer"):
            parse_link_target("memory:gr5", store=store)

    def test_numeric_kind_rejects_chunk_handle(self, store: Store) -> None:
        """``memory:mc<id>`` — a chunk handle, not a ref handle — stays
        a BadInput rather than silently linking the wrong thing."""
        with pytest.raises(BadInput, match="identifier must be an integer"):
            parse_link_target("memory:mc5", store=store)

    def test_missing_ref_raises_notfound(self, store: Store) -> None:
        with pytest.raises(NotFound, match="resolves to no live paper ref"):
            parse_link_target("paper:does-not-exist", store=store)

    def test_missing_block_pos_raises_notfound(self, store: Store) -> None:
        _seed_paper_with_blocks(store, n_blocks=2)
        with pytest.raises(NotFound, match=r"no block at pos=99"):
            parse_link_target("paper:wang2020state~99", store=store)

    def test_missing_block_slug_raises_notfound(self, store: Store) -> None:
        _seed_paper_with_blocks(store, n_blocks=2)
        with pytest.raises(NotFound, match="no block with slug='nope'"):
            parse_link_target("paper:wang2020state~nope", store=store)

    def test_negative_pos_rejected(self, store: Store) -> None:
        _seed_paper_with_blocks(store, n_blocks=2)
        with pytest.raises(BadInput, match="negative block pos"):
            parse_link_target("paper:wang2020state~-1", store=store)

    def test_empty_selector_after_tilde_rejected(self, store: Store) -> None:
        _seed_paper(store)
        with pytest.raises(BadInput, match="empty block selector"):
            parse_link_target("paper:wang2020state~", store=store)


# ── store: add_link / remove_link / links_for ──────────────────────


class TestStoreLinkCRUD:
    def test_add_link_basic(self, store: Store) -> None:
        a = _seed_memory(store)
        b = _seed_memory(store)
        link = store.add_link(src_ref_id=a, dst_ref_id=b, relation="related-to")
        assert link.src_ref_id == a
        assert link.dst_ref_id == b
        assert link.src_ord is None
        assert link.dst_ord is None
        assert link.relation == "related-to"

    def test_add_link_idempotent(self, store: Store) -> None:
        a = _seed_memory(store)
        b = _seed_memory(store)
        l1 = store.add_link(src_ref_id=a, dst_ref_id=b)
        l2 = store.add_link(src_ref_id=a, dst_ref_id=b)
        # Same row id on conflict — the ON CONFLICT DO UPDATE
        # SET set_by = links.set_by RETURNING form yields the
        # existing row.
        assert l1.id == l2.id

    def test_add_link_different_relations_create_two_rows(self, store: Store) -> None:
        a = _seed_memory(store)
        b = _seed_memory(store)
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="cites")
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="contradicts")
        out = store.links_for(a, direction="out")
        assert {l.relation for l in out} == {"cites", "contradicts"}

    def test_self_loop_at_ref_level_rejected(self, store: Store) -> None:
        a = _seed_memory(store)
        with pytest.raises(BadInput, match="cannot link a ref to itself"):
            store.add_link(src_ref_id=a, dst_ref_id=a)

    def test_self_loop_different_pos_allowed(self, store: Store) -> None:
        # A memory with two blocks linking block~5 → block~7 is fine.
        # Memories don't typically have blocks but the schema allows
        # it; use a paper for the seeding.
        paper = _seed_paper_with_blocks(store, n_blocks=10)
        link = store.add_link(
            src_ref_id=paper,
            src_pos=5,
            dst_ref_id=paper,
            dst_pos=7,
            relation="see-also",
        )
        assert link.src_ord == 5
        assert link.dst_ord == 7

    def test_remove_link_specific_relation(self, store: Store) -> None:
        a = _seed_memory(store)
        b = _seed_memory(store)
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="cites")
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="contradicts")

        deleted = store.remove_link(src_ref_id=a, dst_ref_id=b, relation="cites")
        assert deleted == 1
        out = store.links_for(a, direction="out")
        assert [l.relation for l in out] == ["contradicts"]

    def test_remove_link_any_relation(self, store: Store) -> None:
        a = _seed_memory(store)
        b = _seed_memory(store)
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="cites")
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="contradicts")

        # relation=None removes both.
        deleted = store.remove_link(src_ref_id=a, dst_ref_id=b)
        assert deleted == 2
        assert store.links_for(a, direction="out") == []

    def test_remove_link_missing_is_no_op(self, store: Store) -> None:
        a = _seed_memory(store)
        b = _seed_memory(store)
        # No link exists; remove returns 0, not an error.
        assert store.remove_link(src_ref_id=a, dst_ref_id=b) == 0

    def test_links_for_directions(self, store: Store) -> None:
        a = _seed_memory(store)
        b = _seed_memory(store)
        c = _seed_memory(store)
        store.add_link(src_ref_id=a, dst_ref_id=b)  # a → b
        store.add_link(src_ref_id=c, dst_ref_id=a)  # c → a (inbound to a)

        out = store.links_for(a, direction="out")
        in_ = store.links_for(a, direction="in")
        both = store.links_for(a, direction="both")

        assert len(out) == 1 and out[0].dst_ref_id == b
        assert len(in_) == 1 and in_[0].src_ref_id == c
        assert len(both) == 2

    def test_links_for_relation_filter(self, store: Store) -> None:
        a = _seed_memory(store)
        b = _seed_memory(store)
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="cites")
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="contradicts")

        cites_only = store.links_for(a, relation="cites")
        assert len(cites_only) == 1
        assert cites_only[0].relation == "cites"

    def test_link_exposes_chunk_id_endpoints(self, store: Store) -> None:
        """source-backfill 8a: ``links_for`` carries the raw chunk-id
        endpoints alongside the ord-based ``*_pos`` so a caller can map an
        edge into the reading-order tree (walk up to a visible ancestor),
        not just its ordinal. A ref-level edge leaves both ``None``."""

        def _chunk_id_at(ref_id: int, ord_: int) -> int:
            with store.pool.connection() as conn:
                row = conn.execute(
                    "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord = %s",
                    (ref_id, ord_),
                ).fetchone()
            assert row is not None
            return int(row[0])

        paper = _seed_paper_with_blocks(store, n_blocks=10)
        store.add_link(
            src_ref_id=paper,
            src_pos=5,
            dst_ref_id=paper,
            dst_pos=7,
            relation="see-also",
        )
        (link,) = store.links_for(paper, direction="out")
        # the chunk-id endpoints resolve to the chunks at those ords …
        assert link.src_chunk_id == _chunk_id_at(paper, 5)
        assert link.dst_chunk_id == _chunk_id_at(paper, 7)
        # … and travel together with the ord projection, not instead of it.
        assert link.src_ord == 5 and link.dst_ord == 7

        # a ref-level edge (no pos on either side) has NULL chunk ids.
        m = _seed_memory(store)
        store.add_link(src_ref_id=m, dst_ref_id=paper, relation="related-to")
        (ref_level,) = store.links_for(m, direction="out")
        assert ref_level.src_chunk_id is None
        assert ref_level.dst_chunk_id is None


# ── linked_refs_page / count_linked_refs: bounded link-scoped listing ──


class TestLinkedRefsPage:
    """``Store.linked_refs_page``/``count_linked_refs`` — the DB-level
    LIMIT/OFFSET pair behind ``search(kind=K, link='<kind>:<id>')``
    (gr311344-sibling fix). Bypasses the unbounded ``links_for`` +
    Python sort/slice a heavily-linked target would otherwise force."""

    def test_filters_by_kind_and_pages(self, store: Store) -> None:
        target = _seed_memory(store, title="popular target")
        memory_ids = []
        for i in range(5):
            m = _seed_memory(store, title=f"linked memory {i}")
            store.add_link(src_ref_id=m, dst_ref_id=target, relation="related-to")
            memory_ids.append(m)
        # A paper linked to the same target must never show up when
        # kind='memory' is requested.
        paper = _seed_paper(store, slug="unrelated-paper")
        store.add_link(src_ref_id=paper, dst_ref_id=target, relation="related-to")

        assert store.count_linked_refs(target, kind="memory") == 5
        assert store.count_linked_refs(target, kind="paper") == 1

        page1 = store.linked_refs_page(target, kind="memory", limit=2, offset=0)
        page2 = store.linked_refs_page(target, kind="memory", limit=2, offset=2)
        assert len(page1) == 2
        assert len(page2) == 2
        assert {r.id for r in page1}.isdisjoint({r.id for r in page2})
        assert {r.id for r in page1} | {r.id for r in page2} <= set(memory_ids)

    def test_direction_filter(self, store: Store) -> None:
        target = _seed_memory(store)
        out_m = _seed_memory(store, title="outbound from target")
        in_m = _seed_memory(store, title="inbound to target")
        store.add_link(src_ref_id=target, dst_ref_id=out_m, relation="related-to")
        store.add_link(src_ref_id=in_m, dst_ref_id=target, relation="related-to")

        out_only = store.linked_refs_page(target, kind="memory", direction="out")
        in_only = store.linked_refs_page(target, kind="memory", direction="in")
        both = store.linked_refs_page(target, kind="memory", direction="both")

        assert {r.id for r in out_only} == {out_m}
        assert {r.id for r in in_only} == {in_m}
        assert {r.id for r in both} == {out_m, in_m}

    def test_no_links_is_empty(self, store: Store) -> None:
        target = _seed_memory(store)
        assert store.linked_refs_page(target, kind="memory") == []
        assert store.count_linked_refs(target, kind="memory") == 0

    def test_default_direction_matches_links_for_both(self, store: Store) -> None:
        # Same universe as links_for(direction='both') restricted to a
        # kind — the "no LIMIT" count must equal the true total.
        target = _seed_memory(store)
        for i in range(3):
            m = _seed_memory(store, title=f"m{i}")
            store.add_link(src_ref_id=m, dst_ref_id=target, relation="related-to")
        edges = store.links_for(target, direction="both")
        assert store.count_linked_refs(target, kind="memory") == len(edges)


# ── link_rel_summary_for_refs: Change A batch rel-count map ────────


class TestLinkRelSummaryForRefs:
    def test_empty_input_returns_empty_dict(self, store: Store) -> None:
        assert store.link_rel_summary_for_refs([]) == {}

    def test_counts_out_and_in_separately_per_relation(self, store: Store) -> None:
        a = _seed_memory(store)
        b = _seed_memory(store)
        c = _seed_paper(store, slug="cites-a2020")
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="related-to")
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="see-also")
        store.add_link(src_ref_id=c, dst_ref_id=a, relation="cites")

        summary = store.link_rel_summary_for_refs([a, b])
        assert summary[a][("out", "related-to")] == 1
        assert summary[a][("out", "see-also")] == 1
        assert summary[a][("in", "cites")] == 1
        assert summary[b][("in", "related-to")] == 1
        assert summary[b][("in", "see-also")] == 1

    def test_missing_ref_id_absent_from_result(self, store: Store) -> None:
        a = _seed_memory(store)
        summary = store.link_rel_summary_for_refs([a])
        assert summary == {}


# ── merge_refs: the duplicate-paper resolver primitive ─────────────


class TestStoreMergeRefs:
    def test_merge_migrates_links_to_survivor(self, store: Store) -> None:
        """Every link touching the victim re-points onto the survivor."""
        survivor = _seed_paper(store, slug="keepme2020")
        victim = _seed_paper(store, slug="dropme2020")
        other = _seed_memory(store)
        # An inbound edge to the victim that must survive the merge.
        store.add_link(src_ref_id=other, dst_ref_id=victim, relation="related-to")

        migrated = merge_refs(store, victim, survivor)
        assert migrated == 1
        # The edge now points at the survivor; the victim keeps only the
        # tombstone's ``supersedes`` pointer back to it (gr524021).
        in_survivor = store.links_for(survivor, direction="in")
        assert len(in_survivor) == 1 and in_survivor[0].src_ref_id == other
        victim_links = store.links_for(victim, direction="both")
        assert len(victim_links) == 1
        assert victim_links[0].relation == "supersedes"
        assert victim_links[0].src_ref_id == survivor

    def test_merge_soft_deletes_the_victim(self, store: Store) -> None:
        survivor = _seed_paper(store, slug="keepme2021")
        victim = _seed_paper(store, slug="dropme2021")
        merge_refs(store, victim, survivor)
        live = store.fetch_refs_by_ids([survivor, victim], include_deleted=False)
        assert survivor in live
        assert victim not in live  # retired

    def test_merge_frees_the_victims_identifier(self, store: Store) -> None:
        """The victim's DOI must free up so it can be assigned to the
        survivor — a bare soft-delete would leave it claimed (the
        ``ref_identifiers`` uniqueness check ignores ``retired_at``)."""
        survivor = _seed_paper(store, slug="keepme2022")
        victim = _seed_paper(store, slug="dropme2022")
        store.set_ref_identifier(victim, "doi", "10.1234/dup.2022")
        # Before the merge the DOI belongs to the victim.
        with pytest.raises(BadInput, match="already belongs to ref"):
            store.set_ref_identifier(survivor, "doi", "10.1234/dup.2022")

        merge_refs(store, victim, survivor)
        # After the merge it can be assigned to the survivor.
        store.set_ref_identifier(survivor, "doi", "10.1234/dup.2022")
        assert store.find_paper_ref_by_identifier("10.1234/dup.2022") == survivor

    def test_bare_delete_owner_does_not_wedge_identifier(self, store: Store) -> None:
        """A DOI orphaned by a *bare* soft-delete (the 🗑 Delete button,
        not ``merge_refs``) must not permanently block a live paper from
        claiming it. The deleted owner can't be loaded to merge against,
        so ``set_ref_identifier`` reclaims its orphaned row instead of
        raising the unresolvable duplicate-identifier conflict."""
        deleted = _seed_paper(store, slug="ghost1994")
        survivor = _seed_paper(store, slug="keepme1994")
        store.set_ref_identifier(deleted, "doi", "10.1126/science.7973651")
        # Bare soft-delete leaves the DOI row behind (cf. merge_refs).
        store.retire_ref(deleted)

        # Reassigning to the live paper now succeeds (no dead-end conflict).
        assert store.set_ref_identifier(survivor, "doi", "10.1126/science.7973651")
        assert store.find_paper_ref_by_identifier("10.1126/science.7973651") == survivor

    def test_live_owner_still_blocks_identifier(self, store: Store) -> None:
        """A *live* owner of the value is still a real conflict — the
        soft-deleted-owner carve-out must not weaken the cross-ref
        uniqueness guard for two coexisting papers."""
        owner = _seed_paper(store, slug="alive2024a")
        other = _seed_paper(store, slug="alive2024b")
        store.set_ref_identifier(owner, "doi", "10.1234/live.2024")
        with pytest.raises(BadInput, match="already belongs to ref"):
            store.set_ref_identifier(other, "doi", "10.1234/live.2024")

    def test_identifier_collision_next_names_merge_duplicate(
        self, store: Store
    ) -> None:
        """gr450133: the collision's ``next=`` must name the concrete
        remedy — since gr634191 that is the paste-ready ``merge_into``
        dry-run call carrying the owner's handle, not just "resolve the
        duplicate" with no pointer to how."""
        owner = _seed_paper(store, slug="alive2025a")
        other = _seed_paper(store, slug="alive2025b")
        store.set_ref_identifier(owner, "doi", "10.1234/live.2025")
        with pytest.raises(BadInput, match="already belongs to ref") as exc_info:
            store.set_ref_identifier(other, "doi", "10.1234/live.2025")
        next_hint = str(exc_info.value.next)
        assert "merge_into" in next_hint
        assert f"pa{owner}" in next_hint
        assert "web" not in next_hint

    def test_merge_into_self_rejected(self, store: Store) -> None:
        a = _seed_paper(store, slug="self2023")
        with pytest.raises(BadInput, match="cannot merge a ref into itself"):
            merge_refs(store, a, a)

    def test_merge_stamps_supersede_redirect(self, store: Store) -> None:
        """gr524021: the folded victim is a real merge tombstone —
        ``meta.superseded_by`` + the ``supersedes`` edge + audit events —
        so its ``pa`` handle resolves to the survivor instead of
        ``NotFound``-ing."""
        survivor = _seed_paper(store, slug="keepsurv2033")
        victim = _seed_paper(store, slug="folded2033")
        merge_refs(store, victim, survivor)
        ref = store.fetch_refs_by_ids([victim], include_deleted=True)[victim]
        assert ref.retired_at is not None
        assert (ref.meta or {}).get("superseded_by") == survivor
        resolved = store.resolve_handle(f"pa{victim}")
        assert resolved is not None and resolved.ref_id == survivor
        events = {e.event for e in store.events_for(survivor)}
        assert "duplicate_merged" in events

    def test_redirect_to_repairs_half_tombstone(self, store: Store, hub: Hub) -> None:
        """gr524021: a retired ref with no ``superseded_by`` — the old
        merge_refs signature — takes ``redirect_to`` as a repair: the
        caller names the survivor and the door stamps the pointer."""
        from precis.handlers.paper import PaperHandler

        handler = PaperHandler(hub=hub)
        survivor = _seed_paper(store, slug="surv2035")
        victim = _seed_paper(store, slug="half2035")
        # Simulate the old fold: retired, identifiers dropped, no pointer.
        with store.pool.connection() as conn:
            conn.execute("DELETE FROM ref_identifiers WHERE ref_id = %s", (victim,))
        store.retire_ref(victim)

        resp = handler.edit(
            id=f"pa{victim}",
            args={"redirect_to": f"pa{survivor}", "reason": "folded, no pointer"},
        )
        ref = store.fetch_refs_by_ids([victim], include_deleted=True)[victim]
        assert (ref.meta or {}).get("superseded_by") == survivor
        assert store.follow_supersede(victim) == survivor
        assert "redirect stamped" in resp.body

    def test_merge_carries_notes_to_survivor(self, store: Store, hub: Hub) -> None:
        """gr521094: the web-UI merge path strands notes on the
        tombstone without the carry — the victim's ``paper_note``
        chunks must land in the survivor's note band (next free ords,
        created order, author kept), and a hidden note keeps its
        marker remapped to the new number."""
        from precis.handlers.paper import PaperHandler

        handler = PaperHandler(hub=hub)
        survivor = _seed_paper(store, slug="keepnotes2026")
        victim = _seed_paper(store, slug="dropnotes2026")
        handler.put(id="keepnotes2026", text="survivor note")
        handler.put(id="dropnotes2026", text="victim note 1")
        handler.put(id="dropnotes2026", text="victim note 2")
        handler.delete(id="dropnotes2026", args={"comment": 1})

        merge_refs(store, victim, survivor)

        out = handler.get(id="keepnotes2026", view="comments").body
        for text in ("survivor note", "victim note 1", "victim note 2"):
            assert text in out
        assert (
            out.index("survivor note")
            < out.index("victim note 1")
            < out.index("victim note 2")
        )
        notes = store.chunks.list_chunks_for_ref_by_kind(survivor, "paper_note")
        assert len(notes) == 3
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT count(*), (SELECT meta->'hidden_comments' FROM refs "
                "WHERE ref_id = %s) FROM chunks "
                "WHERE ref_id = %s AND chunk_kind = 'paper_note'",
                (survivor, victim),
            ).fetchone()
        assert row is not None
        assert int(row[0]) == 0  # nothing left on the tombstone
        assert row[1] == [2]  # the hidden marker remapped
        assert "[hidden]" in out


# ── relations vocabulary: literal vs schema parity ─────────────────


class TestRelationsVocabularyMatchesSchema:
    def test_every_literal_relation_exists_in_schema(self, store: Store) -> None:
        """The ``Relation`` typing literal must be a strict subset of
        the seeded ``relations`` table — otherwise a put would
        type-check but FK-violate at INSERT time."""
        with store.pool.connection() as conn:
            rows = conn.execute("SELECT slug FROM relations").fetchall()
        seeded = {r[0] for r in rows}
        for slug in get_args(Relation):
            assert slug in seeded, (
                f"Relation literal {slug!r} not found in schema; "
                "either add a migration or trim the literal"
            )


class TestPluginRelationVocabulary:
    """A *plugin* kind seeds its own relation via its migration; the
    handler-layer ``validate_relation`` must accept it — read from the
    live ``relations`` table — without it living in the ``Relation``
    literal (which stays the built-in typo-safety hint)."""

    def test_valid_relations_matches_table(self, store: Store) -> None:
        with store.pool.connection() as conn:
            rows = conn.execute("SELECT slug FROM relations").fetchall()
        assert store.valid_relations() == frozenset(r[0] for r in rows)

    def test_plugin_relation_accepted_after_seed(self, store: Store) -> None:
        from precis.utils.link_tag_ops import validate_relation

        slug = "test-plugin-consumes"
        # Not in the literal and not yet seeded → rejected (and the
        # miss re-reads, so the cache reflects "absent" too).
        with pytest.raises(BadInput, match="unknown relation"):
            validate_relation(slug, store=store)
        try:
            with store.pool.connection() as conn:
                conn.execute(
                    "INSERT INTO relations (slug, is_symmetric, description) "
                    "VALUES (%s, FALSE, %s) ON CONFLICT (slug) DO NOTHING",
                    (slug, "test-only plugin relation"),
                )
            # Seeded after the vocab was first cached → the refresh-on-
            # miss path picks it up rather than falsely rejecting.
            assert validate_relation(slug, store=store) == slug
        finally:
            with store.pool.connection() as conn:
                conn.execute("DELETE FROM relations WHERE slug = %s", (slug,))
            store.valid_relations(refresh=True)

    def test_store_free_validation_only_sees_builtins(self) -> None:
        from precis.utils.link_tag_ops import validate_relation

        # No store handle → only the built-in literal is consulted.
        assert validate_relation("cites") == "cites"
        with pytest.raises(BadInput, match="unknown relation"):
            validate_relation("test-plugin-consumes")

    def test_inverse_relation_from_db(self, store: Store) -> None:
        """``Store.inverse_relation`` reads ``relations.inverse_slug`` (gripe
        160213), so it resolves built-ins + returns None for a NULL inverse."""
        assert store.inverse_relation("cites") == "cited-by"
        assert store.inverse_relation("cited-by") == "cites"
        assert store.inverse_relation(None) is None
        # ``see-also`` is asymmetric with a NULL inverse → no rewrite.
        assert store.inverse_relation("see-also") is None

    def test_plugin_relation_inverse_rewrite(self, store: Store) -> None:
        """A plugin asymmetric relation's inverse mirrors on the ``links_for``
        read filter — the gripe-160213 fix. The old static dict never knew a
        plugin relation, so ``links_for(dst, relation=<inverse>)`` came back
        empty; sourcing the inverse from the DB fixes it."""
        a = _seed_memory(store)
        b = _seed_memory(store)
        try:
            with store.pool.connection() as conn:
                conn.execute(
                    "INSERT INTO relations (slug, is_symmetric, inverse_slug) "
                    "VALUES ('test-fwd', FALSE, 'test-rev'), "
                    "       ('test-rev', FALSE, 'test-fwd') "
                    "ON CONFLICT (slug) DO NOTHING"
                )
            store.inverse_relation("test-fwd", refresh=True)  # pick up the seed
            store.add_link(src_ref_id=a, dst_ref_id=b, relation="test-fwd")

            # Direct side: a --test-fwd--> b. (Plugin relations aren't in the
            # `Relation` typo-safety literal, so cast — they're valid at runtime.)
            direct = store.links_for(a, relation=cast(Relation, "test-fwd"))
            assert [l.relation for l in direct] == ["test-fwd"]
            # Inverse side: querying b for the INVERSE relation surfaces the same
            # edge (b is the dst of a test-fwd link). This is what was broken.
            inv = store.links_for(
                b, relation=cast(Relation, "test-rev"), direction="out"
            )
            assert len(inv) == 1 and inv[0].src_ref_id == a and inv[0].dst_ref_id == b
        finally:
            with store.pool.connection() as conn:
                conn.execute(
                    "DELETE FROM links WHERE relation IN ('test-fwd', 'test-rev')"
                )
                conn.execute(
                    "DELETE FROM relations WHERE slug IN ('test-fwd', 'test-rev')"
                )
            store.valid_relations(refresh=True)
            store.inverse_relation(None, refresh=True)


# ── handler: link/unlink/rel on put ────────────────────────────────


class TestMemoryHandlerLink:
    def test_put_stores_provenance_on_create_edge(
        self, runtime_with_store: PrecisRuntime, store: Store
    ) -> None:
        """gr715254: the precis-read-paper provenance recipe — an agent
        ``put(link='pc…', rel='derived-from', args={'writer': …})`` keeps
        the machine-edge keys on the creation edge, off the node meta."""
        paper = _seed_paper(store)
        chunk = store.chunks.insert_chunks(
            paper, [ChunkInsert(ord=0, text="Plane-wave cutoff: 520 eV.")]
        )[0]
        target = f"pc{chunk.id}"
        provenance = {
            "model": "test-model",
            "prompt_version": "v1",
            "run_id": "setup-run",
            "why": "The passage states the plane-wave cutoff.",
            "evidence": [target],
        }
        out, error = runtime_with_store.dispatch_with_status(
            "put",
            {
                "kind": "memory",
                "text": "Plane-wave cutoff: 520 eV.",
                "link": target,
                "rel": "derived-from",
                "meta": {"hook": "Plane-wave cutoff", **provenance},
                # The direct-dispatch channel spells the extras dict
                # ``__extras__``; the MCP tool layer lifts wire-level
                # ``args=`` into it before dispatch (tools/core.py).
                "__extras__": {"writer": {"model": "test-model"}},
            },
        )
        assert not error, out
        new_id = id_of(out)
        ref = store.get_ref(kind="memory", id=new_id)
        assert ref is not None and ref.meta is not None
        assert ref.meta["hook"] == "Plane-wave cutoff"
        assert not provenance.keys() & ref.meta.keys()
        (edge,) = store.links_for(new_id, direction="out", relation="derived-from")
        assert edge.dst_chunk_id == chunk.id
        assert edge.meta is not None
        assert {key: edge.meta[key] for key in provenance} == provenance
        assert "hook" not in edge.meta

    def test_link_on_create(self, memory_handler: MemoryHandler, store: Store) -> None:
        target = _seed_paper(store)
        out = memory_handler.put(text="see this paper", link="paper:wang2020state")
        # Extract memory id from "created memory id=N"
        new_id = id_of(out.body)
        links = store.links_for(new_id, direction="out")
        assert len(links) == 1
        assert links[0].dst_ref_id == target
        assert links[0].relation == "related-to"

    def test_link_with_explicit_rel(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        _seed_paper(store)
        # memory→paper `contradicts` is refused at the link door (migration
        # 0151) and, since gr753894, at create too — `disputes` is the
        # fileable disagreement edge here.
        out = memory_handler.put(
            text="rebuts", link="paper:wang2020state", rel="disputes"
        )
        new_id = id_of(out.body)
        links = store.links_for(new_id, direction="out")
        assert links[0].relation == "disputes"

    def test_link_to_block(self, memory_handler: MemoryHandler, store: Store) -> None:
        target = _seed_paper_with_blocks(store, n_blocks=5)
        out = memory_handler.put(
            text="cites block 3", link="paper:wang2020state~3", rel="cites"
        )
        new_id = id_of(out.body)
        links = store.links_for(new_id, direction="out")
        assert links[0].dst_ref_id == target
        assert links[0].dst_ord == 3

    def test_link_on_update(self, memory_handler: MemoryHandler, store: Store) -> None:
        _seed_paper(store)
        m = memory_handler.put(text="just a memory")
        new_id = id_of(m.body)

        memory_handler.link(id=new_id, target="paper:wang2020state", rel="cites")

        links = store.links_for(new_id, direction="out")
        assert len(links) == 1
        assert links[0].relation == "cites"

    def test_unlink_specific_relation(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        _seed_paper(store)
        m = memory_handler.put(text="m", link="paper:wang2020state", rel="cites")
        new_id = id_of(m.body)
        # memory→paper is claim-graph, so `contradicts` is refused at the
        # door since migration 0151 (only memory↔memory keeps it) —
        # `disputes` is the fileable disagreement edge here.
        memory_handler.link(id=new_id, target="paper:wang2020state", rel="disputes")
        assert len(store.links_for(new_id, direction="out")) == 2

        memory_handler.link(
            id=new_id, target="paper:wang2020state", mode="remove", rel="cites"
        )
        remaining = store.links_for(new_id, direction="out")
        assert len(remaining) == 1
        assert remaining[0].relation == "disputes"

    def test_unlink_without_rel_removes_all(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        _seed_paper(store)
        m = memory_handler.put(text="m", link="paper:wang2020state", rel="cites")
        new_id = id_of(m.body)
        memory_handler.link(id=new_id, target="paper:wang2020state", rel="disputes")

        memory_handler.link(id=new_id, target="paper:wang2020state", mode="remove")
        assert store.links_for(new_id, direction="out") == []

    def test_unlink_removes_edge_to_retired_target(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        """mode='remove' resolves a retired target (a dead edge is fixable
        via the verb); mode='add' still demands a live one."""
        a = id_of(memory_handler.put(text="a").body)
        b = id_of(memory_handler.put(text="b").body)
        memory_handler.link(id=a, target=f"memory:{b}", rel="related-to")
        store.retire_ref(b)

        with pytest.raises(NotFound):
            memory_handler.link(id=a, target=f"memory:{b}", rel="related-to")
        out = memory_handler.link(id=a, target=f"memory:{b}", mode="remove")
        assert "1 edge removed" in out.body
        assert store.links_for(a, direction="out") == []

    def test_unlink_retired_target_by_handle(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        a = id_of(memory_handler.put(text="a").body)
        b = id_of(memory_handler.put(text="b").body)
        memory_handler.link(id=a, target=f"memory:{b}", rel="related-to")
        store.retire_ref(b)
        h = handle_registry.format_handle("memory", b)
        out = memory_handler.link(id=a, target=h, mode="remove")
        assert "1 edge removed" in out.body

    def test_put_on_existing_id_rejected(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        """put stays create-only for bodies: ``id=`` + ``text=`` raises
        BadInput with runnable edit/put next= lines carrying the real id.
        """
        m = memory_handler.put(text="m")
        new_id = id_of(m.body)
        with pytest.raises(BadInput, match="already exists") as ei:
            memory_handler.put(id=new_id, text="new body")
        nxt = str(ei.value.next)
        assert (
            f"{render_verb('edit', 'memory', id=new_id, mode='replace').removesuffix('}')}"
            in nxt
        )
        assert f'"link": "memory:{new_id}"' in nxt

    def test_put_id_with_link_adds_edge(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        """``put(id=N, link=..., rel=...)`` delegates to link() and the
        ack names link() as the verb to use next time."""
        _seed_paper(store)
        m = memory_handler.put(text="m")
        new_id = id_of(m.body)
        out = memory_handler.put(
            id=new_id, link="paper:wang2020state", rel="cites", tags=["topic-x"]
        )
        assert 'create {"path": "memory/link"' in out.body
        got = memory_handler.get(id=new_id, view="fisheye+1hop")
        assert "wang2020state" in got.body
        assert "topic-x" in memory_handler.get(id=new_id).body

    def test_put_id_with_link_is_idempotent(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        """A second identical ``put(id=N, link=...)`` adds nothing and says so."""
        _seed_paper(store)
        new_id = id_of(memory_handler.put(text="m").body)
        first = memory_handler.put(id=new_id, link="paper:wang2020state", rel="cites")
        before = store.count_links_for_refs([new_id])[new_id]
        second = memory_handler.put(id=new_id, link="paper:wang2020state", rel="cites")
        assert "already linked" not in first.body
        assert "already linked, nothing added" in second.body
        assert store.count_links_for_refs([new_id])[new_id] == before

    def test_put_unknown_id_with_link_refuses_with_next(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        _seed_paper(store)
        with pytest.raises(NotFound) as ei:
            memory_handler.put(id=999999999, link="paper:wang2020state")
        assert ei.value.next

    def test_rel_without_link_on_create_rejected(
        self, memory_handler: MemoryHandler
    ) -> None:
        """On create, ``rel=`` only makes sense paired with ``link=``.
        A bare ``rel=`` is a misuse and rejects rather than silently
        no-opping."""
        with pytest.raises(BadInput, match="rel= requires link= on create"):
            memory_handler.put(text="m", rel="cites")

    def test_unlink_kwarg_rejected_on_put(self, memory_handler: MemoryHandler) -> None:
        """``unlink=`` is gone from the put surface entirely — the error
        points at the link verb's ``mode='remove'`` form."""
        with pytest.raises(BadInput, match="unlink= is not accepted on put"):
            memory_handler.put(text="m", unlink="paper:wang2020state")

    def test_unknown_relation_rejected(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        _seed_paper(store)
        with pytest.raises(BadInput, match="unknown relation"):
            memory_handler.put(text="m", link="paper:wang2020state", rel="references")

    def test_bad_link_target_rejected_before_create(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        """A bad link= must reject the whole put, not leave a half-
        created memory in the corpus."""
        before = store.count_refs(kind="memory")
        with pytest.raises(NotFound):
            memory_handler.put(text="m", link="paper:does-not-exist")
        after = store.count_refs(kind="memory")
        assert after == before, (
            "memory was created despite bad link target — should have "
            "rejected before insert"
        )

    def test_put_link_relation_prefix_names_rel_not_kinds(
        self, memory_handler: MemoryHandler
    ) -> None:
        """gr540979's reported call end to end: the error points at the
        link tool's ``rel=`` (and create-put's own ``rel=``) instead of
        listing kinds."""
        with pytest.raises(BadInput, match="is a relation, not a kind") as exc:
            memory_handler.put(text="m", link="part-of:me1")
        by_path = {path: params for _, _, path, params in extract(str(exc.value))}
        assert by_path["<kind>/link"]["rel"] == "part-of"
        assert by_path["<kind>/put"]["link"] == "me1"
        assert by_path["<kind>/put"]["rel"] == "part-of"


# ── handler: view='links' ──────────────────────────────────────────


class TestMemoryHandlerLinksView:
    def test_no_links(self, memory_handler: MemoryHandler, store: Store) -> None:
        """MCP critic MINOR-C (round 2, deep pass): the no-links
        recovery hint teaches ``link(...)`` (the canonical add-link
        verb after seven-verb cutover), not the stale
        ``put(link=, rel=)`` form which no longer works on most
        kinds."""
        m = memory_handler.put(text="alone")
        new_id = id_of(m.body)
        out = memory_handler.get(id=new_id, view="links")
        assert "(no links)" in out.body
        # Hint points at the link action.
        hinted = [(path, params) for _, _, path, params in extract(out.body)]
        assert [path for path, _ in hinted] == ["memory/link"]
        assert hinted[0][1]["target"] == "kind:identifier"
        # Stale ``put(link=)`` form must not appear.
        assert "memory/put" not in out.body
        assert '"link": "kind:identifier"' not in out.body

    def test_outbound_rendering(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        _seed_paper(store, slug="wang2020state")
        m = memory_handler.put(text="m", link="paper:wang2020state", rel="cites")
        new_id = id_of(m.body)
        out = memory_handler.get(id=new_id, view="links")
        assert "outbound" in out.body
        # a ref-level link renders the target's record handle.
        paper_ref = store.get_ref(kind="paper", id="wang2020state")
        assert paper_ref is not None
        assert f"→ {handle_registry.format_handle('paper', paper_ref.id)}" in out.body
        assert "(cites)" in out.body

    def test_inbound_rendering(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        # mem_a links to mem_b; viewing mem_b's links shows mem_a inbound.
        a_resp = memory_handler.put(text="alpha")
        b_resp = memory_handler.put(text="beta")
        a_id = id_of(a_resp.body)
        b_id = id_of(b_resp.body)
        memory_handler.link(id=a_id, target=f"memory:{b_id}", rel="cites")

        out = memory_handler.get(id=b_id, view="links")
        assert "inbound" in out.body
        assert f"← {handle_registry.format_handle('memory', a_id)}" in out.body
        assert "(cites)" in out.body

    def test_block_pos_in_rendering(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        _seed_paper_with_blocks(store, n_blocks=4)
        m = memory_handler.put(
            text="cites a block",
            link="paper:wang2020state~2",
            rel="cites",
        )
        new_id = id_of(m.body)
        out = memory_handler.get(id=new_id, view="links")
        assert "→ paper:wang2020state~2" in out.body

    def test_link_row_carries_the_edge_date(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        # gr592952: a view='links' row names the edge's own linked day —
        # the age read without a logbook round-trip.
        _seed_paper(store, slug="dated2020")
        m = memory_handler.put(text="m", link="paper:dated2020", rel="cites")
        new_id = id_of(m.body)
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE links SET created_at = %s WHERE src_ref_id = %s",
                ("2026-11-02T09:30:00+00:00", new_id),
            )
            conn.commit()

        out = memory_handler.get(id=new_id, view="links")
        assert "· linked 2026-11-02" in out.body

    def test_unknown_view_rejected(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        m = memory_handler.put(text="m")
        new_id = id_of(m.body)
        with pytest.raises(Unsupported, match="unknown view 'banana'"):
            memory_handler.get(id=new_id, view="banana")

    def test_deleted_target_shown_with_marker(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        # Link to a memory, then soft-delete that memory.
        a = memory_handler.put(text="alpha")
        b = memory_handler.put(text="beta")
        a_id = id_of(a.body)
        b_id = id_of(b.body)
        memory_handler.link(id=a_id, target=f"memory:{b_id}")
        store.retire_ref(b_id)

        out = memory_handler.get(id=a_id, view="links")
        assert "(deleted)" in out.body


# ── gr250037: rel='fixes' from a todo, and FK-violation hardening ──


class TestGr250037FixesRelation:
    """``link(kind='todo', id=N, target='gripe:M', rel='fixes')`` — the
    exact call `precis-fix-gripe-help`'s Slice-5 canonical pattern
    documents — must succeed (the ``fixes``/``fixed-by`` pair is
    seeded by 0006_fix_gripe_relation.sql, re-affirmed idempotently by
    0155_reseed_fixes_relation.sql for a deployment whose vocabulary
    drifted). And when a link write's FK genuinely can't be satisfied
    (an unregistered relation or a missing endpoint), the failure must
    surface as a clean :class:`BadInput`, never a raw
    ``ForeignKeyViolation`` escaping as ``[error:Internal]``.
    """

    def test_todo_fixes_gripe_succeeds(self, hub: Hub, store: Store) -> None:
        gripe_id = id_of(GripeHandler(hub=hub).put(text="a bug").body)
        todo_id = id_of(TodoHandler(hub=hub).put(text="fix it").body)

        resp = TodoHandler(hub=hub).link(
            id=todo_id, target=f"gripe:{gripe_id}", rel="fixes"
        )
        assert "linked" in resp.body

        links = store.links_for(todo_id, direction="out", relation="fixes")
        assert len(links) == 1
        assert links[0].dst_ref_id == gripe_id
        assert links[0].relation == "fixes"

    def test_todo_related_to_gripe_default_still_works(
        self, hub: Hub, store: Store
    ) -> None:
        """(d) the default relation (``rel`` omitted) is unaffected."""
        gripe_id = id_of(GripeHandler(hub=hub).put(text="a bug").body)
        todo_id = id_of(TodoHandler(hub=hub).put(text="fix it").body)

        resp = TodoHandler(hub=hub).link(id=todo_id, target=f"gripe:{gripe_id}")
        assert "linked" in resp.body

        links = store.links_for(todo_id, direction="out")
        assert len(links) == 1
        assert links[0].relation == "related-to"

    def test_link_to_nonexistent_target_id_is_clean_notfound(
        self, hub: Hub, store: Store
    ) -> None:
        """(b) a nonexistent target id rejects at the handler layer
        (``parse_link_target``) with a clean ``NotFound`` — never a
        raw FK violation."""
        todo_id = id_of(TodoHandler(hub=hub).put(text="fix it").body)
        with pytest.raises(NotFound):
            TodoHandler(hub=hub).link(id=todo_id, target="gripe:999999999", rel="fixes")

    def test_add_link_unregistered_relation_raises_badinput_not_raw_fk(
        self, store: Store
    ) -> None:
        """Store-level hardening: even bypassing the handler's
        ``validate_relation`` pre-flight entirely (simulating a
        deployment where a built-in relation's vocabulary seed
        migration hasn't landed), :meth:`Store.add_link` itself
        converts the resulting ``links_relation_fkey`` violation into
        a clean ``BadInput`` naming the relation — not a raw
        ``ForeignKeyViolation``."""
        a = _seed_paper(store, slug="gr250037-src")
        b = _seed_paper(store, slug="gr250037-dst")
        with pytest.raises(BadInput, match="not-a-real-relation"):
            store.add_link(
                src_ref_id=a,
                dst_ref_id=b,
                relation=cast(Relation, "not-a-real-relation"),
            )

    def test_add_link_nonexistent_dst_ref_raises_badinput_not_raw_fk(
        self, store: Store
    ) -> None:
        """Store-level hardening for the ``dst_ref_id`` FK: a caller
        that bypasses target resolution (a nonexistent ref_id reaching
        the INSERT directly) gets a clean ``BadInput``, not a raw
        ``ForeignKeyViolation``."""
        a = _seed_paper(store, slug="gr250037-src2")
        with pytest.raises(BadInput, match="does not exist"):
            store.add_link(src_ref_id=a, dst_ref_id=999999999, relation="related-to")


# ── Store.neighbourhood: the shared graph-neighbourhood shape ──────────


def _h(kind: str, ref_id: int) -> str:
    return handle_registry.format_handle(kind, ref_id)


class TestNeighbourhood:
    def test_matches_links_for_union_with_inverse_rule(self, store: Store) -> None:
        focus = _seed_paper(store, "focus2020")
        cited = _seed_paper(store, "cited2019")
        citer = _seed_paper(store, "citer2021")
        mem_out = _seed_memory(store, "out note")
        mem_in = _seed_memory(store, "in note")
        store.add_link(src_ref_id=focus, dst_ref_id=cited, relation="cites")
        store.add_link(src_ref_id=citer, dst_ref_id=focus, relation="cites")
        store.add_link(src_ref_id=focus, dst_ref_id=mem_out, relation="related-to")
        store.add_link(src_ref_id=mem_in, dst_ref_id=focus, relation="related-to")
        # the passive spelling (``cited-by``) is stored as ``mem_in cites
        # focus``, which the neighbourhood presents as ``cited-by`` inbound.
        store.add_link(src_ref_id=focus, dst_ref_id=mem_in, relation="cited-by")

        nb = store.neighbourhood("paper", focus)

        # expected: union of links_for out + in, "in" rows presented with
        # the inverse slug when one exists (the links_for rewrite).
        exp_edges: set[tuple[str, str, str, str]] = set()
        exp_nodes: set[tuple[str, int]] = set()
        kind_of = {
            focus: "paper",
            cited: "paper",
            citer: "paper",
            mem_out: "memory",
            mem_in: "memory",
        }
        for direction in ("out", "in"):
            for ln in store.links_for(focus, direction=direction):
                rel = ln.relation
                if direction == "in":
                    rel = store.inverse_relation(rel) or rel
                far = ln.dst_ref_id if direction == "out" else ln.src_ref_id
                exp_nodes.add((kind_of[far], far))
                exp_edges.add(
                    (
                        _h(kind_of[ln.src_ref_id], ln.src_ref_id),
                        _h(kind_of[ln.dst_ref_id], ln.dst_ref_id),
                        rel,
                        direction,
                    )
                )
        assert {(n["kind"], n["id"]) for n in nb["nodes"]} == exp_nodes
        assert {(e["src"], e["dst"], e["rel"], e["dir"]) for e in nb["edges"]} == (
            exp_edges
        )
        # the inverse rule visibly fired: citer -cites-> focus reads cited-by
        assert (_h("paper", citer), _h("paper", focus), "cited-by", "in") in exp_edges
        assert nb["focus"] == {
            "kind": "paper",
            "id": focus,
            "label": "Test paper focus2020",
            "trust": "unknown · unknown",
        }
        assert nb["truncated"] is False
        assert nb["counts"]["cites"] == {"paper": 1}
        assert nb["counts"]["cited-by"] == {"paper": 1, "memory": 1}
        assert all(n["state"] == "live" for n in nb["nodes"])

    def test_missing_focus_not_found(self, store: Store) -> None:
        with pytest.raises(NotFound):
            store.neighbourhood("paper", 999_999_999)

    def test_retired_neighbour_excluded(self, store: Store) -> None:
        a, b = _seed_memory(store), _seed_memory(store)
        store.add_link(src_ref_id=a, dst_ref_id=b, relation="related-to")
        store.retire_ref(b)
        nb = store.neighbourhood("memory", a)
        assert nb["nodes"] == [] and nb["edges"] == [] and nb["counts"] == {}

    def test_depth2_over_cap_returns_counts_not_rows(self, store: Store) -> None:
        hub = _seed_memory(store, "hub")
        mid = _seed_memory(store, "mid")
        store.add_link(src_ref_id=hub, dst_ref_id=mid, relation="related-to")
        leaves = [_seed_memory(store, f"leaf {i}") for i in range(210)]
        for leaf in leaves:
            store.add_link(src_ref_id=mid, dst_ref_id=leaf, relation="related-to")

        nb = store.neighbourhood("memory", hub, depth=2, cap=200)
        assert [n["id"] for n in nb["nodes"]] == [mid]
        assert nb["counts2"] == {"related-to": {"memory": 210}}
        assert not any(e.get("hop") == 2 for e in nb["edges"])
        assert not any(n.get("hop") == 2 for n in nb["nodes"])
        assert len(nb["edges"]) == 1 and nb["truncated"] is False

    def test_depth2_under_cap_includes_rows(self, store: Store) -> None:
        hub = _seed_memory(store, "hub")
        mid = _seed_memory(store, "mid")
        leaf = _seed_memory(store, "leaf")
        store.add_link(src_ref_id=hub, dst_ref_id=mid, relation="related-to")
        store.add_link(src_ref_id=mid, dst_ref_id=leaf, relation="related-to")
        nb = store.neighbourhood("memory", hub, depth=2)
        assert nb["counts2"] == {"related-to": {"memory": 1}}
        hop2 = [e for e in nb["edges"] if e.get("hop") == 2]
        assert hop2 == [
            {
                "src": _h("memory", mid),
                "dst": _h("memory", leaf),
                "rel": "related-to",
                "dir": "out",
                "trust": "unknown · unknown",
                "hop": 2,
            }
        ]
        assert [n["id"] for n in nb["nodes"] if n.get("hop") == 2] == [leaf]

    def test_rels_and_kinds_filters(self, store: Store) -> None:
        focus = _seed_memory(store, "focus")
        paper = _seed_paper(store, "p2020")
        mem = _seed_memory(store, "other")
        citer = _seed_paper(store, "q2021")
        store.add_link(src_ref_id=focus, dst_ref_id=paper, relation="cites")
        store.add_link(src_ref_id=focus, dst_ref_id=mem, relation="related-to")
        store.add_link(src_ref_id=citer, dst_ref_id=focus, relation="cites")

        by_rel = store.neighbourhood("memory", focus, rels=["related-to"])
        assert {n["id"] for n in by_rel["nodes"]} == {mem}
        assert set(by_rel["counts"]) == {"related-to"}

        # filters speak the presented slug: the inbound ``cites`` is cited-by
        by_inv = store.neighbourhood("memory", focus, rels=["cited-by"])
        assert {n["id"] for n in by_inv["nodes"]} == {citer}

        by_kind = store.neighbourhood("memory", focus, kinds=["memory"])
        assert {n["id"] for n in by_kind["nodes"]} == {mem}
        assert by_kind["counts"] == {"related-to": {"memory": 1}}

    def test_cap_truncates_with_full_counts(self, store: Store) -> None:
        focus = _seed_memory(store, "focus")
        for i in range(7):
            n = _seed_memory(store, f"n{i}")
            store.add_link(src_ref_id=focus, dst_ref_id=n, relation="related-to")
        nb = store.neighbourhood("memory", focus, cap=3)
        assert len(nb["nodes"]) == 3 and len(nb["edges"]) == 3
        assert nb["truncated"] is True
        assert nb["counts"] == {"related-to": {"memory": 7}}
        assert store.neighbourhood("memory", focus, cap=7)["truncated"] is False

    def test_bad_args(self, store: Store) -> None:
        m = _seed_memory(store)
        with pytest.raises(BadInput):
            store.neighbourhood("memory", m, depth=3)
        with pytest.raises(BadInput):
            store.neighbourhood("memory", m, trust="bogus")

    def test_since_until_bound_linked_created_at(self, store: Store) -> None:
        from datetime import UTC, datetime

        focus = _seed_memory(store, "focus")
        n = _seed_memory(store, "n")
        store.add_link(src_ref_id=focus, dst_ref_id=n, relation="related-to")
        future = datetime(2999, 1, 1, tzinfo=UTC)
        assert store.neighbourhood("memory", focus, since=future)["nodes"] == []
        assert len(store.neighbourhood("memory", focus, until=future)["nodes"]) == 1


class TestUnlinkRetiredOrdering:
    def test_superseded_target_follows_the_survivor(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        old = id_of(memory_handler.put(text="old").body)
        new = id_of(memory_handler.put(text="new").body)
        store.update_ref(old, meta_patch={"superseded_by": new})
        store.retire_ref(old)
        tgt = parse_link_target(f"memory:{old}", store=store, include_retired=True)
        assert tgt.ref_id == new  # survivor first, not the retired row

    def test_plain_retired_target_falls_back_to_its_own_row(
        self, memory_handler: MemoryHandler, store: Store
    ) -> None:
        b = id_of(memory_handler.put(text="b").body)
        store.retire_ref(b)
        assert (
            parse_link_target(f"memory:{b}", store=store, include_retired=True).ref_id
            == b
        )
        with pytest.raises(NotFound):
            parse_link_target(f"memory:{b}", store=store)

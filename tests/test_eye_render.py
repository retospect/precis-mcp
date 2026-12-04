"""Per-kind eye render — the ladder generalizes, the neighborhood
shape is kind-specific: memory = link graph (by relation), paper/patent/web =
the dynamic keyword-cluster fisheye (pc-addressed), draft/plan = the
reading-order fisheye."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.handlers.plan import PlanHandler
from precis.mcpd.verbcall import render_verb
from precis.store.types import ChunkInsert, Tag
from precis.utils import handle_registry
from precis.utils.eye_render import _cluster_map, _fisheye_split, render_eye
from precis.utils.toc_db import cluster_blocks
from precis.utils.working_set_render import render_working_set
from precis.workers.working_set import Extent, WorkingSet
from tests._refs import insert_gripe
from tests._skill_corpus import _install_corpus, _md


def _pe(body: str) -> str:
    m = re.search(r"pe\d+", body)
    assert m is not None, f"pe-handle not found in {body!r}"
    return m.group(0)


@pytest.mark.parametrize("kind", ["paper", "patent", "datasheet", "quest"])
def test_chunk_eye_positions_links_at_attachments(
    hub: Hub, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr703057: inbound and outbound links stay with their own attachment."""
    store = hub.live_store
    # quest went numeric (migration 0065) — only the named kinds take a slug.
    ref = store.insert_ref(
        kind=kind,
        slug=None if kind == "quest" else f"attached-{kind}",
        title="Attachment owner",
    )
    blocks = store.chunks.insert_chunks(
        ref.id, [ChunkInsert(ord=i, text=f"Passage {i}") for i in range(3)]
    )
    monkeypatch.setattr(
        "precis.utils.toc_db.cluster_blocks", lambda blocks: [(blocks, [])]
    )
    whole = store.insert_ref(kind="memory", slug=None, title="Whole record link")
    focus = store.insert_ref(kind="memory", slug=None, title="Focused link")
    other = store.insert_ref(kind="memory", slug=None, title="Neighbour link")
    store.add_link(src_ref_id=whole.id, dst_ref_id=ref.id, relation="related-to")
    # A quest is a container, not evidence — 'supports' is refused there.
    store.add_link(
        src_ref_id=ref.id,
        dst_ref_id=focus.id,
        relation="related-to" if kind == "quest" else "supports",
        src_pos=1,
    )
    store.add_link(
        src_ref_id=other.id, dst_ref_id=ref.id, relation="related-to", dst_pos=0
    )
    out = render_eye(
        store,
        handle_registry.format_handle(kind, blocks[1].id, chunk=True),
        "fisheye+1hop",
    )
    focus_h = handle_registry.format_handle(kind, blocks[1].id, chunk=True)
    other_h = handle_registry.format_handle(kind, blocks[0].id, chunk=True)
    assert out.index("Whole record link") < out.index(f"▸ {focus_h}")
    assert (
        out.index(f"▸ {focus_h}")
        < out.index("Focused link")
        < out.index(f"· {other_h}")
    )
    assert out.index(f"· {other_h}") < out.index("Neighbour link")
    assert out.count("Focused link") == out.count("Neighbour link") == 1
    assert re.search(r"Whole record link[^\n]*\n\n— cluster —", out)
    assert re.search(
        r"Passage 1\n— linked \(1 hop\) —\n[^\n]+\n[^\n]*Focused link", out
    )
    assert re.search(
        rf"Focused link[^\n]*\n\n  · {other_h}[^\n]*\n"
        r"— linked \(1 hop\) —\n[^\n]+\n[^\n]*Neighbour link",
        out,
    )


def test_paper_eye_includes_incoming_authorship(hub: Hub) -> None:
    store = hub.live_store
    paper = store.insert_ref(kind="paper", slug="authored-eye", title="Authored paper")
    author = store.insert_ref(
        kind="orcid", slug="0000-0002-1825-0097", title="Eye author"
    )
    store.add_link(src_ref_id=author.id, dst_ref_id=paper.id, relation="authored")
    out = render_eye(store, f"pa{paper.id}", "fisheye+1hop")
    assert "Authorship" in out
    assert "Eye author" in out


@dataclass
class _B:
    """A minimal ChunkRow stand-in for the pure cluster-render helpers — they read
    ``id`` / ``ord`` / ``keywords`` / ``text`` / ``chunk_kind`` only, and
    ``meta`` for the section-path fallback (gr520232)."""

    id: int
    ord: int
    keywords: list[str] = field(default_factory=list)
    text: str = ""
    chunk_kind: str = "paragraph"
    meta: dict = field(default_factory=dict)


def test_memory_eye_1hop_shows_link_neighborhood_by_relation(hub: Hub) -> None:
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="SEI thickness anomaly note")
    paper = store.insert_ref(kind="paper", slug="wenzel16", title="XPS depth profiling")
    mem2 = store.insert_ref(
        kind="memory", slug=None, title="Kinetics vs thermodynamics"
    )
    store.add_link(src_ref_id=mem.id, dst_ref_id=paper.id, relation="supports")
    store.add_link(src_ref_id=mem.id, dst_ref_id=mem2.id, relation="related-to")

    h = handle_registry.format_handle("memory", mem.id)
    out = render_eye(store, h, "fisheye+1hop")

    assert "SEI thickness anomaly note" in out  # the memory itself
    assert "— linked (1 hop) —" in out
    # each neighbor by handle + relation type
    assert f"supports: pa{paper.id} — XPS depth profiling" in out
    assert f"related-to: me{mem2.id} — Kinetics vs thermodynamics" in out


def test_claim_ring_collapses_source_and_lists_passage_handles(hub: Hub) -> None:
    store = hub.live_store
    finding = store.insert_ref(kind="finding", slug=None, title="Nanobud claim")
    paper = store.insert_ref(kind="paper", slug="nanobuds-one", title="Nanobuds I")
    other = store.insert_ref(kind="paper", slug="nanobuds-two", title="Nanobuds II")
    blocks = store.chunks.insert_chunks(
        paper.id,
        [
            ChunkInsert(ord=0, text="first evidence"),
            ChunkInsert(ord=1, text="second evidence"),
        ],
    )
    other_block = store.chunks.insert_chunks(
        other.id, [ChunkInsert(ord=0, text="independent evidence")]
    )[0]
    for block in blocks:
        store.add_link(
            src_ref_id=paper.id,
            dst_ref_id=finding.id,
            relation="corroborates",
            src_pos=block.ord,
        )
    store.add_link(
        src_ref_id=other.id,
        dst_ref_id=finding.id,
        relation="corroborates",
        src_pos=other_block.ord,
    )

    out = render_eye(
        store, handle_registry.format_handle("finding", finding.id), "fisheye+1hop"
    )

    assert out.count(f"pa{paper.id} — Nanobuds I") == 1
    assert out.count(f"pa{other.id} — Nanobuds II") == 1
    assert "×2" in out
    expected = " · ".join(
        f"{handle_registry.format_handle('paper', block.id, chunk=True)} ~{block.ord}"
        for block in blocks
    )
    assert f"({expected})" in out
    other_handle = handle_registry.format_handle("paper", other_block.id, chunk=True)
    assert f"({other_handle} ~{other_block.ord})" in out


def test_ring_row_names_focus_chunk(hub: Hub) -> None:
    """gr627629 slice 2: a chunk-grounded edge keeps a route back to the
    *focus's own* passage — the hub's row on the paper's eye names
    ``via pc<id> ~<ord>``; a whole-paper edge renders no via."""
    store = hub.live_store
    paper = store.insert_ref(kind="paper", slug="via-paper", title="Evidence paper")
    hub_ref = store.insert_ref(kind="finding", slug=None, title="claim hub")
    block = store.chunks.insert_chunks(
        paper.id, [ChunkInsert(ord=0, text="the carrying passage")]
    )[0]
    store.add_link(
        src_ref_id=paper.id,
        dst_ref_id=hub_ref.id,
        relation="corroborates",
        src_pos=block.ord,
    )
    plain = store.insert_ref(kind="memory", slug=None, title="plain note")
    store.add_link(src_ref_id=paper.id, dst_ref_id=plain.id, relation="related-to")

    out = render_eye(
        store, handle_registry.format_handle("paper", paper.id), "fisheye+1hop"
    )

    pc = handle_registry.format_handle("paper", block.id, chunk=True)
    claim_row = next(l for l in out.splitlines() if "claim hub" in l)
    assert f"via {pc} ~0" in claim_row
    plain_row = next(l for l in out.splitlines() if "plain note" in l)
    assert "via" not in plain_row


def test_ring_group_header_counts_targets_and_edges(hub: Hub) -> None:
    """gr627629 slice 3: a target reached by two chunk-grounded edges of
    the focus renders its group header as ``(1 target · 2 edges)`` — a
    folded fan-in must not read as a single edge; equal counts stay
    ``(N)``."""
    store = hub.live_store
    paper = store.insert_ref(kind="paper", slug="folded-src", title="Folded evidence")
    hub_ref = store.insert_ref(kind="finding", slug=None, title="claim hub")
    blocks = store.chunks.insert_chunks(
        paper.id,
        [
            ChunkInsert(ord=0, text="passage one"),
            ChunkInsert(ord=1, text="passage two"),
        ],
    )
    for block in blocks:
        store.add_link(
            src_ref_id=paper.id,
            dst_ref_id=hub_ref.id,
            relation="corroborates",
            src_pos=block.ord,
        )
    one = store.insert_ref(kind="memory", slug=None, title="note one")
    two = store.insert_ref(kind="memory", slug=None, title="note two")
    for target in (one, two):
        store.add_link(src_ref_id=paper.id, dst_ref_id=target.id, relation="related-to")

    out = render_eye(
        store, handle_registry.format_handle("paper", paper.id), "fisheye+1hop"
    )

    assert "corroborates (1 target · 2 edges):" in out
    assert "related-to (2):" in out


def test_memory_eye_1hop_marks_an_audit_flagged_neighbour(hub: Hub) -> None:
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="Focus")
    clean = store.insert_ref(kind="memory", slug=None, title="Clean note")
    flagged = store.insert_ref(kind="memory", slug=None, title="Flagged note")
    for near in (clean, flagged):
        store.add_link(src_ref_id=mem.id, dst_ref_id=near.id, relation="related-to")
    store.add_tag(flagged.id, Tag.closed("AUDIT", "ungrounded-number"), set_by="system")

    out = render_eye(
        store, handle_registry.format_handle("memory", mem.id), "fisheye+1hop"
    )

    assert re.search(
        rf"me{flagged.id} — Flagged note · -\d+s  \[AUDIT:ungrounded-number\]",
        out,
    )
    assert re.search(rf"me{clean.id} — Clean note · -\d+s\n", out)
    assert out.count("[AUDIT:ungrounded-number]") == 1


def test_eye_rows_and_head_carry_ranked_tag_chips(hub: Hub) -> None:
    """gr520321 ruling (comment 1): every tag when ≤4, top-4-by-rank
    then ``+N more`` above that; ``STATUS:open`` drops only on
    open-by-default kinds (todo/gripe), and the focus head shows its
    own chips with the wider cap."""
    store = hub.live_store
    focus = store.insert_ref(kind="todo", slug=None, title="Focus todo")
    done = insert_gripe(store, "A closed gripe", status="done")
    noisy = store.insert_ref(kind="memory", slug=None, title="Tagged note")
    for near in (done, noisy):
        store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    store.add_tag(done.id, Tag.closed("PRIO", "high"), set_by="system")
    store.add_tag(done.id, Tag.open("pcb-dogfood"), set_by="system")
    store.add_tag(noisy.id, Tag.closed("STATUS", "open"), set_by="system")
    for value in ("one", "two", "three", "four", "five"):
        store.add_tag(noisy.id, Tag.open(value), set_by="system")
    store.add_tag(focus.id, Tag.closed("STATUS", "open"), set_by="system")
    store.add_tag(focus.id, Tag.open("planning"), set_by="system")

    out = render_eye(
        store, handle_registry.format_handle("todo", focus.id), "fisheye+1hop"
    )
    # Focus header: [planning] but not the context-restating STATUS:open.
    assert "[planning]" in out.splitlines()[0]
    assert "STATUS" not in out.splitlines()[0]
    # A closed gripe neighbour visibly reads done; axes rank before
    # free-form, free-form sorts by value.
    row = next(ln for ln in out.splitlines() if f"gr{done.id}" in ln)
    assert row.rstrip().endswith("[STATUS:done] [PRIO:high] [pcb-dogfood]")
    # Six tags on a memory: STATUS is NOT open-by-default noise here, so
    # it heads the row, then three free-form chips, then the overflow.
    nrow = next(ln for ln in out.splitlines() if f"me{noisy.id}" in ln)
    assert nrow.rstrip().endswith("[STATUS:open] [five] [four] [one] +2 more")


def test_eye_head_sinks_unlisted_uppercase_axes_to_the_tail(hub: Hub) -> None:
    """gr524226: an unlisted all-uppercase axis is pipeline bookkeeping
    (``*CASCADE``, ``INBOUND``) — it sorts past the seeded tail, so the
    ref's own meaning tags (seeded axes and unlisted lowercase ones)
    lead the header chips instead of the least informative ones."""
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Pipeline-tagged")
    for ns, value in (
        ("DOMAINCASCADE", "1"),
        ("INBOUND", "pending"),
        ("STUDYTYPECASCADE", "1"),
        ("TOPICCASCADE", "3-75b618c5"),
        ("DOMAIN", "other"),
        ("STUDYTYPE", "unknown"),
        ("DREAM", "acquire"),
    ):
        store.add_tag(focus.id, Tag.closed(ns, value), set_by="system")
    # A free-form tag that happens to carry a colon parses as ``OPEN``
    # (the ``thread:…``/``cluster:…`` chips on real refs are these) —
    # the free-form slot leads ahead of the categorizer axes too.
    store.add_tag(focus.id, Tag.open("thread:agent-surface"), set_by="system")

    out = render_eye(
        store, handle_registry.format_handle("memory", focus.id), "fisheye"
    )
    head = out.splitlines()[0]
    assert re.search(
        r"\[thread:agent-surface\] \[DOMAIN:other\] \[STUDYTYPE:unknown\] "
        r"\[DREAM:acquire\] \[DOMAINCASCADE:1\] \[INBOUND:pending\] "
        r"\[STUDYTYPECASCADE:1\] \[TOPICCASCADE:3-75b618c5\] "
        r"\[created -\d+s( · .*)?\]$",
        head,
    )


def test_eye_row_drops_the_space_the_ring_filter_already_applied(
    hub: Hub,
) -> None:
    """The ruling's other drop: a ``SPACE`` tag equal to the applied
    ring filter restates the context; unfiltered it still shows."""
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    near = store.insert_ref(kind="memory", slug=None, title="Near")
    store.add_tag(near.id, Tag.closed("SPACE", "repo-dev"), set_by="system")
    store.add_tag(near.id, Tag.open("planning"), set_by="system")
    store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    h = handle_registry.format_handle("memory", focus.id)

    out = render_eye(store, h, "fisheye+1hop", ring={"space": "repo-dev"})
    row = next(ln for ln in out.splitlines() if f"me{near.id}" in ln)
    assert "[planning]" in row
    assert "[SPACE:repo-dev]" not in row

    unfiltered = render_eye(store, h, "fisheye+1hop")
    row = next(ln for ln in unfiltered.splitlines() if f"me{near.id}" in ln)
    assert "[SPACE:repo-dev]" in row


def test_memory_eye_1hop_labels_a_codeless_neighbour_by_kind_and_slug(
    hub: Hub,
) -> None:
    """gr476896: a ring holding a codeless cache (no handle code) raised
    KeyError and the whole eye failed. The neighbour renders as
    ``<kind>:<slug>``, the form ``get`` resolves."""
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="Focus")
    cache = store.insert_ref(
        kind="math", slug="characteristic-length-nanoparticles", title="ℓc search"
    )
    paper = store.insert_ref(kind="paper", slug="wenzel16", title="XPS profiling")
    for near in (cache, paper):
        store.add_link(src_ref_id=mem.id, dst_ref_id=near.id, relation="related-to")

    out = render_eye(
        store, handle_registry.format_handle("memory", mem.id), "fisheye+1hop"
    )

    assert "  related-to (2):" in out
    assert "math:characteristic-length-nanoparticles — ℓc search" in out
    assert f"pa{paper.id} — XPS profiling" in out


def test_memory_eye_1hop_caps_a_relation_group_with_overflow_line(hub: Hub) -> None:
    """A relation group over ``_NEIGHBOR_GROUP_CAP`` (8) is capped, not
    dumped flat — the truncated tail surfaces as an explicit ``… +N more``
    line rather than silently vanishing (project §6: no silent cap)."""
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="Hub note")
    others = [
        store.insert_ref(kind="memory", slug=None, title=f"Related note {i}")
        for i in range(10)
    ]
    for other in others:
        store.add_link(src_ref_id=mem.id, dst_ref_id=other.id, relation="related-to")

    h = handle_registry.format_handle("memory", mem.id)
    out = render_eye(store, h, "fisheye+1hop")

    assert "  related-to (10):" in out
    assert out.count("— Related note") == 8
    assert "… +2 more" in out


def test_memory_eye_1hop_counts_overflow_against_live_neighbours(hub: Hub) -> None:
    """The cap and the ``+N more`` count are against *rendered* neighbours,
    not raw edges. Nine edges of which two point at soft-deleted refs is
    seven live neighbours — under the cap, so no overflow line at all.
    Counting edges instead would render seven rows and claim two more."""
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="Hub note")
    others = [
        store.insert_ref(kind="memory", slug=None, title=f"Related note {i}")
        for i in range(9)
    ]
    for other in others:
        store.add_link(src_ref_id=mem.id, dst_ref_id=other.id, relation="related-to")
    for dead in others[:2]:
        store.retire_ref(dead.id)

    h = handle_registry.format_handle("memory", mem.id)
    out = render_eye(store, h, "fisheye+1hop")

    assert "  related-to (7):" in out
    assert out.count("— Related note") == 7
    assert "more" not in out


def test_eye_ring_collapses_parallel_chunk_edges_into_one_source_row(
    hub: Hub,
) -> None:
    """gr524665: N chunk-grounded edges from one source (a claim hub's
    evidence — ``paper:slug~29``/``~28``/``~21``/``~30`` — or any other
    passage-level link fan-in) rendered the same source row N times,
    reading as a duplicate-edge bug. The ring collapses them: one row
    per neighbour, a ``×N`` count, and the far-end ``pc<id> ~<ord>``
    handles so each passage stays reachable."""
    store = hub.live_store
    note = store.insert_ref(kind="memory", slug=None, title="Focus claim")
    paper = store.insert_ref(
        kind="paper",
        slug="zhu2009magnetism",
        title="Magnetism in hybrid carbon nanostructures",
    )
    store.chunks.insert_chunks(
        paper.id, [ChunkInsert(ord=i, text=f"passage {i}") for i in range(5)]
    )
    for ord_ in range(5):
        store.add_link(
            src_ref_id=paper.id,
            src_pos=ord_,
            dst_ref_id=note.id,
            relation="corroborates",
        )
    # a second source grounded at one passage …
    single = store.insert_ref(kind="paper", slug="one-pass", title="One passage")
    store.chunks.insert_chunks(single.id, [ChunkInsert(ord=0, text="p0")])
    store.add_link(
        src_ref_id=single.id,
        src_pos=0,
        dst_ref_id=note.id,
        relation="corroborates",
    )
    # … and a plain ref-level edge beside them
    plain = store.insert_ref(kind="paper", slug="plain", title="Ref-level source")
    store.add_link(src_ref_id=plain.id, dst_ref_id=note.id, relation="corroborates")

    out = render_eye(
        store, handle_registry.format_handle("memory", note.id), "fisheye+1hop"
    )

    # the group header counts targets and edges apart — 3 unique sources
    # under 7 folded edges (gr627629); the rows are unique sources, not
    # raw edges
    assert "  <-corroborates (3 targets · 7 edges):" in out
    assert out.count("Magnetism in hybrid carbon nanostructures") == 1
    row = next(ln for ln in out.splitlines() if "Magnetism" in ln)
    assert "×5" in row
    # the passages stay reachable — pc handles ord-suffixed like the doc
    # eye's rows, first few then a visible +N more
    assert len(re.findall(r"pc\d+ ~\d", row)) == 4
    assert "+1 more" in row
    srow = next(ln for ln in out.splitlines() if "One passage" in ln)
    assert re.search(r"pc\d+ ~0", srow) and "×" not in srow
    prow = next(ln for ln in out.splitlines() if "Ref-level source" in ln)
    assert "×" not in prow and "pc" not in prow


def test_ring_registry_names_only_registered_relations(hub: Hub) -> None:
    """Every slug the ring follows is a live relation — a typo in a ring
    group would otherwise render nothing, silently."""
    from precis.utils.refeye import RING_RELATIONS

    unregistered = RING_RELATIONS - hub.live_store.valid_relations()
    assert not unregistered, sorted(unregistered)


def test_quest_eye_1hop_reads_serves_from_both_sides(hub: Hub) -> None:
    """``fisheye-everywhere.md`` AC 2: a quest's ring shows what it serves
    and what serves it, under the Roadmap group, each edge read from this
    side — the one stored ``serves`` row is ``serves`` on the child's eye
    and ``served-by`` on the parent's."""
    store = hub.live_store
    parent = store.insert_ref(kind="quest", slug=None, title="Grow the mesh")
    child = store.insert_ref(kind="quest", slug=None, title="Ship the ring")
    grandchild = store.insert_ref(kind="quest", slug=None, title="Pin the groups")
    store.add_link(src_ref_id=child.id, dst_ref_id=parent.id, relation="serves")
    store.add_link(src_ref_id=grandchild.id, dst_ref_id=child.id, relation="serves")

    h = handle_registry.format_handle("quest", child.id)
    out = render_eye(store, h, "fisheye+1hop")
    ph = handle_registry.format_handle("quest", parent.id)
    gh = handle_registry.format_handle("quest", grandchild.id)
    assert "Roadmap:" in out
    assert f"  serves: {ph} — Grow the mesh" in out
    assert f"  served-by: {gh} — Pin the groups" in out


def test_concept_and_component_rings_render_their_families(hub: Hub) -> None:
    store = hub.live_store
    calc = store.insert_ref(kind="concept", slug=None, title="Calculus")
    algebra = store.insert_ref(kind="concept", slug=None, title="Algebra")
    store.add_link(
        src_ref_id=calc.id, dst_ref_id=algebra.id, relation="has-prerequisite"
    )
    out = render_eye(
        store, handle_registry.format_handle("concept", algebra.id), "fisheye+1hop"
    )
    ch = handle_registry.format_handle("concept", calc.id)
    assert "Concepts:" in out and f"prerequisite-of: {ch} — Calculus" in out

    frame = store.insert_ref(kind="component", slug="frame", title="Frame")
    bolt = store.insert_ref(kind="component", slug="m3-bolt", title="M3 bolt")
    store.add_link(src_ref_id=frame.id, dst_ref_id=bolt.id, relation="contains")
    out = render_eye(
        store, handle_registry.format_handle("component", bolt.id), "fisheye+1hop"
    )
    fh = handle_registry.format_handle("component", frame.id)
    assert "Parts:" in out and f"part-of: {fh} — Frame" in out


def test_inbound_edge_without_an_inverse_reads_with_an_arrow(hub: Hub) -> None:
    """``see-also`` is asymmetric with no inverse slug: from the target's
    side it reads ``<-see-also``, never as if this ref were the source."""
    store = hub.live_store
    a = store.insert_ref(kind="memory", slug=None, title="Points out")
    b = store.insert_ref(kind="memory", slug=None, title="Pointed at")
    store.add_link(src_ref_id=a.id, dst_ref_id=b.id, relation="see-also")
    out = render_eye(
        store, handle_registry.format_handle("memory", b.id), "fisheye+1hop"
    )
    assert f"  <-see-also: me{a.id} — Points out" in out
    out = render_eye(
        store, handle_registry.format_handle("memory", a.id), "fisheye+1hop"
    )
    assert f"  see-also: me{b.id} — Pointed at" in out


def test_memory_eye_below_1hop_omits_the_link_neighborhood(hub: Hub) -> None:
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="A note")
    other = store.insert_ref(kind="memory", slug=None, title="Linked")
    store.add_link(src_ref_id=mem.id, dst_ref_id=other.id, relation="related-to")
    h = handle_registry.format_handle("memory", mem.id)
    assert "— linked" not in render_eye(store, h, "verbatim")
    assert "— linked" not in render_eye(store, h, "summary")


def test_memory_eye_kwd_is_a_one_line_bookmark(hub: Hub) -> None:
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="Bookmark me")
    h = handle_registry.format_handle("memory", mem.id)
    out = render_eye(store, h, "kwd")
    assert out.startswith("· ") and "Bookmark me" in out and "\n" not in out


def test_doc_eye_empty_paper_renders_the_head(hub: Hub) -> None:
    # A paper with no body chunks yet degrades to its head line — never a crash.
    store = hub.live_store
    paper = store.insert_ref(kind="paper", slug="li21", title="Cryo-EM SEI")
    h = handle_registry.format_handle("paper", paper.id)
    out = render_eye(store, h, "verbatim")
    assert f"pa{paper.id}" in out and "Cryo-EM SEI" in out


# ── the keyword-cluster fisheye (paper / patent / web) ────────────────


def test_cluster_blocks_short_body_is_one_cluster_per_block() -> None:
    blocks = [_B(id=100 + i, ord=i, keywords=[f"k{i}"], text=f"t{i}") for i in range(5)]
    clusters = cluster_blocks(blocks)
    assert len(clusters) == 5
    assert all(len(bucket) == 1 for bucket, _ in clusters)


def test_cluster_blocks_groups_a_long_body_by_keyword_regime() -> None:
    # Two keyword regimes over a long body → a boundary the DP splits on, every
    # block accounted for in reading order.
    blocks = [
        _B(
            id=200 + i,
            ord=i,
            keywords=(["alpha", "beta"] if i < 20 else ["gamma", "delta"]),
            text="x",
        )
        for i in range(40)
    ]
    clusters = cluster_blocks(blocks)
    assert len(clusters) >= 2
    flat = [b.ord for bucket, _ in clusters for b in bucket]
    assert flat == list(range(40))


def test_cluster_map_is_pc_addressed_with_no_verbatim() -> None:
    blocks = [
        _B(id=300 + i, ord=i, keywords=[f"k{i}"], text=f"BODYTEXT{i}") for i in range(5)
    ]
    out = _cluster_map("paper", cluster_blocks(blocks))
    assert "clusters" in out
    assert "pc300" in out  # lead chunk handle, universal
    assert "BODYTEXT0" not in out  # a whole-doc eye never spills verbatim text
    assert "~" not in out  # never the legacy slug~pos form


def test_fisheye_split_opens_the_eye_chunk_within_its_cluster() -> None:
    blocks = [
        _B(
            id=400 + i,
            ord=i,
            keywords=(["alpha"] if i < 20 else ["gamma"]),
            text=f"VERBATIM{i}",
        )
        for i in range(40)
    ]
    clusters = cluster_blocks(blocks)
    out = _fisheye_split("paper", clusters, eye_ord=5, ext=Extent.FULL)
    # the eye chunk: marked + full verbatim text; ``~<ord>`` prints like
    # the chunk-get header so a range read needs no TOC trip (gr520328)
    assert "▸ pc405 ~5" in out
    assert "VERBATIM5" in out
    # a same-cluster neighbour appears as a summary line (its keywords), not text
    assert "· pc404 ~4" in out
    assert "VERBATIM4" not in out
    # the far cluster is collapsed to one drillable label, not expanded
    assert "pc420" in out
    assert "VERBATIM25" not in out
    # the cluster label keeps its bare lead handle — no ``~`` there
    assert "pc420 ~" not in out


def test_fisheye_split_collapses_a_big_home_clusters_far_tail() -> None:
    # A keyword-homogeneous section clusters into one big bucket; eyeing into it
    # windows around the eye and collapses the far tail to a ⋯ marker.
    blocks = [
        _B(id=600 + i, ord=i, keywords=["alpha"], text=f"t{i}") for i in range(40)
    ]
    clusters = cluster_blocks(blocks)
    # one dominant cluster (all keywords identical → distance 0 everywhere)
    out = _fisheye_split("paper", clusters, eye_ord=20, ext=Extent.FULL)
    assert "▸ pc620" in out
    assert "⋯" in out  # the far tail collapsed, not dumped
    # a chunk far past the forward window is not rendered as its own line
    assert "pc639" not in out


def test_fisheye_split_summary_eye_is_a_summary_not_verbatim() -> None:
    blocks = [
        _B(id=500 + i, ord=i, keywords=["alpha"], text=f"VERBATIM{i}") for i in range(6)
    ]
    clusters = cluster_blocks(blocks)
    out = _fisheye_split("paper", clusters, eye_ord=2, ext=Extent.SUMMARY)
    assert "▸ pc502" in out
    assert "VERBATIM2" not in out  # summary eye is a summary, no full text


def _seed_paper_with_keyworded_body(
    store, *, slug: str, title: str, regimes: list[list[str]]
) -> int:
    """Insert a paper + one body chunk per keyword set, stamping the keywords the
    ``chunk_keywords`` worker would (it doesn't run in tests). Returns ref_id."""
    ref = store.insert_ref(kind="paper", slug=slug, title=title)
    store.chunks.insert_chunks(
        ref.id,
        [ChunkInsert(ord=i, text=f"body of chunk {i}") for i in range(len(regimes))],
    )
    with store.pool.connection() as conn:
        for i, kws in enumerate(regimes):
            conn.execute(
                "UPDATE chunks SET keywords = %s WHERE ref_id = %s AND ord = %s",
                (kws, ref.id, i),
            )
    return ref.id


def test_doc_eye_whole_paper_renders_the_cluster_map(hub: Hub) -> None:
    store = hub.live_store
    ref_id = _seed_paper_with_keyworded_body(
        store,
        slug="mao18",
        title="Rigidity percolation",
        regimes=[["isostatic"], ["maxwell"], ["floppy"], ["auxetic"]],
    )
    out = render_eye(store, handle_registry.format_handle("paper", ref_id), "summary")
    assert "Rigidity percolation" in out
    assert "clusters" in out  # the cluster map, not a flat body
    assert re.search(r"pc\d+", out)  # pc-addressed cluster handles
    assert "~" not in out


def test_doc_eye_chunk_handle_opens_that_chunk(hub: Hub) -> None:
    store = hub.live_store
    ref_id = _seed_paper_with_keyworded_body(
        store,
        slug="sun19",
        title="Twisted kagome",
        regimes=[["a"], ["a"], ["a"], ["a"], ["a"]],
    )
    # resolve the ord=2 chunk's universal pc handle, then eye it
    blocks = store.chunks.list_chunks_for_ref(ref_id)
    eye = blocks[2]
    pc = handle_registry.format_handle("paper", eye.id, chunk=True)
    out = render_eye(store, pc, "verbatim")
    assert f"▸ {pc}" in out  # the eye chunk, marked
    assert "body of chunk 2" in out  # its verbatim text


def test_doc_eye_leads_with_the_meta_abstract(hub: Hub) -> None:
    """gr520232: the whole-doc eye opens on the abstract, then the
    outline — before the fix it was head + bare cluster rows only."""
    store = hub.live_store
    ref_id = _seed_paper_with_keyworded_body(
        store, slug="abs19", title="Wet sensors", regimes=[["a"], ["b"]]
    )
    store.stamp_ref_meta(ref_id, {"abstract": "We measured leaf wetness."})
    out = render_eye(store, handle_registry.format_handle("paper", ref_id), "summary")
    lines = out.splitlines()
    abs_i = next(i for i, ln in enumerate(lines) if "leaf wetness" in ln.lower())
    map_i = next(i for i, ln in enumerate(lines) if "clusters" in ln)
    assert abs_i < map_i


def test_doc_eye_marks_a_body_derived_abstract_as_such(hub: Hub) -> None:
    """No ``meta.abstract`` → the leading body paragraph still leads,
    labelled so it never reads as the publisher's abstract."""
    store = hub.live_store
    ref = store.insert_ref(kind="paper", slug="bodyabs", title="T")
    store.chunks.insert_chunks(
        ref.id,
        [
            ChunkInsert(
                ord=0,
                text="We study leaf wetness sensor exposure in the field.",
                meta={"section_path": ["Abstract"]},
            )
        ],
    )
    out = render_eye(store, handle_registry.format_handle("paper", ref.id), "summary")
    assert "Abstract (from body text):" in out
    assert "sensor exposure" in out


def test_doc_eye_labels_clusters_by_section_when_keywords_pending(
    hub: Hub,
) -> None:
    """gr520232 root cause: a keyword-barren body clustered into two
    unlabelled ranges. The section_path outline labels it instead."""
    store = hub.live_store
    ref = store.insert_ref(kind="paper", slug="secpaper", title="Sectioned")
    store.chunks.insert_chunks(
        ref.id,
        [
            ChunkInsert(
                ord=i,
                text="x" * 200,
                meta={"section_path": ["1. Introduction" if i < 15 else "2. Methods"]},
            )
            for i in range(30)
        ],
    )
    out = render_eye(store, handle_registry.format_handle("paper", ref.id), "verbatim")
    assert "Introduction" in out and "Methods" in out


def test_chunk_summary_preview_strips_markup(hub: Hub) -> None:
    """gr520231: cluster previews leaked ``<sup>`` author marks and
    ``**`` emphasis verbatim."""
    from precis.utils.eye_render import _chunk_summary

    block = _B(
        id=1,
        ord=0,
        text="**Citation:** Gleason<sup>c</sup>, Sentelhasa — sensor exposure.",
    )
    out = _chunk_summary(block)
    assert "<sup>" not in out and "**" not in out
    assert "sensor exposure" in out


def test_paper_eye_1hop_surfaces_a_linked_note_both_ways(hub: Hub) -> None:
    """Links are symmetric: a note linked to a paper must appear when you fisheye
    the PAPER (not only when you fisheye the note)."""
    store = hub.live_store
    paper = store.insert_ref(kind="paper", slug="wenzel16", title="XPS profiling")
    note = store.insert_ref(kind="memory", slug=None, title="XPS caveat note")
    store.add_link(src_ref_id=note.id, dst_ref_id=paper.id, relation="related-to")

    paper_out = render_eye(
        store, handle_registry.format_handle("paper", paper.id), "fisheye+1hop"
    )
    assert "— linked (1 hop) —" in paper_out
    assert f"related-to: me{note.id} — XPS caveat note" in paper_out

    note_out = render_eye(
        store, handle_registry.format_handle("memory", note.id), "fisheye+1hop"
    )
    assert f"related-to: pa{paper.id} — XPS profiling" in note_out


def test_working_set_mixes_tree_and_link_eyes(hub: Hub) -> None:
    store = hub.live_store
    plan = PlanHandler(hub=hub)
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    plan.put(id="p", title="A Plan", project=proj)
    sec = _pe(plan.put(id="p", text="a section", at={"last": True}).body)
    mem = store.insert_ref(kind="memory", slug=None, title="a standalone note")

    ws = WorkingSet()
    ws.focus(sec, "fisheye")  # tree eye
    ws.focus(handle_registry.format_handle("memory", mem.id), "verbatim")  # link eye

    out = render_working_set(store, ws)
    assert "a section" in out  # the plan block
    assert "a standalone note" in out  # the memory block, rendered standalone


def test_unresolvable_flat_eye_degrades_not_crashes(hub: Hub) -> None:
    ws = WorkingSet()
    ws.focus("me999999", "verbatim")  # no such memory
    out = render_working_set(hub.live_store, ws)
    assert "unrenderable" in out  # marker, not an exception


# ── fisheye+2hop and +recall (fisheye-everywhere.md AC 3-4) ────────────


@pytest.mark.parametrize("kind", ["memory", "paper"])
@pytest.mark.parametrize("hops", [1, 2])
def test_empty_eye_rung_offers_explicit_recall_without_running_it(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, kind: str, hops: int
) -> None:
    """gr556000: sparse link and document eyes name the requested empty rung."""
    store = hub.live_store
    focus = store.insert_ref(
        kind=kind,
        slug="isolated-focus" if kind == "paper" else None,
        title="Isolated focus",
    )
    handle = handle_registry.format_handle(kind, focus.id)

    def unexpected_recall(*args: Any, **kwargs: Any) -> str:
        pytest.fail("a structural extent must not run recall automatically")

    monkeypatch.setattr("precis.utils.eye_render._recall", unexpected_recall)
    out = render_eye(store, handle, f"fisheye+{hops}hop")

    unit = "hop" if hops == 1 else "hops"
    expected = (
        f"no structural neighbours at {hops} {unit}; wider: "
        f"{render_verb('get', kind, id=str(handle), extent=f'fisheye+{hops}hop+recall')}"
    )
    assert [
        line for line in out.splitlines() if "no structural neighbours" in line
    ] == [expected]
    assert out.count("wider:") == 1
    assert "— recall" not in out


@pytest.mark.parametrize("kind", ["memory", "paper"])
def test_empty_second_hop_preserves_the_nonempty_first_hop(hub: Hub, kind: str) -> None:
    store = hub.live_store
    focus = store.insert_ref(
        kind=kind, slug="focus" if kind == "paper" else None, title="Focus"
    )
    near = store.insert_ref(kind="memory", slug=None, title="Only neighbour")
    store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    handle = handle_registry.format_handle(kind, focus.id)

    first = render_eye(store, handle, "fisheye+1hop")
    second = render_eye(store, handle, "fisheye+2hop")

    assert f"related-to: me{near.id} — Only neighbour" in first
    assert "no structural neighbours" not in first
    assert "wider:" not in first
    hint = (
        "no structural neighbours at 2 hops; wider: "
        f"{render_verb('get', kind, id=str(handle), extent='fisheye+2hop+recall')}"
    )

    # Age chips may tick between calls; all other first-hop output stays intact.
    def normalize_age(text: str) -> str:
        return re.sub(r"-\d+s", "-Ns", text)

    assert normalize_age(second) == normalize_age(first) + "\n\n" + hint


def test_empty_filtered_eye_wider_call_preserves_the_ring(hub: Hub) -> None:
    from precis.mcpd.calls import parse
    from precis.utils.eye_render import RingFilter

    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    near = store.insert_ref(kind="memory", slug=None, title="Excluded neighbour")
    store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    handle = handle_registry.format_handle("memory", focus.id)
    ring = {
        "kinds": ["paper", "finding"],
        "space": ["repo-dev", "research"],
        "tags": ["scratch-for:td575121"],
    }

    out = render_eye(store, handle, "fisheye+1hop", ring=ring)

    hint = next(line for line in out.splitlines() if "wider:" in line)
    tool, path, params = parse(hint.split("wider: ", 1)[1])
    assert tool == "get"
    assert path == "memory/get"
    assert params["id"] == handle
    assert params["extent"] == "fisheye+1hop+recall"
    assert RingFilter.parse(params["ring"]) == RingFilter.parse(ring)


def test_empty_document_chunk_eye_wider_call_keeps_the_passage_focus(hub: Hub) -> None:
    store = hub.live_store
    focus = store.insert_ref(kind="paper", slug="passage-focus", title="Passage focus")
    block = store.chunks.insert_chunks(
        focus.id, [ChunkInsert(ord=0, text="A focused passage")]
    )[0]
    handle = handle_registry.format_handle("paper", block.id, chunk=True)

    out = render_eye(store, handle, "fisheye+1hop")

    expected = (
        "no structural neighbours at 1 hop; wider: "
        f"{render_verb('get', 'paper', id=str(handle), extent='fisheye+1hop+recall')}"
    )
    assert expected in out.splitlines()


@pytest.mark.parametrize("kind", ["memory", "paper"])
@pytest.mark.parametrize("hops", [1, 2])
def test_empty_recall_eye_does_not_offer_another_widening(
    hub: Hub, kind: str, hops: int
) -> None:
    store = hub.live_store
    focus = store.insert_ref(
        kind=kind,
        slug="unembedded-focus" if kind == "paper" else None,
        title="Unembedded focus",
    )
    handle = handle_registry.format_handle(kind, focus.id)

    out = render_eye(store, handle, f"fisheye+{hops}hop+recall")

    unit = "hop" if hops == 1 else "hops"
    assert f"no structural neighbours at {hops} {unit}" in out.splitlines()
    assert "— recall: no embedded chunk on this ref yet —" in out
    assert "wider:" not in out
    assert "Next:" not in out


def _two_hop_fixture(hub: Hub) -> tuple[Any, Any, list[Any]]:
    """me(focus) —related-to→ me(b), me(c); b cites p1, p2; c cites p1.
    The second hop from the focus is {p1, p2} via cites — two distinct
    papers, though three edges reach them."""
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus note")
    b = store.insert_ref(kind="memory", slug=None, title="Note B")
    c = store.insert_ref(kind="memory", slug=None, title="Note C")
    papers = [
        store.insert_ref(kind="paper", slug=f"p{i}", title=f"Paper {i}") for i in (1, 2)
    ]
    for near in (b, c):
        store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    store.add_link(src_ref_id=b.id, dst_ref_id=papers[0].id, relation="cites")
    store.add_link(src_ref_id=b.id, dst_ref_id=papers[1].id, relation="cites")
    store.add_link(src_ref_id=c.id, dst_ref_id=papers[0].id, relation="cites")
    # An edge back to the focus and one between two first-hop refs are
    # already on screen; neither may count.
    store.add_link(src_ref_id=b.id, dst_ref_id=c.id, relation="see-also")
    return store, focus, papers


def test_second_hop_counts_distinct_refs_per_kind_and_label(hub: Hub) -> None:
    store, focus, _papers = _two_hop_fixture(hub)
    out = render_eye(
        store, handle_registry.format_handle("memory", focus.id), "fisheye+2hop"
    )
    assert "— linked (1 hop) —" in out, "the first hop still renders"
    assert "— second hop (2 neighbours out" in out
    assert "  2 paper via cites" in out
    assert "see-also" not in out.split("— second hop")[1]


def test_second_hop_expands_one_group_with_q(hub: Hub) -> None:
    store, focus, papers = _two_hop_fixture(hub)
    h = handle_registry.format_handle("memory", focus.id)
    store.add_tag(
        papers[1].id, Tag.closed("AUDIT", "ungrounded-number"), set_by="system"
    )
    out = render_eye(store, h, "fisheye+2hop", q="paper:cites")
    assert "— second hop: 2 paper via cites —" in out
    assert re.search(rf"pa{papers[0].id} — Paper 1 · -\d+s\n", out)
    assert re.search(
        rf"pa{papers[1].id} — Paper 2 · -\d+s  \[AUDIT:ungrounded-number\]", out
    )
    assert "— linked (1 hop) —" not in out, "an expansion shows the group only"
    with pytest.raises(ValueError, match="groups here: paper:cites"):
        render_eye(store, h, "fisheye+2hop", q="patent:cites")
    with pytest.raises(ValueError, match="second-hop group at fisheye\\+2hop"):
        render_eye(store, h, "fisheye+1hop", q="paper:cites")


def test_second_hop_and_recall_refused_on_tree_kinds() -> None:
    for extent in ("fisheye+2hop", "+recall"):
        with pytest.raises(ValueError, match="stop at fisheye\\+1hop"):
            render_eye(None, "dc5", extent)


def test_parse_extent_reads_the_recall_suffix() -> None:
    from precis.utils.eye_render import parse_extent

    assert parse_extent("+recall") == (Extent.HOP1, True)
    assert parse_extent("fisheye+recall") == (Extent.FIDELITY, True)
    assert parse_extent("fisheye+2hop") == (Extent.HOP2, False)
    assert parse_extent("kwd") == (Extent.TOC, False)
    with pytest.raises(ValueError, match="unknown extent"):
        parse_extent("fisheye+3hop")


def _embedded_memory(runtime: Any, text: str) -> int:
    out = runtime.dispatch("put", {"kind": "memory", "text": text})
    m = re.search(r'"id": (\d+)', out)
    assert m, out
    ref_id = int(m.group(1))
    store = runtime.hub.live_store
    (cid,) = store.chunks.card_chunk_ids([ref_id])
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status, attempts) "
            "VALUES (%s, 'bge-m3', %s, 'ok', 1) "
            "ON CONFLICT (chunk_id, embedder) DO UPDATE "
            "SET vector = EXCLUDED.vector, status = 'ok'",
            (cid, runtime.hub.embed_one(text)),
        )
    return ref_id


def test_recall_lists_the_nearest_unlinked_memory(runtime_with_store: Any) -> None:
    rt = runtime_with_store
    a = _embedded_memory(rt, "copper catalyses nitrate reduction")
    b = _embedded_memory(rt, "copper catalyses nitrate reduction")
    store = rt.hub.live_store
    out = render_eye(store, handle_registry.format_handle("memory", a), "+recall")
    assert "— recall (nearest by embedding, finding+memory, k≤8) —" in out
    assert f"me{b}" in out
    assert f"me{a} —" not in out.split("— recall")[1], "never recalls itself"


def test_recall_says_so_when_the_ref_is_not_embedded(hub: Hub) -> None:
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="Fresh note")
    out = render_eye(store, handle_registry.format_handle("memory", mem.id), "+recall")
    assert "— recall: no embedded chunk on this ref yet —" in out


def test_recall_with_no_matches_keeps_its_no_results_message(
    runtime_with_store: Any,
) -> None:
    rt = runtime_with_store
    focus = _embedded_memory(rt, "copper catalyses nitrate reduction")

    out = render_eye(rt.hub.live_store, f"me{focus}", "fisheye+1hop+recall")

    assert "no structural neighbours at 1 hop" in out.splitlines()
    assert "— nothing within the similarity floor —" in out
    assert "wider:" not in out
    assert "Next:" not in out


def test_recall_skips_linked_refs_in_both_directions(
    runtime_with_store: Any,
) -> None:
    """gr555999: a recall hit that already has a live link to or from the
    focus — whatever the rel — is a structural neighbour the ring rungs
    show, so the similarity rung skips it."""
    rt = runtime_with_store
    text = "copper catalyses nitrate reduction"
    a = _embedded_memory(rt, text)
    out_edge = _embedded_memory(rt, text)
    in_edge = _embedded_memory(rt, text)
    free = _embedded_memory(rt, text)
    store = rt.hub.live_store
    store.add_link(src_ref_id=a, dst_ref_id=out_edge, relation="related-to")
    store.add_link(src_ref_id=in_edge, dst_ref_id=a, relation="derived-from")

    out = render_eye(store, handle_registry.format_handle("memory", a), "+recall")
    recall = out.split("— recall")[1]
    assert f"me{free}" in recall
    assert f"me{out_edge}" not in recall
    assert f"me{in_edge}" not in recall
    # the ring rung still shows both linked neighbours, either direction
    assert f"related-to: me{out_edge}" in out
    assert f"derived-into: me{in_edge}" in out


def test_recall_excludes_linked_and_refills_the_cap(
    runtime_with_store: Any,
) -> None:
    """gr555999: linked neighbours drop out of the candidate set inside the
    query, so the 8 slots refill from the next-ranked unlinked refs."""
    rt = runtime_with_store
    text = "copper catalyses nitrate reduction"
    a = _embedded_memory(rt, text)
    linked = [_embedded_memory(rt, text) for _ in range(3)]
    free = [_embedded_memory(rt, text) for _ in range(9)]
    store = rt.hub.live_store
    for rid in linked:
        store.add_link(src_ref_id=a, dst_ref_id=rid, relation="related-to")

    out = render_eye(store, handle_registry.format_handle("memory", a), "+recall")
    recall = out.split("— recall")[1].split("Next:")[0]
    for rid in linked:
        assert f"me{rid}" not in recall
    shown = sum(1 for rid in free if f"me{rid} —" in recall)
    assert shown == 8, "the cap refills from next-ranked unlinked candidates"


def test_recall_hit_carries_a_promote_to_link_line(
    runtime_with_store: Any,
) -> None:
    """gr555999: each unlinked recall hit advertises a ready-to-run
    ``link(...)`` — ``related-to`` by default, with the relations skill
    named for a sharper rel."""
    rt = runtime_with_store
    text = "copper catalyses nitrate reduction"
    a = _embedded_memory(rt, text)
    b = _embedded_memory(rt, text)
    out = render_eye(
        rt.hub.live_store, handle_registry.format_handle("memory", a), "+recall"
    )
    call = f"{render_verb('link', 'memory', id=f'me{a}', target=f'memory:me{b}', rel='related-to')}"
    assert call in out
    assert "precis-relations" in out
    # the advertised call parses through the real command parser
    from precis.mcpd.calls import parse

    tool, path, params = parse(call)
    assert (tool, path) == ("create", "memory/link")
    assert params["id"] == f"me{a}"
    assert params["target"] == f"memory:me{b}"


# ── ring filters (RingFilter): kind + the SPACE: tag axis ────────────


def test_ring_filter_narrows_the_first_hop_by_kind(hub: Hub) -> None:
    """``fisheye-everywhere.md`` AC 1: ``ring={'kinds': 'memory'}`` drops
    every non-memory neighbour; no filter renders the full ring."""
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    note = store.insert_ref(kind="memory", slug=None, title="A note")
    paper = store.insert_ref(kind="paper", slug="wenzel16", title="XPS")
    for near in (note, paper):
        store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    h = handle_registry.format_handle("memory", focus.id)

    narrowed = render_eye(store, h, "fisheye+1hop", ring={"kinds": "memory"})
    assert f"related-to: me{note.id}" in narrowed
    assert f"pa{paper.id}" not in narrowed
    full = render_eye(store, h, "fisheye+1hop")
    assert "  related-to (2):" in full
    assert f"pa{paper.id} — XPS" in full


def test_space_axis_tracks_the_closed_vocab() -> None:
    """``SPACE_AXIS`` is derived from ``_CLOSED_VOCAB["SPACE"]`` so the web
    graph filter (``precis_web.graph_filters.parse_space_filter``) accepts
    every registered space — ``design-conventions`` included (gr516958)."""
    from precis.store.types import _CLOSED_VOCAB
    from precis.utils.eye_render import SPACE_AXIS
    from precis_web.graph_filters import parse_space_filter

    assert _CLOSED_VOCAB["SPACE"] == SPACE_AXIS
    assert parse_space_filter("design-conventions") == frozenset({"design-conventions"})
    assert parse_space_filter("SPACE:repo-dev") == frozenset({"repo-dev"})
    with pytest.raises(ValueError, match="unknown space"):
        parse_space_filter("bogus")


def test_ring_filter_narrows_by_the_space_tag_axis(hub: Hub) -> None:
    """``space=`` selects inside the closed SPACE: partition — a tagged
    neighbour survives, an untagged one drops, and the focus itself still
    renders (the filter narrows the ring, never the eye)."""
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    repo = store.insert_ref(kind="memory", slug=None, title="Repo note")
    other = store.insert_ref(kind="memory", slug=None, title="Research note")
    store.add_tag(repo.id, Tag.closed("SPACE", "repo-dev"), set_by="system")
    for near in (repo, other):
        store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    h = handle_registry.format_handle("memory", focus.id)

    out = render_eye(store, h, "fisheye+1hop", ring={"space": "repo-dev"})
    assert f"related-to: me{repo.id}" in out
    assert f"related-to: me{other.id}" not in out
    assert "Focus" in out


def test_ring_filter_reaches_the_second_hop(hub: Hub) -> None:
    """The counts at ``fisheye+2hop`` narrow the same way — both the
    first-hop neighbours a second hop walks out from and the far refs it
    counts."""
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    near = store.insert_ref(kind="memory", slug=None, title="Near")
    side = store.insert_ref(kind="paper", slug="side20", title="Side paper")
    deep_paper = store.insert_ref(kind="paper", slug="deep21", title="Deep paper")
    deep_mem = store.insert_ref(kind="memory", slug=None, title="Deep note")
    store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    store.add_link(src_ref_id=focus.id, dst_ref_id=side.id, relation="related-to")
    for far in (deep_paper, deep_mem):
        store.add_link(src_ref_id=near.id, dst_ref_id=far.id, relation="related-to")
    h = handle_registry.format_handle("memory", focus.id)

    full = render_eye(store, h, "fisheye+2hop")
    assert "1 paper via related-to" in full and "1 memory via related-to" in full
    narrowed = render_eye(store, h, "fisheye+2hop", ring={"kinds": "memory"})
    assert "1 memory via related-to" in narrowed
    assert "paper via" not in narrowed


def test_ring_filter_rejects_an_unknown_kind(hub: Hub) -> None:
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    with pytest.raises(ValueError, match="unknown ring kind"):
        render_eye(
            store,
            handle_registry.format_handle("memory", focus.id),
            "fisheye+1hop",
            ring={"kinds": "nosuchkind"},
        )


def test_ring_filter_parse_canonicalises_tag_spellings() -> None:
    """``tags`` entries fold the way storage does — open tags lowercase —
    so the filter set compares equal to what ``ref_tags_bulk`` reads."""
    from precis.utils.eye_render import RingFilter

    filt = RingFilter.parse({"tags": ["scratch-for:TD575121", "SPACE:scratch"]})
    assert filt is not None
    assert filt.tags == frozenset({"scratch-for:td575121", "SPACE:scratch"})
    assert RingFilter.parse({"tags": "scratch-for:td575121"}) == RingFilter(
        tags=frozenset({"scratch-for:td575121"})
    )


def test_ring_filter_narrows_the_first_hop_by_tag(hub: Hub) -> None:
    """gr605669: ``ring={'tags': ['scratch-for:td<T>']}`` keeps only the
    neighbours carrying every listed tag — the AND of ``search(tags=…)`` —
    so one task's scratch stays out of a sibling's ring."""
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    mine = store.insert_ref(kind="memory", slug=None, title="My task's probe")
    theirs = store.insert_ref(kind="memory", slug=None, title="Other task's probe")
    store.add_tag(mine.id, Tag.open("scratch-for:td575121"), set_by="system")
    store.add_tag(theirs.id, Tag.open("scratch-for:td606761"), set_by="system")
    for near in (mine, theirs):
        store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    h = handle_registry.format_handle("memory", focus.id)

    out = render_eye(store, h, "fisheye+1hop", ring={"tags": "scratch-for:td575121"})
    assert f"related-to: me{mine.id}" in out
    assert f"me{theirs.id}" not in out
    # the applied tag drops off the row's chips like the SPACE: one does
    row = next(ln for ln in out.splitlines() if f"me{mine.id}" in ln)
    assert "[scratch-for:td575121]" not in row
    unfiltered = render_eye(store, h, "fisheye+1hop")
    assert "[scratch-for:td575121]" in unfiltered


def test_ring_filter_tags_and_space_compose(hub: Hub) -> None:
    """The scratch partition composes both dimensions: ``space`` selects
    the bucket, ``tags`` the owner inside it — a right-owner neighbour in
    the wrong space still drops."""
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    mine = store.insert_ref(kind="memory", slug=None, title="My task's probe")
    theirs = store.insert_ref(kind="memory", slug=None, title="Sibling's probe")
    misplaced = store.insert_ref(kind="memory", slug=None, title="Mine, wrong space")
    for ref, owner, space in (
        (mine, "td575121", "scratch"),
        (theirs, "td606761", "scratch"),
        (misplaced, "td575121", "repo-dev"),
    ):
        store.add_tag(ref.id, Tag.closed("SPACE", space), set_by="system")
        store.add_tag(ref.id, Tag.open(f"scratch-for:{owner}"), set_by="system")
        store.add_link(src_ref_id=focus.id, dst_ref_id=ref.id, relation="related-to")
    h = handle_registry.format_handle("memory", focus.id)

    out = render_eye(
        store,
        h,
        "fisheye+1hop",
        ring={"space": "scratch", "tags": ["scratch-for:td575121"]},
    )
    assert f"related-to: me{mine.id}" in out
    assert f"me{theirs.id}" not in out
    assert f"me{misplaced.id}" not in out


def test_ring_filter_tags_reach_the_second_hop(hub: Hub) -> None:
    """``fisheye+2hop`` counts narrow on the same tag set — only far refs
    carrying the owner tag count (and the first hop the second walks out
    from narrows the same way, so the middle ref carries the tag too)."""
    store = hub.live_store
    focus = store.insert_ref(kind="memory", slug=None, title="Focus")
    near = store.insert_ref(kind="memory", slug=None, title="Near")
    far_mine = store.insert_ref(kind="memory", slug=None, title="Far mine")
    far_theirs = store.insert_ref(kind="memory", slug=None, title="Far theirs")
    store.add_link(src_ref_id=focus.id, dst_ref_id=near.id, relation="related-to")
    for far in (far_mine, far_theirs):
        store.add_link(src_ref_id=near.id, dst_ref_id=far.id, relation="related-to")
    for rid in (near.id, far_mine.id):
        store.add_tag(rid, Tag.open("scratch-for:td575121"), set_by="system")

    h = handle_registry.format_handle("memory", focus.id)
    full = render_eye(store, h, "fisheye+2hop")
    assert "2 memory via related-to" in full
    narrowed = render_eye(
        store, h, "fisheye+2hop", ring={"tags": "scratch-for:td575121"}
    )
    assert "1 memory via related-to" in narrowed


def test_recall_ring_tags_scope_hits_to_the_owner(
    runtime_with_store: Any,
) -> None:
    """gr605669's goal line: ``+recall`` inside one task's scratch — a
    hit must carry the owner tag, so a sibling task's scratch probe never
    surfaces."""
    rt = runtime_with_store
    text = "copper catalyses nitrate reduction"
    focus = _embedded_memory(rt, text)
    mine = _embedded_memory(rt, text)
    theirs = _embedded_memory(rt, text)
    store = rt.hub.live_store
    for rid, owner in ((mine, "td575121"), (theirs, "td606761")):
        store.add_tag(rid, Tag.closed("SPACE", "scratch"), set_by="system")
        store.add_tag(rid, Tag.open(f"scratch-for:{owner}"), set_by="system")

    out = render_eye(
        store,
        handle_registry.format_handle("memory", focus),
        "+recall",
        ring={"space": "scratch", "tags": ["scratch-for:td575121"]},
    )
    recall = out.split("— recall")[1]
    assert f"me{mine} —" in recall
    assert f"me{theirs}" not in recall


def test_roadmap_lists_serving_sub_quests_before_papers(hub: Hub) -> None:
    """``fisheye-everywhere.md`` in-scope 3 / AC 3: ``served-by`` mixes
    sub-quests with papers — the quests rank first so the per-label cap
    can't hide them behind hundreds of serving papers (qu202467)."""
    store = hub.live_store
    q = store.insert_ref(kind="quest", slug=None, title="The mesh quest")
    for i in range(9):
        p = store.insert_ref(kind="paper", slug=f"s{i}", title=f"Paper {i}")
        store.add_link(src_ref_id=p.id, dst_ref_id=q.id, relation="serves")
    sub1 = store.insert_ref(kind="quest", slug=None, title="Sub quest one")
    sub2 = store.insert_ref(kind="quest", slug=None, title="Sub quest two")
    store.add_link(src_ref_id=sub1.id, dst_ref_id=q.id, relation="serves")
    store.add_link(src_ref_id=sub2.id, dst_ref_id=q.id, relation="serves")

    out = render_eye(
        store, handle_registry.format_handle("quest", q.id), "fisheye+1hop"
    )
    assert "served-by (11):" in out
    block = out.split("served-by (11):", 1)[1]
    served = [ln.strip() for ln in block.splitlines() if ln.strip()]
    assert served[0].startswith(f"qu{sub1.id}")
    assert served[1].startswith(f"qu{sub2.id}")
    assert served[2].startswith("pa")
    assert "… +3 more" in out  # 11 servers, 8 rows


def test_quest_eye_opens_with_the_gist_not_the_logbook(hub: Hub) -> None:
    """``fisheye-everywhere.md`` in-scope 4 / AC 3: a quest's eye body is
    the one-chunk gist — striving statement (all title lines) + rubric —
    and the ``quest_log`` chunks stay at ``view='logbook'``."""
    store = hub.live_store
    q = store.insert_ref(
        kind="quest",
        slug=None,
        title="Catalyse NO to NH3\nselectivity above 90% at ambient",
        meta={
            "rubric_objectives": [
                {"key": "log_tof", "sense": "max"},
                {"key": "P_side", "sense": "max", "optional": True},
            ],
            "demand": {"log_tof": {"value": 2.0}},
        },
    )
    from precis.quest.logbook import append_entry

    append_entry(
        store, q.id, text="Tried Fe-N4 sites", entry_type="hypothesis", by="agent"
    )

    out = render_eye(
        store, handle_registry.format_handle("quest", q.id), "fisheye+1hop"
    )
    assert "selectivity above 90% at ambient" in out
    assert "rubric: log_tof max · P_side max (optional)" in out
    assert "demand: log_tof=2.0" in out
    assert "Tried Fe-N4 sites" not in out


# ── skill eyes: file-backed, verbatim + the wikilink ring ─────────────


def test_skill_eye_toc_is_a_one_line_bookmark() -> None:
    out = render_eye(None, "sk:precis-citation-help", "kwd")
    assert out.startswith("· ")
    assert "sk:precis-citation-help" in out
    assert "\n" not in out


def test_skill_eye_verbatim_renders_the_skill_body() -> None:
    out = render_eye(None, "sk:precis-citation-help", "verbatim")
    assert "sk:precis-citation-help" in out
    assert "[skill]" in out
    # the skill's own markdown body shows up verbatim, not just a bookmark
    assert "citation" in out.lower()
    assert len(out.splitlines()) > 1


def test_skill_eye_unknown_slug_raises() -> None:
    with pytest.raises(ValueError):
        render_eye(None, "sk:no-such-skill-slug", "verbatim")


def test_skill_eye_1hop_lists_wikilink_neighbours_both_directions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr572706: fisheye+1hop derives the ring from [[slug]] wikilinks —
    outbound (see-also) and inbound (see-also-by)."""
    _install_corpus(
        monkeypatch,
        {
            "a": _md(body="see [[b]] and [[c]]"),
            "b": _md(body="body"),
            "c": _md(body="see [[a]] too"),
        },
    )
    out = render_eye(None, "sk:a", "fisheye+1hop")
    assert "— linked (1 hop) —" in out
    assert "see-also (2):" in out
    assert "sk:b" in out and "sk:c" in out
    assert "see-also-by: sk:c" in out  # c links back to a


def test_skill_eye_fisheye_rung_has_no_ring(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_corpus(monkeypatch, {"a": _md(body="see [[b]]"), "b": _md(body="b")})
    out = render_eye(None, "sk:a", "fisheye")
    assert "— linked (1 hop) —" not in out


def test_skill_eye_1hop_empty_ring_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_corpus(monkeypatch, {"a": _md(body="no links")})
    out = render_eye(None, "sk:a", "fisheye+1hop")
    assert "no linked skills" in out


def test_skill_eye_1hop_expand_lists_one_group_uncapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = {"hub": _md(body="hub body")}
    files.update({f"leaf{i}": _md(body="see [[hub]]") for i in range(10)})
    _install_corpus(monkeypatch, files)
    capped = render_eye(None, "sk:hub", "fisheye+1hop")
    assert "… +2 more" in capped
    out = render_eye(None, "sk:hub", "fisheye+1hop", q="see-also-by")
    assert "— linked (1 hop) · see-also-by (10) —" in out
    assert "sk:leaf9" in out


def test_skill_eye_1hop_expand_unknown_label_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_corpus(monkeypatch, {"a": _md(body="see [[b]]"), "b": _md(body="b")})
    with pytest.raises(ValueError, match="no first-hop group"):
        render_eye(None, "sk:a", "fisheye+1hop", q="see-also-by")


def test_skill_eye_2hop_counts_neighbour_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_corpus(
        monkeypatch,
        {
            "a": _md(body="see [[b]]"),
            "b": _md(body="see [[c]]"),
            "c": _md(body="body"),
        },
    )
    out = render_eye(None, "sk:a", "fisheye+2hop")
    assert "— second hop (1 neighbours out" in out
    assert "1 skill via see-also" in out  # b's outbound {c}
    assert "sk:c" not in out  # counts, not rows


def test_skill_eye_2hop_expand_lists_one_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_corpus(
        monkeypatch,
        {
            "a": _md(body="see [[b]]"),
            "b": _md(body="see [[c]]"),
            "c": _md(body="body"),
        },
    )
    out = render_eye(None, "sk:a", "fisheye+2hop", q="skill:see-also")
    assert "— second hop: 1 skill via see-also —" in out
    assert "sk:c" in out


def test_skill_eye_ring_narrows_on_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_corpus(monkeypatch, {"a": _md(body="see [[b]]"), "b": _md(body="b")})
    out = render_eye(None, "sk:a", "fisheye+1hop", ring={"kinds": "memory"})
    assert "no linked skills" in out
    out = render_eye(None, "sk:a", "fisheye+1hop", ring={"kinds": "skill"})
    assert "sk:b" in out


def test_skill_eye_unknown_slug_degrades_not_crashes_in_working_set(hub: Hub) -> None:
    ws = WorkingSet()
    ws.focus("sk:no-such-skill-slug", "verbatim")
    out = render_working_set(hub.live_store, ws)
    assert "unrenderable" in out  # marker, not an exception


def test_memory_eye_names_open_memory_gripes_under_review(hub: Hub) -> None:
    """gr657257: an open gripe raising a concern about the memory shows on
    its fisheye; a closed one and a context-only link do not."""
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="Export format note")
    open_g = insert_gripe(store, "me1: still says CSV")
    closed_g = insert_gripe(store, "old complaint, fixed", status="done")
    cited_g = insert_gripe(store, "cites the memory as context")
    for g in (open_g, closed_g):
        store.add_link(
            src_ref_id=g.id, dst_ref_id=mem.id, relation="raises-concern-about"
        )
    store.add_link(src_ref_id=cited_g.id, dst_ref_id=mem.id, relation="related-to")

    out = render_eye(store, handle_registry.format_handle("memory", mem.id), "fisheye")

    line = next(ln for ln in out.splitlines() if ln.startswith("under review:"))
    assert f"gr{open_g.id} me1: still says CSV" in line
    assert f"gr{closed_g.id}" not in line and f"gr{cited_g.id}" not in line


def test_memory_eye_parked_gripe_is_not_under_review(hub: Hub) -> None:
    """A parked gripe waits on its wake condition — the gardener's
    ``griped`` detector excludes it, so the fisheye must not claim the
    complaint is queued (gr657257 review)."""
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="Format note")
    parked_g = insert_gripe(store, "snoozed complaint", status="parked")
    store.add_link(
        src_ref_id=parked_g.id, dst_ref_id=mem.id, relation="raises-concern-about"
    )
    out = render_eye(store, handle_registry.format_handle("memory", mem.id), "fisheye")
    assert "under review:" not in out


def test_memory_eye_without_gripes_has_no_review_line(hub: Hub) -> None:
    store = hub.live_store
    mem = store.insert_ref(kind="memory", slug=None, title="Quiet note")
    out = render_eye(store, handle_registry.format_handle("memory", mem.id), "fisheye")
    assert "under review:" not in out

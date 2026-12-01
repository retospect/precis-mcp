"""``DREAM:speculative`` fencing in default search.

Inspirations (tagged ``DREAM:speculative``) must stay out of
authoritative results and surface only on explicit ask
(docs/backlog/dreaming.md §Inspire — fencing). Consolidated dream
memories carry no such tag and stay visible. Covered across all three
block-search paths plus the pure fence-decision helper.
"""

from __future__ import annotations

import pytest

from precis.dispatch import Hub
from precis.embedder import MockEmbedder
from precis.handlers.memory import MemoryHandler
from precis.store import ChunkInsert, Store
from precis.store._chunks_ops import ChunkStore
from precis.store._tag_filter import (
    SPECULATIVE_TAG,
    is_speculative_tag,
    speculative_fence,
)
from precis.store.types import Tag

_EMB = MockEmbedder(dim=1024)


def _memory(store: Store, text: str, *, speculative: bool) -> int:
    ref = store.insert_ref(kind="memory", slug=None, title=text[:20])
    store.chunks.insert_chunks(
        ref.id, [ChunkInsert(ord=0, text=text, embedding=_EMB.embed_one(text))]
    )
    if speculative:
        store.add_tag(ref.id, Tag.closed("DREAM", "speculative"))
    return ref.id


# ── pure helper ─────────────────────────────────────────────────────


def test_is_speculative_tag() -> None:
    assert is_speculative_tag("DREAM:speculative")
    assert is_speculative_tag("  DREAM:speculative  ")
    assert not is_speculative_tag("DREAM:consolidated")
    assert not is_speculative_tag("topic:quantum")


def test_speculative_fence_is_parameterless_not_exists() -> None:
    frag = speculative_fence("r")
    assert "%s" not in frag  # no binds → safe under double-splice
    assert frag.startswith("NOT EXISTS")
    assert "r.ref_id" in frag


def test_fence_decision() -> None:
    decide = ChunkStore._fence_speculative
    assert decide(None, False) is True
    assert decide(["topic:x"], False) is True
    assert decide(None, True) is False  # forced include
    assert decide([SPECULATIVE_TAG], False) is False  # explicit opt-in


# ── lexical ─────────────────────────────────────────────────────────


def test_lexical_fences_speculative_by_default(store: Store) -> None:
    plain = _memory(store, "quantum annealing notes", speculative=False)
    spec = _memory(store, "quantum annealing inspiration", speculative=True)
    ids = {ref.id for _b, ref, _s in store.chunks.search_chunks_lexical(q="quantum")}
    assert plain in ids
    assert spec not in ids


def test_lexical_shows_speculative_on_explicit_tag(store: Store) -> None:
    spec = _memory(store, "quantum annealing inspiration", speculative=True)
    _memory(store, "quantum annealing notes", speculative=False)
    ids = {
        ref.id
        for _b, ref, _s in store.chunks.search_chunks_lexical(
            q="quantum", tags=[SPECULATIVE_TAG]
        )
    }
    assert ids == {spec}


def test_lexical_include_flag_shows_both(store: Store) -> None:
    plain = _memory(store, "quantum annealing notes", speculative=False)
    spec = _memory(store, "quantum annealing inspiration", speculative=True)
    ids = {
        ref.id
        for _b, ref, _s in store.chunks.search_chunks_lexical(
            q="quantum", include_speculative=True
        )
    }
    assert {plain, spec} <= ids


# ── semantic ────────────────────────────────────────────────────────


def test_semantic_fences_speculative_by_default(store: Store) -> None:
    plain = _memory(store, "quantum annealing notes", speculative=False)
    spec = _memory(store, "quantum annealing inspiration", speculative=True)
    qv = _EMB.embed_one("quantum annealing")
    ids = {
        ref.id
        for _b, ref, _s in store.chunks.search_chunks_semantic(
            query_vec=qv, max_distance=None
        )
    }
    assert plain in ids
    assert spec not in ids


def test_semantic_include_flag_shows_speculative(store: Store) -> None:
    spec = _memory(store, "quantum annealing inspiration", speculative=True)
    qv = _EMB.embed_one("quantum annealing inspiration")
    ids = {
        ref.id
        for _b, ref, _s in store.chunks.search_chunks_semantic(
            query_vec=qv, max_distance=None, include_speculative=True
        )
    }
    assert spec in ids


# ── fused (double-spliced WHERE — the param-safety case) ────────────


def test_fused_fences_speculative_by_default(store: Store) -> None:
    plain = _memory(store, "quantum annealing notes", speculative=False)
    spec = _memory(store, "quantum annealing inspiration", speculative=True)
    qv = _EMB.embed_one("quantum annealing")
    ids = {
        ref.id
        for _b, ref, _s in store.chunks.search_chunks_fused(q="quantum", query_vec=qv)
    }
    assert plain in ids
    assert spec not in ids


def test_fused_include_flag_shows_both(store: Store) -> None:
    plain = _memory(store, "quantum annealing notes", speculative=False)
    spec = _memory(store, "quantum annealing inspiration", speculative=True)
    qv = _EMB.embed_one("quantum annealing")
    ids = {
        ref.id
        for _b, ref, _s in store.chunks.search_chunks_fused(
            q="quantum", query_vec=qv, include_speculative=True
        )
    }
    assert {plain, spec} <= ids


# ── count mirror + the search-surface door (gr826274) ─────────────


def test_count_chunks_lexical_fences_speculative(store: Store) -> None:
    # gr826274: the lexical count mirrors search_chunks_lexical's
    # fences — a speculative chunk counting toward the "N of K" total
    # while the fence hides it from results is the same over-claim
    # gr311338 removed from the verbatim count.
    _memory(store, "quantum annealing notes", speculative=False)
    _memory(store, "quantum annealing inspiration", speculative=True)
    assert store.chunks.count_chunks_lexical(q="quantum", kind="memory") == 1
    assert (
        store.chunks.count_chunks_lexical(
            q="quantum", kind="memory", include_speculative=True
        )
        == 2
    )


def test_search_names_the_speculative_door(hub: Hub) -> None:
    """gr826274: a memory search that misses only because the
    ``DREAM:speculative`` fence hid live refs names the door instead of
    answering a bare "no memory entries match" — the retired-handle
    sweep's silent-skip failure mode."""
    handler = MemoryHandler(hub=hub)
    handler.put(
        text="the retired handle me999999 still matters here",
        tags=["DREAM:speculative"],
    )
    r = handler.search(q="me999999", mode="lexical", include_speculative=False)
    assert "no memory entries match" in r.body
    assert "speculative" in r.body
    assert "include_speculative" in r.body

    # The door the banner names actually opens it.
    lifted = handler.search(q="me999999", mode="lexical", include_speculative=True)
    assert "no memory entries match" not in lifted.body
    assert "hidden" not in lifted.body


def test_search_verbatim_names_the_door(hub: Hub) -> None:
    """The verbatim leg's fenced-hidden hits get the same banner."""
    handler = MemoryHandler(hub=hub)
    handler.put(
        text="literal substring me999997 inside",
        tags=["DREAM:speculative"],
    )
    r = handler.search(q="me999997", mode="verbatim", include_speculative=False)
    assert "no memory entries match" in r.body
    assert "include_speculative" in r.body
    lifted = handler.search(q="me999997", mode="verbatim", include_speculative=True)
    assert "no memory entries match" not in lifted.body


def test_literal_banner_counts_text_and_skips_derived_keywords(hub: Hub) -> None:
    store = hub.live_store
    handler = MemoryHandler(hub=hub)
    keyword_only = _memory(store, "A dream about annealing", speculative=True)
    literal = _memory(store, "Embedded handle prefixme999996", speculative=True)
    with store.tx() as conn:
        conn.execute(
            "UPDATE chunks SET keywords = %s WHERE ref_id = %s",
            (["me999996"], keyword_only),
        )

    fenced = handler.search(q="me999996", mode="literal", include_speculative=False)
    assert "1 speculative entry hidden" in fenced.body
    lifted = handler.search(q="me999996", mode="literal", include_speculative=True)
    assert set(lifted.result_ids or ()) == {literal}
    verbatim = handler.search(q="me999996", mode="verbatim", include_speculative=True)
    assert set(verbatim.result_ids or ()) == {keyword_only, literal}


def test_search_hidden_banner_on_partial_results(hub: Hub) -> None:
    """A page that found some refs still reports the fenced ones —
    the sweep's "found 3 of 4" trust gap."""
    handler = MemoryHandler(hub=hub)
    handler.put(text="me999998 reference in an authoritative note")
    handler.put(
        text="me999998 reference in a dream note",
        tags=["DREAM:speculative"],
    )
    r = handler.search(q="reference", mode="lexical")
    assert "no memory entries match" not in r.body
    assert "1 speculative entry hidden" in r.body
    assert "include_speculative" in r.body


@pytest.mark.parametrize("view", [None, "index"])
@pytest.mark.parametrize("mode", ["lexical", "verbatim", "literal"])
def test_exact_paper_handle_search_includes_speculative_body_mentions(
    hub: Hub, view: str | None, mode: str
) -> None:
    store = hub.live_store
    paper = store.insert_ref(kind="paper", slug="old-paper", title="Old paper")
    store.retire_ref(paper.id)
    handle = f"pa{paper.id}"
    plain = _memory(store, f"Source in old notes: [{handle}]", speculative=False)
    spec = _memory(
        store,
        f"Source in dream prose: [{handle}], URL /paper/{handle}",
        speculative=True,
    )
    handler = MemoryHandler(hub=hub)

    result = handler.search(q=handle, mode=mode, view=view, scope="body")
    assert set(result.result_ids or ()) == {plain, spec}

    fenced = handler.search(
        q=handle, mode=mode, view=view, scope="body", include_speculative=False
    )
    assert set(fenced.result_ids or ()) == {plain}

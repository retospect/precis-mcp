"""Resolve superseded IDs and numeric references in stored paper records."""

from __future__ import annotations

import pytest

from precis.dispatch import Hub
from precis.errors import NotFound
from precis.store import Store
from precis.utils.slug_ref import resolve_live_slug_ref


def _seed_paper(store: Store, slug: str) -> int:
    return store.insert_ref(
        kind="paper", slug=slug, title=f"Test paper {slug}", provider="manual", meta={}
    ).id


def _merge(store: Store, loser: int, survivor: int) -> None:
    """Mirror ``ingest/dedup.merge_duplicate``'s tombstone: pointer + delete."""
    store.stamp_ref_meta(loser, {"superseded_by": survivor, "dedup": "test"})
    store.retire_ref(loser)


# ── B: follow_supersede + resolve_handle redirect ──────────────────────


def test_follow_supersede_returns_survivor(store: Store) -> None:
    survivor = _seed_paper(store, "survivor2020")
    loser = _seed_paper(store, "loser2020")
    _merge(store, loser, survivor)
    assert store.follow_supersede(loser) == survivor
    # A live ref is not a tombstone → None (nothing to follow).
    assert store.follow_supersede(survivor) is None


def test_resolve_handle_redirects_merged(store: Store) -> None:
    survivor = _seed_paper(store, "survivor2021")
    loser = _seed_paper(store, "loser2021")
    _merge(store, loser, survivor)
    resolved = store.resolve_handle(f"pa{loser}")
    assert resolved is not None
    assert resolved.ref_id == survivor
    assert resolved.redirected_from == f"pa{loser}"
    # The live survivor's own handle resolves with no redirect marker.
    live = store.resolve_handle(f"pa{survivor}")
    assert live is not None and live.redirected_from is None


def test_resolve_handle_chain(store: Store) -> None:
    """A→B→C supersede chain resolves to the final live survivor."""
    final = _seed_paper(store, "final2022")
    mid = _seed_paper(store, "mid2022")
    first = _seed_paper(store, "first2022")
    _merge(store, mid, final)
    _merge(store, first, mid)
    resolved = store.resolve_handle(f"pa{first}")
    assert resolved is not None and resolved.ref_id == final


def test_no_survivor_for_a_retired_reference(store: Store) -> None:
    """A soft-deleted ref with *no* ``superseded_by`` still hard-fails."""
    dead = _seed_paper(store, "dead2025")
    store.retire_ref(dead)
    assert store.follow_supersede(dead) is None


# ── A1: bare-numeric ref_id fallback + admonish hint ───────────────────


def test_bare_numeric_resolves_paper(store: Store) -> None:
    ref_id = _seed_paper(store, "abazari2024design")
    # A bare number (prefix stripped) resolves to the ref_id it must be.
    ref = resolve_live_slug_ref(store, kind="paper", id=str(ref_id))
    assert ref.id == ref_id


def test_bare_numeric_emits_admonish_hint(store: Store, hub: Hub) -> None:
    ref_id = _seed_paper(store, "miller2023window")
    with hub.request_scope():
        resolve_live_slug_ref(store, kind="paper", id=str(ref_id))
        hints = hub.hints.collect()
    assert any(h.level == "warn" and "not a citation" in h.text for h in hints)


def test_bare_numeric_unknown_id_still_not_found(store: Store) -> None:
    with pytest.raises(NotFound):
        resolve_live_slug_ref(store, kind="paper", id="99999999")

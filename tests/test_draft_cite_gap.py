"""The classifier cite-gap audit (gr690331): covers declaration +
derivation, the ``view='cite-gap'`` gap list, the ``cite_gap_dismiss``
door, section suggestions, and the ``cite_gap`` worker pass.

Spec (Reto, voice 2026-11-19 — build on the current FLAT classifier):

1. ``meta.covers`` declares the classifier categories a draft (and each
   section) covers; absent → derived from the categories of the papers it
   already cites (≥20% of them, ≥2 papers) plus its own ``topic:`` tags.
2. ``view='cite-gap'`` lists ``topic:<covered>`` papers the draft does
   not cite, ranked classifier-confidence × recency × corpus support,
   with the strongest-covered section suggested per paper.
3. The ``cite_gap`` pass restamps ``meta.cite_gap`` counts per draft and
   leaves a one-line note when new candidates appear — no events.
4. ``args={'cite_gap_dismiss': 'pa<N>', 'reason': …}`` writes an
   ``off-topic-for`` disposition edge so a rejected paper stops appearing.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.draft import DraftHandler
from precis.store import Ref, Store
from precis.store._draft_ops import DraftChunk
from precis.store._secret_scope import viewing_as_authenticated_user
from precis.store.types import Tag
from precis.taproot.canon import CanonicalClaim
from precis.taproot.hub import attach_evidence, mint_hub
from tests.workers._helpers import seed_chunk, seed_ref


@pytest.fixture
def draft(hub: Hub) -> DraftHandler:
    return DraftHandler(hub=hub)


def _proj(store: Store) -> int:
    return store.insert_ref(kind="todo", slug=None, title="Proj").id


def _new_draft(
    store: Store, draft: DraftHandler, slug: str, title: str = "Dossier"
) -> Ref:
    proj = _proj(store)
    draft.put(id=slug, title=title, project=proj)
    ref = store.get_ref(kind="draft", id=slug)
    assert ref is not None
    return ref


def _add(
    store: Store,
    draft: DraftHandler,
    slug: str,
    text: str,
    *,
    kind: str = "paragraph",
    after: str | None = None,
    into: str | None = None,
) -> DraftChunk:
    """Append a chunk; returns the new DraftChunk."""
    if after is None and into is None:
        tail = store.drafts.reading_order(_ref_id(store, slug))[-1]
        after = tail.dc
    at = {"into": into} if into is not None else {"after": after}
    draft.put(id=slug, chunk_kind=kind, text=text, at=at)
    return store.drafts.reading_order(_ref_id(store, slug))[-1]


def _ref_id(store: Store, slug: str) -> int:
    ref = store.get_ref(kind="draft", id=slug)
    assert ref is not None
    return ref.id


def _tag_paper(
    store: Store, ref_id: int, *slugs: str, conf: dict[str, float] | None = None
) -> None:
    for s in slugs:
        store.add_tag(ref_id, Tag.open(f"topic:{s}"), set_by="agent")
    if conf is not None:
        store.update_ref(ref_id, meta_patch={"classify_topics": conf})


def _year(store: Store, ref_id: int, year: int) -> None:
    with store.pool.connection() as conn:
        conn.execute("UPDATE refs SET year = %s WHERE ref_id = %s", (year, ref_id))
        conn.commit()


def _gap_body(draft: DraftHandler, slug: str) -> str:
    return draft.get(id=slug, view="cite-gap").body


def _row_for(body: str, handle: str) -> str | None:
    """The pending-table row (TOON, tab-separated) for a ``pa<N>``/``pt<N>``
    handle, or ``None``."""
    for line in body.splitlines():
        if line.split("\t", 1)[0] == handle:
            return line
    return None


def _handles(body: str) -> list[str]:
    """The ``pa<N>``/``pt<N>`` cells of the pending table, in order."""
    import re

    return [
        line.split("\t", 1)[0]
        for line in body.splitlines()
        if re.match(r"p[at]\d+\t", line)
    ]


def _meta_cite_gap(store: Store, slug: str) -> dict[str, object]:
    ref = store.get_ref(kind="draft", id=slug)
    assert ref is not None
    return (ref.meta or {}).get("cite_gap") or {}


# ---------------------------------------------------------------------------
# covers — declared vs derived
# ---------------------------------------------------------------------------


class TestCovers:
    def test_declared_covers_list_uncited_tagged_paper(
        self, store: Store, draft: DraftHandler
    ) -> None:
        ref = _new_draft(store, draft, "gap-declared")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr"]})
        p = seed_ref(store, title="NOx paper")
        _tag_paper(store, p, "noxrr")

        body = _gap_body(draft, "gap-declared")
        assert "declared in meta.covers" in body
        assert _row_for(body, f"pa{p}") is not None

    def test_derived_covers_from_cited_papers(
        self, store: Store, draft: DraftHandler
    ) -> None:
        ref = _new_draft(store, draft, "gap-derived")
        # Two cited papers share topic:mof → mof is covered (≥2, ≥20%).
        a = seed_ref(store, title="Cited MOF A")
        b = seed_ref(store, title="Cited MOF B")
        _tag_paper(store, a, "mof")
        _tag_paper(store, b, "mof")
        _add(store, draft, "gap-derived", f"See [pa{a}] and [pa{b}].")
        gap = seed_ref(store, title="Uncited MOF C")
        _tag_paper(store, gap, "mof")

        body = _gap_body(draft, "gap-derived")
        assert "derived from" in body
        assert _row_for(body, f"pa{gap}") is not None
        # The cited ones are not gap rows.
        assert _row_for(body, f"pa{a}") is None and _row_for(body, f"pa{b}") is None

    def test_single_cited_paper_does_not_derive_coverage(
        self, store: Store, draft: DraftHandler
    ) -> None:
        _new_draft(store, draft, "gap-thin")
        a = seed_ref(store, title="Only cited MOF")
        _tag_paper(store, a, "mof")
        _add(store, draft, "gap-thin", f"See [pa{a}].")
        gap = seed_ref(store, title="Uncited MOF")
        _tag_paper(store, gap, "mof")

        body = _gap_body(draft, "gap-thin")
        assert "no coverage" in body
        assert _row_for(body, f"pa{gap}") is None

    def test_own_topic_tag_contributes_coverage(
        self, store: Store, draft: DraftHandler
    ) -> None:
        ref = _new_draft(store, draft, "gap-tagged")
        store.add_tag(ref.id, Tag.open("topic:noxrr"), set_by="agent")
        p = seed_ref(store, title="NOx paper")
        _tag_paper(store, p, "noxrr")

        body = _gap_body(draft, "gap-tagged")
        assert _row_for(body, f"pa{p}") is not None

    def test_uncovered_topic_not_listed(
        self, store: Store, draft: DraftHandler
    ) -> None:
        ref = _new_draft(store, draft, "gap-scope")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr"]})
        _tag_paper(store, seed_ref(store, title="NOx"), "noxrr")
        other = seed_ref(store, title="Healthspan")
        _tag_paper(store, other, "healthspan")

        body = _gap_body(draft, "gap-scope")
        assert _row_for(body, f"pa{other}") is None

    def test_no_coverage_no_rows(self, store: Store, draft: DraftHandler) -> None:
        _new_draft(store, draft, "gap-none")
        _tag_paper(store, seed_ref(store, title="NOx"), "noxrr")
        body = _gap_body(draft, "gap-none")
        assert "no coverage" in body
        assert not _handles(body)


# ---------------------------------------------------------------------------
# citation mining — what counts as "cited"
# ---------------------------------------------------------------------------


class TestCited:
    def test_finding_hubs_supply_section_coverage(
        self, store: Store, draft: DraftHandler
    ) -> None:
        _new_draft(store, draft, "gap-hubs")
        section = _add(store, draft, "gap-hubs", "Catalysis", kind="heading")
        hubs = []
        for index in range(2):
            paper = store.insert_ref(
                kind="paper", slug=f"gap-source-{index}", title=f"NOx paper {index}"
            )
            _tag_paper(store, paper.id, "noxrr")
            hub = mint_hub(
                store,
                CanonicalClaim(sentence=f"Pathway {index} reduces NOx.", scope={}),
            )
            attach_evidence(
                store, hub_ref_id=hub, paper_ref_id=paper.id, role="corroborates"
            )
            hubs.append(hub)
        _add(
            store,
            draft,
            "gap-hubs",
            f"See [fi{hubs[0]}] and [fi{hubs[1]}].",
            into=section.dc,
        )
        pending = seed_ref(store, title="Uncited paper")
        _tag_paper(store, pending, "noxrr")

        body = _gap_body(draft, "gap-hubs")
        assert "derived from 2 cited papers" in body
        assert _handles(body) == [f"pa{pending}"]
        assert section.dc in (_row_for(body, f"pa{pending}") or "")

    def test_pc_chunk_cite_closes_the_gap(
        self, store: Store, draft: DraftHandler
    ) -> None:
        ref = _new_draft(store, draft, "gap-pc")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr"]})
        p = seed_ref(store, title="Cited via chunk")
        chunk_id = seed_chunk(store, ref_id=p, text="a passage")
        _tag_paper(store, p, "noxrr")
        _add(store, draft, "gap-pc", f"Grounded [pc{chunk_id}].")

        body = _gap_body(draft, "gap-pc")
        assert _row_for(body, f"pa{p}") is None

    def test_pin_suffix_counts_as_cited(
        self, store: Store, draft: DraftHandler
    ) -> None:
        ref = _new_draft(store, draft, "gap-pin")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr"]})
        fi = seed_ref(store, title="claim", kind="finding")
        p = seed_ref(store, title="Pinned evidence")
        _tag_paper(store, p, "noxrr")
        _add(store, draft, "gap-pin", f"Claim [fi{fi}>pa{p}].")

        body = _gap_body(draft, "gap-pin")
        assert _row_for(body, f"pa{p}") is None


# ---------------------------------------------------------------------------
# ranking — confidence × recency × corpus support
# ---------------------------------------------------------------------------


class TestRanking:
    def test_confidence_breaks_ties(self, store: Store, draft: DraftHandler) -> None:
        ref = _new_draft(store, draft, "gap-rank")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr"]})
        low = seed_ref(store, title="Low conf")
        high = seed_ref(store, title="High conf")
        _tag_paper(store, low, "noxrr", conf={"noxrr": 0.2})
        _tag_paper(store, high, "noxrr", conf={"noxrr": 0.9})

        rows = _handles(_gap_body(draft, "gap-rank"))
        assert rows == [f"pa{high}", f"pa{low}"]

    def test_recency_and_support_in_score(
        self, store: Store, draft: DraftHandler
    ) -> None:
        ref = _new_draft(store, draft, "gap-rank2")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr", "mof"]})
        this_year = datetime.now(UTC).year
        # mof: one fresh + one old paper → corpus support 2, and the old
        # paper isolates the recency factor. noxrr: one fresh paper →
        # support 1. All legacy confidence 1.0.
        old = seed_ref(store, title="Old MOF")
        _tag_paper(store, old, "mof")
        _year(store, old, 2001)
        fresh_nox = seed_ref(store, title="Fresh NOx")
        _tag_paper(store, fresh_nox, "noxrr")
        _year(store, fresh_nox, this_year)
        fresh_mof = seed_ref(store, title="Fresh MOF")
        _tag_paper(store, fresh_mof, "mof")
        _year(store, fresh_mof, this_year)

        rows = _handles(_gap_body(draft, "gap-rank2"))
        # fresh_mof (recency r × support 2) > fresh_nox (r × 1)
        # > old (0.05 floor × 2).
        assert rows == [f"pa{fresh_mof}", f"pa{fresh_nox}", f"pa{old}"]


# ---------------------------------------------------------------------------
# sections — covers on a heading + suggestion
# ---------------------------------------------------------------------------


class TestSections:
    def test_section_covers_edit_and_suggestion(
        self, store: Store, draft: DraftHandler
    ) -> None:
        _new_draft(store, draft, "gap-sect")
        order = store.drafts.reading_order(_ref_id(store, "gap-sect"))
        title_dc = order[0].dc
        draft.put(
            id="gap-sect",
            chunk_kind="heading",
            text="Catalysis",
            at={"after": title_dc},
        )
        catalysis = store.drafts.reading_order(_ref_id(store, "gap-sect"))[1]
        draft.put(
            id="gap-sect",
            chunk_kind="heading",
            text="Clinical",
            at={"after": catalysis.dc},
        )
        clinical = store.drafts.reading_order(_ref_id(store, "gap-sect"))[2]

        ref_id = _ref_id(store, "gap-sect")
        store.update_ref(ref_id, meta_patch={"covers": ["noxrr", "healthspan"]})
        # Declare the per-section split.
        r = draft.edit(id=catalysis.dc, covers=["noxrr"])
        assert "set covers" in r.body
        p = seed_ref(store, title="NOx paper")
        _tag_paper(store, p, "noxrr")
        q = seed_ref(store, title="Health paper")
        _tag_paper(store, q, "healthspan")

        body = _gap_body(draft, "gap-sect")
        pa_line = _row_for(body, f"pa{p}") or ""
        assert catalysis.dc in pa_line
        q_line = _row_for(body, f"pa{q}") or ""
        # Clinical has no covers → no suggestion for the health paper.
        assert clinical.dc not in q_line

    def test_covers_rejects_non_heading_and_unknown_slug(
        self, store: Store, draft: DraftHandler
    ) -> None:
        _new_draft(store, draft, "gap-sect-err")
        para = _add(store, draft, "gap-sect-err", "text")
        with pytest.raises(BadInput):
            draft.edit(id=para.dc, covers=["noxrr"])
        order = store.drafts.reading_order(_ref_id(store, "gap-sect-err"))
        title_dc = order[0].dc
        draft.put(
            id="gap-sect-err", chunk_kind="heading", text="S", at={"after": title_dc}
        )
        sect = store.drafts.reading_order(_ref_id(store, "gap-sect-err"))[1]
        with pytest.raises(BadInput):
            draft.edit(id=sect.dc, covers=["not-a-topic"])


# ---------------------------------------------------------------------------
# the dismiss door
# ---------------------------------------------------------------------------


class TestDismiss:
    def test_dismiss_writes_off_topic_for_and_hides(
        self, store: Store, draft: DraftHandler
    ) -> None:
        ref = _new_draft(store, draft, "gap-dismiss")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr"]})
        p = seed_ref(store, title="NOx paper")
        _tag_paper(store, p, "noxrr")

        r = draft.put(
            id="gap-dismiss",
            args={"cite_gap_dismiss": f"pa{p}", "reason": "out of scope"},
        )
        assert "dismissed" in r.body and "off-topic-for" in r.body

        body = _gap_body(draft, "gap-dismiss")
        assert _row_for(body, f"pa{p}") is None
        assert "dismissed: 1" in body

        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT relation, meta FROM links "
                "WHERE src_ref_id = %s AND dst_ref_id = %s",
                (p, ref.id),
            ).fetchone()
        assert row is not None
        assert row[0] == "off-topic-for"
        assert row[1]["reason"] == "out of scope"

    def test_dismiss_bad_token_and_conflicts(
        self, store: Store, draft: DraftHandler
    ) -> None:
        _new_draft(store, draft, "gap-dismiss-err")
        with pytest.raises(BadInput):
            draft.put(id="gap-dismiss-err", args={"cite_gap_dismiss": "bogus"})
        with pytest.raises(BadInput):
            draft.put(
                id="gap-dismiss-err",
                text="nope",
                args={"cite_gap_dismiss": "pa1"},
            )
        with pytest.raises(BadInput):
            draft.put(id="gap-dismiss-err", args={"bogus_key": "pa1"})

    def test_dismiss_unknown_paper(self, store: Store, draft: DraftHandler) -> None:
        _new_draft(store, draft, "gap-dismiss-miss")
        from precis.errors import NotFound

        with pytest.raises(NotFound):
            draft.put(id="gap-dismiss-miss", args={"cite_gap_dismiss": "pa999999"})


# ---------------------------------------------------------------------------
# the cite_gap pass
# ---------------------------------------------------------------------------


class TestPass:
    def test_shared_note_uses_public_corpus(
        self, store: Store, draft: DraftHandler
    ) -> None:
        from precis.draft.cite_gap import compute_cite_gap
        from precis.workers.cite_gap import run_cite_gap_pass

        initial = _new_draft(store, draft, "gap-private")
        draft.edit(id="gap-private", meta={"covers": ["noxrr"]})
        ref = store.get_ref(kind="draft", id=initial.id)
        assert ref is not None
        public = seed_ref(store, title="Public paper")
        private = seed_ref(store, title="Private paper")
        _tag_paper(store, public, "noxrr")
        _tag_paper(store, private, "noxrr")
        store.add_tag(private, Tag.open("user_secret:alice"), set_by="agent")

        anonymous = compute_cite_gap(store, ref)
        assert anonymous.pending_ids == [public]
        assert anonymous.rows[0].support == 1
        with viewing_as_authenticated_user("alice"):
            assert compute_cite_gap(store, ref).pending_ids == [public, private]
            run_cite_gap_pass(store)
        stamp = _meta_cite_gap(store, "gap-private")
        assert stamp["pending"] == [public]
        assert f"pa{private}" not in str(stamp["note"])

    def test_stamps_meta_and_note_then_converges(
        self, store: Store, draft: DraftHandler
    ) -> None:
        from precis.workers.cite_gap import run_cite_gap_pass

        ref = _new_draft(store, draft, "gap-pass")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr"]})
        before = store.get_ref(kind="draft", id=ref.id)
        assert before is not None
        p = seed_ref(store, title="NOx paper")
        _tag_paper(store, p, "noxrr")

        r = run_cite_gap_pass(store)
        after = store.get_ref(kind="draft", id=ref.id)
        assert after is not None
        assert after.updated_at == before.updated_at
        assert r["claimed"] == 1 and r["ok"] == 1 and r["failed"] == 0
        sub = _meta_cite_gap(store, "gap-pass")
        assert sub["pending"] == [p]
        assert sub["count"] == 1
        assert sub["covers"] == ["noxrr"]
        assert "cite-gap:" in str(sub["note"]) and f"pa{p}" in str(sub["note"])

        # Second run: nothing changed → no rewrite (claimed 0 → loop sleeps).
        r2 = run_cite_gap_pass(store)
        assert r2["claimed"] == 0 and r2["ok"] == 1

        # The outline surfaces the note on next open.
        assert "cite-gap:" in draft.get(id="gap-pass").body

    def test_new_candidate_renews_the_note(
        self, store: Store, draft: DraftHandler
    ) -> None:
        from precis.workers.cite_gap import run_cite_gap_pass

        ref = _new_draft(store, draft, "gap-pass2")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr"]})
        p1 = seed_ref(store, title="First")
        _tag_paper(store, p1, "noxrr")
        run_cite_gap_pass(store)
        first_note = _meta_cite_gap(store, "gap-pass2")["note"]

        p2 = seed_ref(store, title="Second")
        _tag_paper(store, p2, "noxrr")
        r = run_cite_gap_pass(store)
        sub = _meta_cite_gap(store, "gap-pass2")
        assert r["claimed"] == 1
        assert sub["pending"] == [p1, p2]
        assert sub["new"] == [p2]
        assert sub["note"] != first_note

    def test_citing_a_candidate_shrinks_pending(
        self, store: Store, draft: DraftHandler
    ) -> None:
        from precis.workers.cite_gap import run_cite_gap_pass

        ref = _new_draft(store, draft, "gap-pass3")
        store.update_ref(ref.id, meta_patch={"covers": ["noxrr"]})
        p = seed_ref(store, title="Will be cited")
        _tag_paper(store, p, "noxrr")
        run_cite_gap_pass(store)
        _add(store, draft, "gap-pass3", f"Now cited [pa{p}].")

        r = run_cite_gap_pass(store)
        sub = _meta_cite_gap(store, "gap-pass3")
        assert r["claimed"] == 1  # the pending set changed (→ empty)
        assert sub["pending"] == [] and sub["count"] == 0
        assert "new" not in sub  # shrinkage is not a new-candidates note


# ---------------------------------------------------------------------------
# meta.covers write path
# ---------------------------------------------------------------------------


class TestMetaCovers:
    def test_edit_meta_covers_validates_and_clears(
        self, store: Store, draft: DraftHandler
    ) -> None:
        _new_draft(store, draft, "gap-meta")
        r = draft.edit(id="gap-meta", meta={"covers": ["noxrr", "mof"]})
        assert "covers" in r.body
        ref = store.get_ref(kind="draft", id="gap-meta")
        assert ref is not None
        assert ref.meta["covers"] == ["mof", "noxrr"]

        draft.edit(id="gap-meta", meta={"covers": []})
        ref = store.get_ref(kind="draft", id="gap-meta")
        assert ref is not None
        assert "covers" not in ref.meta

        with pytest.raises(BadInput):
            draft.edit(id="gap-meta", meta={"covers": ["bogus-topic"]})

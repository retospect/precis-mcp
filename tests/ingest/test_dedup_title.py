"""Title-similarity dedup — mint-time guard + the Phase 3 reconcile.

Covers the id-less-title-only-stub-duplicating-a-held-paper class:

* ``upsert_stub_paper`` fuzzy-matches a title-only acquire against held
  papers, so re-acquiring a held paper by title alone is idempotent.
* ``reconcile_by_title_similarity`` folds an *existing* leaked stub into
  the held paper (high-confidence band only), and leaves ambiguous
  matches for review.

Plus the id-bearing twin (gr784146): ``fold_stub_into_held_twin`` folds
an acquire-resolved stub that carries an arXiv/DOI id into the held
paper that never recorded it.
"""

from __future__ import annotations

from typing import Any

import pytest
from psycopg import Connection

from precis.dispatch import Hub
from precis.handlers import paper as paper_mod
from precis.handlers.paper import PaperHandler
from precis.ingest import dedup
from precis.ingest.dedup import (
    TitleMatchReview,
    fold_stub_into_held_twin,
    reconcile_by_title_similarity,
)
from precis.quest.search import apply_fetches
from precis.store import Store


def _held(
    store: Store,
    *,
    n: int,
    slug: str,
    title: str,
    authors: tuple[str, ...] = ("Some Author",),
    year: int | None = 2020,
) -> int:
    """Insert a *held* paper (a ref with a real pdf_sha256 + pdfs row)."""
    ref = store.insert_ref(
        kind="paper",
        slug=slug,
        title=title,
        authors=[{"name": a} for a in authors],
        year=year,
    )
    sha = f"{n:064x}"
    with store.pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
                "size_bytes, storage_path) VALUES (%s, %s, 1, 100, '') "
                "ON CONFLICT (pdf_sha256) DO NOTHING",
                (sha, sha),
            )
            conn.execute(
                "UPDATE refs SET pdf_sha256 = %s WHERE ref_id = %s", (sha, ref.id)
            )
            # A truly-held survivor has ingested body chunks, not just the
            # pdf_sha256 flag — the dedup guards require this.
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', %s)",
                (ref.id, f"body text of {title}"),
            )
    return ref.id


def _ref_state(store: Store, ref_id: int) -> dict[str, Any]:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT retired_at IS NOT NULL, meta->>'superseded_by' "
            "FROM refs WHERE ref_id = %s",
            (ref_id,),
        ).fetchone()
    assert row is not None
    return {"deleted": bool(row[0]), "superseded_by": row[1]}


# ── mint-time fuzzy guard ─────────────────────────────────────────


def test_title_only_acquire_of_held_paper_is_idempotent(store: Store) -> None:
    held = _held(
        store,
        n=1,
        slug="vaswani17",
        title="Attention Mechanisms Replace Recurrence Entirely Transformer Architecture",
        authors=("Ashish Vaswani",),
        year=2017,
    )
    ref_id, created = store.upsert_stub_paper(
        identifiers=[],
        title="Attention Mechanisms Replace Recurrence Entirely Transformer Architecture",
        year=2017,
    )
    assert created is False
    assert ref_id == held


def test_title_match_with_conflicting_supplied_author_mints(store: Store) -> None:
    """A supplied byline must prevent merging unrelated same-title works."""
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    held = _held(
        store,
        n=1,
        slug="smith24",
        title=title,
        authors=("John Smith",),
        year=2024,
    )
    ref_id, created = store.upsert_stub_paper(
        identifiers=[], title=title, year=2024, authors=["Doe, Jane"]
    )
    assert created is True
    assert ref_id != held


def test_title_match_with_matching_supplied_author_merges(store: Store) -> None:
    """Matching supplied and held surnames still allow title deduplication."""
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    held = _held(
        store,
        n=1,
        slug="smith24",
        title=title,
        authors=("John Smith",),
        year=2024,
    )
    ref_id, created = store.upsert_stub_paper(
        identifiers=[], title=title, year=2024, authors=["Smith, John"]
    )
    assert created is False
    assert ref_id == held


def test_title_only_acquire_of_new_paper_still_mints(store: Store) -> None:
    _held(
        store,
        n=2,
        slug="vaswani17",
        title="Attention Mechanisms Replace Recurrence Entirely Transformer Architecture",
        year=2017,
    )
    ref_id, created = store.upsert_stub_paper(
        identifiers=[], title="A Totally Different Paper About Frogs", year=2021
    )
    assert created is True
    assert ref_id  # a fresh stub


def test_title_match_but_year_far_off_mints(store: Store) -> None:
    """Same title, incompatible year → not the same paper; mint a stub."""
    _held(
        store,
        n=3,
        slug="dupe20",
        title="Comprehensive Theory Concerning Widgets Manufacturing Reliability Models",
        year=2005,
    )
    ref_id, created = store.upsert_stub_paper(
        identifiers=[],
        title="Comprehensive Theory Concerning Widgets Manufacturing Reliability Models",
        year=2020,
    )
    assert created is True


# ── reconcile_by_title_similarity ─────────────────────────────────


def test_reconcile_folds_leaked_stub_into_held(store: Store) -> None:
    held = _held(
        store,
        n=4,
        slug="vaswani17",
        title="Attention Mechanisms Replace Recurrence Entirely Transformer Architecture",
        authors=("Ashish Vaswani",),
        year=2017,
    )
    # A pre-existing leaked stub (predates the mint guard): id-less,
    # title-only, no PDF — insert directly to bypass the guard.
    stub = store.insert_ref(
        kind="paper",
        slug="attention17",
        title="Attention Mechanisms Replace Recurrence Entirely Transformer Architecture",
        year=2017,
    ).id

    dry = reconcile_by_title_similarity(store, dry_run=True)
    assert any(o.survivor_ref_id == held and stub in o.duplicate_ref_ids for o in dry)
    assert _ref_state(store, stub)["deleted"] is False  # dry-run wrote nothing

    applied = reconcile_by_title_similarity(store, dry_run=False)
    assert any(
        o.survivor_ref_id == held and stub in o.duplicate_ref_ids for o in applied
    )
    st = _ref_state(store, stub)
    assert st["deleted"] is True
    assert st["superseded_by"] == str(held)
    assert _ref_state(store, held)["deleted"] is False


def test_reconcile_skips_stub_with_external_id(store: Store) -> None:
    """A stub carrying a DOI is out of scope — the id paths handle it."""
    _held(
        store,
        n=5,
        slug="held5",
        title="Graphene Synthesis Routes Using Chemical Vapor Deposition Methods",
        year=2019,
    )
    stub, _ = store.upsert_stub_paper(
        identifiers=[("doi", "10.1/xyz")],
        title="Graphene Synthesis Routes Using Chemical Vapor Deposition Methods",
        year=2019,
    )
    applied = reconcile_by_title_similarity(store, dry_run=False)
    assert all(stub not in o.duplicate_ref_ids for o in applied)
    assert _ref_state(store, stub)["deleted"] is False


def test_no_merge_into_held_flag_without_chunks(store: Store) -> None:
    """A ref with a pdf_sha256 but NO body chunks is not a *demonstrable*
    copy, so the truth guard declines to merge into it.

    Ingest writes pdfs → refs.pdf_sha256 → chunks in one atomic tx
    (``write_paper``), so a real, freshly-ingested paper never shows this
    state to another transaction — chunks don't lag the held-flag (only
    embeddings do, which the guard doesn't require). A
    sha-without-chunks ref is therefore a bad/partial import (e.g. a PDF
    Marker couldn't parse), and folding a stub into it would assert we
    have content we don't. Declining is the truthful choice; if that ref
    later gains chunks, the next reconcile pass will merge then."""
    ref = store.insert_ref(
        kind="paper",
        slug="flag20",
        title="Ghost Paper Concerning Phantom Measurement Artifacts Thoroughly",
        year=2020,
    )
    with store.pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
                "size_bytes, storage_path) VALUES (%s, %s, 1, 100, '') "
                "ON CONFLICT (pdf_sha256) DO NOTHING",
                (f"{99:064x}", f"{99:064x}"),
            )
            conn.execute(
                "UPDATE refs SET pdf_sha256 = %s WHERE ref_id = %s",
                (f"{99:064x}", ref.id),
            )
            # deliberately NO chunk insert
    stub = store.insert_ref(
        kind="paper",
        slug="ghost20",
        title="Ghost Paper Concerning Phantom Measurement Artifacts Thoroughly",
        year=2020,
    ).id
    applied = reconcile_by_title_similarity(store, dry_run=False)
    assert all(stub not in o.duplicate_ref_ids for o in applied)
    assert _ref_state(store, stub)["deleted"] is False

    # And the mint-time guard likewise won't collapse onto the ghost.
    rid, created = store.upsert_stub_paper(
        identifiers=[],
        title="Ghost Paper Concerning Phantom Measurement Artifacts Thoroughly",
        year=2020,
    )
    assert created is True
    assert rid != ref.id


def test_reconcile_does_not_auto_merge_a_weak_match(store: Store) -> None:
    """A stub whose title only loosely resembles a held paper is never
    auto-merged (it may be surfaced for review, but not retired)."""
    _held(
        store,
        n=6,
        slug="held6",
        title="Deep Residual Learning for Image Recognition",
        year=2016,
    )
    stub = store.insert_ref(
        kind="paper",
        slug="other16",
        title="Recurrent Models of Visual Attention",
        year=2016,
    ).id
    review: list[TitleMatchReview] = []
    applied = reconcile_by_title_similarity(store, dry_run=False, review_out=review)
    assert all(stub not in o.duplicate_ref_ids for o in applied)
    assert _ref_state(store, stub)["deleted"] is False


# ── corroboration gate (gr264748) ─────────────────────────────────


def _reviews_for(store: Store) -> tuple[list, list[TitleMatchReview]]:
    review: list[TitleMatchReview] = []
    applied = reconcile_by_title_similarity(store, dry_run=False, review_out=review)
    return applied, review


def test_title_merge_requires_corroboration(store: Store) -> None:
    """Same title but NULL stub year -> review, not merge; a DISTINCT
    short title with the same year -> review as well."""
    held = _held(
        store,
        n=20,
        slug="held20",
        title="Defects in Carbon Nanotubes",
        year=2002,
    )
    stub = store.insert_ref(
        kind="paper", slug="defects", title="Defects in Carbon Nanotubes", year=None
    ).id
    applied, review = _reviews_for(store)
    assert all(stub not in o.duplicate_ref_ids for o in applied)
    assert _ref_state(store, stub)["deleted"] is False
    assert [(r.stub_ref_id, r.held_ref_id) for r in review] == [(stub, held)]

    # Same year but a distinct 4-token title (< 5) -> still review as
    # short-title (gr515509 waived the token count only for titles
    # identical after normalisation).
    stub2 = store.insert_ref(
        kind="paper",
        slug="defects02",
        title="Defects in Carbon Nanotubes Reviewed",
        year=2002,
    ).id
    applied, review = _reviews_for(store)
    assert all(stub2 not in o.duplicate_ref_ids for o in applied)
    assert _ref_state(store, stub2)["deleted"] is False
    assert any(r.stub_ref_id == stub2 and r.reason == "short-title" for r in review)


def test_reconcile_merges_identical_short_titles(store: Store) -> None:
    """gr515509: an identical normalised title with matching year AND
    first author skips the token-count leg — a true duplicate pair like
    "The rise of graphene" folds."""
    held = _held(
        store,
        n=30,
        slug="held30",
        title="The rise of graphene",
        authors=("K. S. Novoselov",),
        year=2004,
    )
    stub = store.insert_ref(
        kind="paper",
        slug="graphene04",
        title="The rise of graphene",
        authors=[{"name": "Novoselov, K. S."}],
        year=2004,
    ).id
    applied, review = _reviews_for(store)
    assert any(
        o.survivor_ref_id == held and stub in o.duplicate_ref_ids for o in applied
    )
    st = _ref_state(store, stub)
    assert st["deleted"] is True and st["superseded_by"] == str(held)
    assert all(r.stub_ref_id != stub for r in review)


def test_reconcile_identical_short_title_without_authors_reviews(
    store: Store,
) -> None:
    """The waiver needs an author on BOTH sides (gr515509 review) — an
    authorless stub with an identical short title goes to review, never
    merges, however generic the title."""
    held = _held(
        store,
        n=31,
        slug="held31",
        title="Editorial Board",
        authors=("Some Author",),
        year=2004,
    )
    stub = store.insert_ref(
        kind="paper", slug="edboard04", title="Editorial Board", year=2004
    ).id
    applied, review = _reviews_for(store)
    assert all(stub not in o.duplicate_ref_ids for o in applied)
    assert _ref_state(store, stub)["deleted"] is False
    assert any(r.stub_ref_id == stub and r.held_ref_id == held for r in review)


def test_title_merge_refusal_identical_titles_skip_token_count() -> None:
    """gr515509 (+ Opus review): the identical-title waiver needs >=2
    content tokens (stopwords excluded), a known year on both sides and
    matching first authors — and waives ONLY the token leg."""
    from precis.utils.title_merge import _title_identity_key, title_merge_refusal

    # Full waiver: identical, both years, matching authors, >=2 content
    # tokens ("rise" + "graphene"; "the"/"of" don't count).
    assert (
        title_merge_refusal(
            "The rise of graphene",
            2004,
            ["K. S. Novoselov"],
            "The Rise of Graphene",
            2004,
            ["Novoselov, K. S."],
        )
        is None
    )
    # An authorless side never earns the waiver — the mint-guard hole.
    assert (
        title_merge_refusal(
            "The rise of graphene",
            2004,
            None,
            "The rise of graphene",
            2004,
            ["Novoselov, K. S."],
        )
        == "short-title"
    )
    # A missing year never earns the waiver.
    assert (
        title_merge_refusal(
            "The rise of graphene",
            None,
            ["A Smith"],
            "The rise of graphene",
            2004,
            ["A Smith"],
        )
        == "short-title"
    )
    # A one-word title never earns the waiver even with year + author.
    assert (
        title_merge_refusal(
            "Editorial", 2004, ["A Smith"], "Editorial", 2004, ["A Smith"]
        )
        == "short-title"
    )
    # Two raw tokens but only one CONTENT token — a stopword does not
    # count toward the bar (Opus re-review nit).
    for generic in ("The Editorial", "In Memoriam"):
        assert (
            title_merge_refusal(generic, 2004, ["A Smith"], generic, 2004, ["A Smith"])
            == "short-title"
        )
    # Waiver earned, but the year leg still refuses.
    assert (
        title_merge_refusal(
            "The rise of graphene",
            2001,
            ["A Smith"],
            "The rise of graphene",
            2020,
            ["A Smith"],
        )
        == "year-mismatch"
    )
    # Distinct short titles still refuse.
    assert (
        title_merge_refusal("Note", 2020, None, "Editorial", 2020, None)
        == "short-title"
    )
    # Two empty titles are not "identical".
    assert title_merge_refusal(None, 2020, None, None, 2020, None) == "short-title"
    # Greek letters keep their identity — α- and γ-polymorphs and α-/β-
    # synucleins are NOT identical titles (Opus review of gr515509).
    assert _title_identity_key("α-Fe2O3 films") != _title_identity_key("γ-Fe2O3 films")
    assert _title_identity_key("α-synuclein") != _title_identity_key("β-synuclein")
    assert (
        title_merge_refusal(
            "α-Fe2O3 films",
            2020,
            [{"name": "A Smith"}],
            "γ-Fe2O3 films",
            2020,
            [{"name": "A Smith"}],
        )
        == "short-title"
    )


def test_title_merge_refuses_null_year_and_author_mismatch(store: Store) -> None:
    title = "Attention Mechanisms Replace Recurrence Entirely Transformer Architecture"
    held = _held(
        store, n=21, slug="held21", title=title, authors=("Ashish Vaswani",), year=2017
    )
    nullyear = store.insert_ref(kind="paper", slug="ny17", title=title).id
    other = store.insert_ref(
        kind="paper",
        slug="oa17",
        title=title,
        authors=[{"name": "Jane Doe"}],
        year=2017,
    ).id
    applied, review = _reviews_for(store)
    assert all(
        nullyear not in o.duplicate_ref_ids and other not in o.duplicate_ref_ids
        for o in applied
    )
    reasons = {r.stub_ref_id: r.reason for r in review}
    assert reasons[nullyear] == "year-unknown"
    assert reasons[other] == "author-mismatch"
    assert _ref_state(store, held)["deleted"] is False


def test_upsert_stub_paper_short_title_mints(store: Store) -> None:
    """A DISTINCT short title still mints (gr515509 waived the token
    count only for titles identical after normalisation)."""
    held = _held(
        store, n=22, slug="held22", title="Defects in Carbon Nanotubes", year=2002
    )
    for year in (None, 2002):
        ref_id, created = store.upsert_stub_paper(
            identifiers=[], title="Defects in Carbon Nanotubes Reviewed", year=year
        )
        assert created is True
        assert ref_id != held


def test_upsert_stub_paper_identical_short_title_mints(store: Store) -> None:
    """gr515509 review: a title-only acquire carries no authors, so the
    identical-title waiver can never apply in the mint guard — even an
    identical short title mints instead of collapsing onto a held paper.
    ``Editorial`` / ``Reply``-class titles stay acquireable."""
    held = _held(store, n=24, slug="held24", title="The rise of graphene", year=2004)
    held_ed = _held(store, n=25, slug="held25", title="Editorial", year=2004)
    held_board = _held(store, n=26, slug="held26", title="Editorial Board", year=2004)
    for title, held_id in (
        ("The rise of graphene", held),
        ("Editorial", held_ed),
        ("Editorial Board", held_board),
    ):
        for year in (None, 2004):
            ref_id, created = store.upsert_stub_paper(
                identifiers=[], title=title, year=year
            )
            assert created is True
            assert ref_id != held_id


def test_upsert_stub_paper_yearless_long_title_returns_held(store: Store) -> None:
    """A year-less title-only acquire of a held paper stays idempotent."""
    title = "Attention Mechanisms Replace Recurrence Entirely Transformer Architecture"
    held = _held(store, n=23, slug="held23", title=title, year=2017)
    ref_id, created = store.upsert_stub_paper(identifiers=[], title=title, year=None)
    assert created is False
    assert ref_id == held


def test_first_family_normalisation() -> None:
    from precis.utils.title_merge import _first_family

    assert _first_family([{"name": "Anna van der Berg"}]) == _first_family(
        [{"family": "Berg"}]
    )
    assert _first_family([{"family": "Müller"}]) == _first_family(
        [{"name": "Hans Muller"}]
    )
    assert _first_family([{"name": "Smith, J."}]) == "smith"


def test_family_agrees_affiliation_marks() -> None:
    """gr813485: a surname plus one glued affiliation mark (a superscript
    letter or digit run flattened by PDF extraction) is the same surname;
    a longer trailing run is a name part, and the mark is only ever extra
    text on ONE side."""
    from precis.utils.title_merge import _family_agrees

    assert _family_agrees("wang", "wanga")
    assert _family_agrees("wanga", "wang")
    assert _family_agrees("li", "lia")
    assert _family_agrees("gong", "gonga")
    assert _family_agrees("wang", "wang1")
    assert _family_agrees("wang", "wang")
    assert not _family_agrees("li", "lian")  # a name part, not a mark
    assert not _family_agrees("wang", "wangab")  # two letters is a name part
    assert not _family_agrees("wang", "li")
    assert not _family_agrees("wang", "")


def test_first_author_agreement() -> None:
    """gr574291: name *format* differences are not author-mismatches, and
    absent/placeholder bylines are *no evidence* (``None``), never a
    refusal."""
    from precis.utils.title_merge import first_author_agreement as agree

    # Same person, different string shapes.
    assert agree([{"name": "chenyu zhang"}], [{"family": "Zhang", "given": "Chen-Yu"}])
    assert agree([{"name": "Zhang Chenyu"}], [{"family": "Zhang"}])  # family-first
    assert agree([{"name": "Zhang, Chen-Yu"}], [{"name": "Chenyu Zhang"}])
    assert agree([{"name": "ZHANG Chen-Yu"}], [{"name": "Chenyu Zhang"}])
    assert agree([{"name": "C. Zhang"}], [{"name": "Chenyu Zhang"}])
    assert agree([{"name": "Z. Chenyu"}], [{"name": "Chenyu Zhang"}])
    assert agree(["Zhang, Chenyu"], [{"name": "Zhang et al"}])
    # gr813485: an affiliation mark glued onto the surname by PDF text
    # extraction is furniture, not a different person.
    assert agree([{"family": "Wang", "given": "Liqi"}], [{"name": "Liqi Wanga"}])
    assert agree([{"name": "Liqi Wang"}], [{"name": "Liqi Wanga"}])
    assert agree([{"name": "Hong Li"}], [{"name": "Hong Lia"}])
    assert agree([{"family": "Gong"}], [{"name": "Xuhe Gonga"}])
    # ...but a longer trailing run is a name part, not a mark.
    assert agree([{"name": "Hong Li"}], [{"name": "Wei Lian"}]) is False
    # Absent / placeholder / collective evidence → unknown, not a verdict.
    assert agree(None, [{"family": "Zhang"}]) is None
    assert agree([], [{"family": "Zhang"}]) is None
    assert agree([{"name": "Anonymous"}], [{"family": "Zhang"}]) is None
    assert agree([{"name": "et al"}], [{"family": "Zhang"}]) is None
    assert agree([{"name": "The QD Consortium"}], [{"family": "Zhang"}]) is None
    # A consortium heading the byline: the first *person* decides.
    assert agree(
        [{"name": "The QD Consortium"}, {"name": "Chenyu Zhang"}],
        [{"family": "Zhang"}],
    )
    # Confidently different people still refuse.
    assert agree([{"name": "Alvarez, Maria"}], [{"name": "Becker, Tom"}]) is False
    assert agree([{"name": "Zhang Chenyu"}], [{"name": "Li Zhang"}]) is False
    assert agree([{"family": "Müller"}], [{"name": "Anna Schmidt"}]) is False
    # A token SUBSET is not agreement (td575118): the extra full token is
    # a different explicit surname, not an initial — both directions.
    assert agree([{"name": "John Smith"}], [{"name": "John Smith Jones"}]) is False
    assert agree([{"name": "John Smith Jones"}], [{"name": "John Smith"}]) is False
    assert (
        agree(
            [{"family": "Smith", "given": "John"}],
            [{"name": "John Smith Jones"}],
        )
        is False
    )


# ── identifier-bearing stub vs held twin (gr784146) ───────────────


@pytest.mark.parametrize(
    ("scheme", "value"), [("arxiv", "2602.23489"), ("pmcid", "pmc1234567")]
)
def test_acquire_stub_folds_into_held_twin_without_year(
    store: Store, monkeypatch: pytest.MonkeyPatch, scheme: str, value: str
) -> None:
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    held = _held(store, n=3, slug="bochkarev00", title=title, year=None)
    stub, created = store.upsert_stub_paper(
        identifiers=[(scheme, value)], title=title, year=2026
    )
    assert created is True
    monkeypatch.setattr(
        paper_mod, "_lookup_acquire_metadata", lambda *_: {"title": title, "year": 2026}
    )
    result = PaperHandler(hub=Hub(store=store)).acquire(identifier=f"{scheme}:{value}")
    assert result.ref_id == held
    assert _ref_state(store, stub)["superseded_by"] is not None
    again, created = store.upsert_stub_paper(identifiers=[(scheme, value)], title=title)
    assert (again, created) == (held, False)


def test_fold_stub_leaves_unrelated_titles_alone(store: Store) -> None:
    _held(
        store,
        n=4,
        slug="smith24",
        title="Advanced Graph Algorithms for Distributed Network Analysis",
    )
    stub, _ = store.upsert_stub_paper(
        identifiers=[("arxiv", "2602.00001")],
        title="A Totally Different Paper About Frogs Jumping",
        year=2026,
    )
    with store.tx() as conn:
        assert (
            fold_stub_into_held_twin(
                store,
                stub,
                resolved_title="A Totally Different Paper About Frogs Jumping",
                source="test",
                conn=conn,
            )
            is None
        )


@pytest.mark.parametrize("existing_stub", [True, False])
@pytest.mark.parametrize("resolved_title", [None, "A Different Paper About Frogs"])
def test_acquire_title_hint_does_not_establish_identity(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    existing_stub: bool,
    resolved_title: str | None,
) -> None:
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    arxiv = "2602.23489"
    held = _held(store, n=5, slug="bochkarev00", title=title, year=None)
    if existing_stub:
        store.upsert_stub_paper(identifiers=[("arxiv", arxiv)], title=title, year=2026)
    monkeypatch.setattr(
        paper_mod,
        "_lookup_acquire_metadata",
        lambda *_: {"title": resolved_title, "year": 2026} if resolved_title else None,
    )

    result = PaperHandler(hub=Hub(store=store)).acquire(
        identifier=f"arxiv:{arxiv}", title=title
    )

    assert result.ref_id is not None and result.ref_id != held
    assert store.find_ref_by_identifier("arxiv", arxiv, kind="paper") == result.ref_id
    assert "pinned to front of fetch queue" in result.body


@pytest.mark.parametrize("byline_source", ["supplied", "resolved"])
def test_arxiv_put_keeps_stub_with_conflicting_author(
    store: Store, monkeypatch: pytest.MonkeyPatch, byline_source: str
) -> None:
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    arxiv = "2602.23489"
    held = _held(store, n=5, slug="bochkarev00", title=title, year=None)
    metadata: dict[str, Any] = {"title": title, "year": 2026, "arxiv_id": arxiv}
    authors = ["Another Researcher"]
    if byline_source == "resolved":
        metadata["authors"] = [{"name": authors[0]}]
    monkeypatch.setattr(paper_mod, "_lookup_acquire_metadata", lambda *_: metadata)

    result = PaperHandler(hub=Hub(store=store)).put(
        args={
            "arxiv": arxiv,
            "authors": authors if byline_source == "supplied" else None,
        }
    )

    assert result.ref_id is not None and result.ref_id != held
    assert store.find_ref_by_identifier("arxiv", arxiv, kind="paper") == result.ref_id
    assert "pinned to front of fetch queue" in result.body


def test_quest_fetch_fold_names_held_paper_and_preserves_cap(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    arxiv = "2602.23489"
    held = _held(store, n=6, slug="bochkarev00", title=title, year=None)
    stub, _ = store.upsert_stub_paper(
        identifiers=[("arxiv", arxiv)], title=title, year=2026
    )
    pending, _ = store.upsert_stub_paper(identifiers=[], title="A different work")
    quest_id = store.insert_ref(kind="quest", slug=None, title="Fetch fold").id
    monkeypatch.setattr(paper_mod, "_lookup_doi_registry", lambda _: None)
    monkeypatch.setattr(
        paper_mod,
        "_lookup_acquire_metadata",
        lambda *_: {"title": title, "year": 2026, "arxiv_id": arxiv},
    )

    assert (
        apply_fetches(
            store, quest_id, [{"paper": f"pa{stub}"}, {"paper": f"pa{pending}"}], cap=1
        )
        == 1
    )

    assert _ref_state(store, stub)["deleted"]
    notes = [chunk.text for chunk in store.chunks.list_chunks_for_ref(quest_id)]
    assert any(f"pa{held}: full text already held" in note for note in notes)
    assert [note for note in notes if note.startswith("lit-fetch:")] == [
        f"lit-fetch: requested full text for pa{pending}"
    ]


def test_quest_fetch_refuses_pdf_without_readable_chunks(store: Store) -> None:
    """A PDF-on-file record never enters the fetch queue
    (``pin_stub_for_fetch`` no-ops on it), so a fetch request is refused
    and spends no slot — the repair is ``reextract``."""
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    arxiv = "2602.23489"
    paper_id = _held(store, n=7, slug="bochkarev00", title=title)
    with store.tx() as conn:
        conn.execute("DELETE FROM chunks WHERE ref_id = %s", (paper_id,))
    store.insert_ref_identifiers(paper_id, [("arxiv", arxiv, "test")])
    quest_id = store.insert_ref(kind="quest", slug=None, title="Fetch PDF").id

    assert apply_fetches(store, quest_id, [{"paper": f"pa{paper_id}"}], cap=1) == 0
    notes = [chunk.text for chunk in store.chunks.list_chunks_for_ref(quest_id)]
    assert any("PDF on file" in note and "reextract" in note for note in notes)
    assert not any(note.startswith("lit-fetch:") for note in notes)


def test_fold_refuses_held_candidate_with_conflicting_identifier(
    store: Store,
) -> None:
    """The held paper claims a DIFFERENT value of an identifier kind the
    stub carries — merging would put both ids on one record."""
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    held = _held(store, n=8, slug="bochkarev00", title=title, year=2026)
    store.insert_ref_identifiers(held, [("arxiv", "2602.11111", "test")])
    stub, _ = store.upsert_stub_paper(
        identifiers=[("arxiv", "2602.23489")], title=title, year=2026
    )
    with store.tx() as conn:
        assert (
            fold_stub_into_held_twin(
                store, stub, resolved_title=title, source="test", conn=conn
            )
            is None
        )
    assert _ref_state(store, stub)["deleted"] is False


def test_supplied_byline_does_not_mask_resolver_author_conflict(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resolver's byline is the fold's author evidence — a supplied
    hint that matches the held paper can't mask a conflicting resolver
    first author."""
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    arxiv = "2602.23489"
    held = _held(store, n=9, slug="bochkarev00", title=title, year=None)
    monkeypatch.setattr(
        paper_mod,
        "_lookup_acquire_metadata",
        lambda *_: {
            "title": title,
            "year": 2026,
            "arxiv_id": arxiv,
            "authors": [{"name": "Jane Doe"}],
        },
    )

    result = PaperHandler(hub=Hub(store=store)).put(
        args={"arxiv": arxiv, "authors": ["Some Author"]}
    )

    assert result.ref_id is not None and result.ref_id != held
    assert store.find_ref_by_identifier("arxiv", arxiv, kind="paper") == result.ref_id
    assert "pinned to front of fetch queue" in result.body


def test_resolver_byline_corroborates_despite_conflicting_hint(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The identifier names the resolver's paper, not the hint's: when the
    resolver's first author agrees with the held paper a conflicting
    supplied hint does not block the fold (and is not applied)."""
    title = "Advanced Graph Algorithms for Distributed Network Analysis"
    arxiv = "2602.23489"
    held = _held(store, n=10, slug="bochkarev00", title=title, year=None)
    monkeypatch.setattr(
        paper_mod,
        "_lookup_acquire_metadata",
        lambda *_: {
            "title": title,
            "year": 2026,
            "arxiv_id": arxiv,
            "authors": [{"name": "Some Author"}],
        },
    )

    result = PaperHandler(hub=Hub(store=store)).put(
        args={"arxiv": arxiv, "authors": ["Jane Doe"]}
    )

    assert result.ref_id == held
    assert store.find_ref_by_identifier("arxiv", arxiv, kind="paper") == held


# ── bounded sweep (gr812717) ──────────────────────────────────────


def _reconcile_sig(store: Store, ref_id: int) -> str | None:
    """The stub's ``meta.title_reconcile_sig`` stamp, or ``None``."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta->>'title_reconcile_sig' FROM refs WHERE ref_id = %s",
            (ref_id,),
        ).fetchone()
    return None if row is None else row[0]


def _reconcile_at(store: Store, ref_id: int) -> float | None:
    """The stub's ``meta.title_reconcile_at`` compare-time, or ``None``."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta->>'title_reconcile_at' FROM refs WHERE ref_id = %s",
            (ref_id,),
        ).fetchone()
    return None if row is None or row[0] is None else float(row[0])


def test_reconcile_bounds_per_call_and_stamps_compared_stubs(
    store: Store,
) -> None:
    """gr812717: the pass compares at most ``limit`` stubs per call, stamps
    each compared stub with the held-set signature, and skips a stamped
    stub while the held set is unchanged — re-comparing it only once a new
    held paper moves the signature."""
    _held(
        store,
        n=40,
        slug="held40",
        title="Unrelated Held Paper Concerning Quantum Widget Coherence",
        year=2021,
    )
    stub1 = store.insert_ref(
        kind="paper",
        slug="sigone",
        title="First Unmatched Stub Title About Nothing Held",
        year=2020,
    ).id
    stub2 = store.insert_ref(
        kind="paper",
        slug="sigtwo",
        title="Second Unmatched Stub Title About Nothing Held",
        year=2020,
    ).id

    # One stub per call: the lower ref_id is compared first.
    reconcile_by_title_similarity(store, dry_run=False, limit=1)
    assert _reconcile_sig(store, stub1) is not None
    assert _reconcile_sig(store, stub2) is None

    # The next call skips stub1 — its stamp still matches the held set —
    # and compares stub2 instead of rescanning from the top.
    reconcile_by_title_similarity(store, dry_run=False, limit=1)
    assert _reconcile_sig(store, stub2) is not None
    assert _ref_state(store, stub1)["deleted"] is False
    assert _ref_state(store, stub2)["deleted"] is False

    # A held-set change (a new held paper carrying stub1's title) moves
    # the signature, so stub1 is compared again — and folds.
    held2 = _held(
        store,
        n=41,
        slug="held41",
        title="First Unmatched Stub Title About Nothing Held",
        year=2020,
    )
    applied = reconcile_by_title_similarity(store, dry_run=False, limit=10)
    assert any(
        o.survivor_ref_id == held2 and stub1 in o.duplicate_ref_ids for o in applied
    )
    assert _ref_state(store, stub1)["deleted"] is True


def test_reconcile_progress_survives_held_set_changes(store: Store) -> None:
    """td812974: a held-set change must not restart the sweep at the
    lowest ref_id — candidates run least-recently-compared first, so the
    backlog drains across passes even when the held set shifts every run."""
    _held(
        store,
        n=50,
        slug="held50",
        title="Held Paper About Topological Widget Mechanics",
        year=2021,
    )
    stubs = [
        store.insert_ref(
            kind="paper",
            slug=f"prog{i}",
            title=f"Unmatched Progress Stub Number {i} About Nothing Held",
            year=2020,
        ).id
        for i in range(3)
    ]

    # Pass 1 compares the two lowest ref_ids (never-compared order by id).
    reconcile_by_title_similarity(store, dry_run=False, limit=2)
    assert _reconcile_at(store, stubs[0]) is not None
    assert _reconcile_at(store, stubs[1]) is not None
    assert _reconcile_at(store, stubs[2]) is None

    # The held set shifts: every stamp goes stale. A restart-at-the-top
    # pass would redo stubs[0]+stubs[1] and starve stubs[2] forever;
    # least-recently-compared ordering takes stubs[2] (never compared)
    # then stubs[0] (oldest stamp) instead.
    _held(
        store,
        n=51,
        slug="held51",
        title="Another Held Paper On Lattice Widget Dynamics",
        year=2022,
    )
    reconcile_by_title_similarity(store, dry_run=False, limit=2)
    at0 = _reconcile_at(store, stubs[0])
    at1 = _reconcile_at(store, stubs[1])
    at2 = _reconcile_at(store, stubs[2])
    assert at0 is not None and at1 is not None and at2 is not None
    assert at0 > at1

    # With the held set quiet again the one remaining stale stub is the
    # only candidate; afterwards all three carry the same held signature.
    reconcile_by_title_similarity(store, dry_run=False, limit=2)
    sigs = [_reconcile_sig(store, s) for s in stubs]
    assert all(s is not None for s in sigs)
    assert len({s.split("|")[0] for s in sigs if s is not None}) == 1


def test_reconcile_recompares_after_held_membership_swap(store: Store) -> None:
    title = "Quantum Transport Across Twisted Bilayer Graphene Interfaces"
    incoming = _held(store, n=52, slug="incoming", title=title)
    outgoing = _held(
        store, n=53, slug="outgoing", title="Polymer Synthesis Using Boron Catalysts"
    )
    _held(store, n=54, slug="newest", title="Wetland Birds Across Alpine Valleys")
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM chunks WHERE ref_id = %s", (incoming,))
    stub = store.insert_ref(kind="paper", slug="swapstub", title=title, year=2020).id

    assert reconcile_by_title_similarity(store, dry_run=False, limit=1) == []
    assert _reconcile_sig(store, stub) is not None

    # Only chunks change. The held count and newest held ref stay the same.
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM chunks WHERE ref_id = %s", (outgoing,))
        conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
            "VALUES (%s, 0, 'paragraph', 'Restored body text')",
            (incoming,),
        )
    outcomes = reconcile_by_title_similarity(store, dry_run=False, limit=1)
    assert [(o.survivor_ref_id, o.duplicate_ref_ids) for o in outcomes] == [
        (incoming, [stub])
    ]


def test_reconcile_probes_the_snapshot_used_for_the_signature(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    title = "Quantum Transport Across Twisted Bilayer Graphene Interfaces"
    held = _held(store, n=56, slug="snapshotheld", title=title)
    stub = store.insert_ref(
        kind="paper", slug="snapshotstub", title=title, year=2020
    ).id
    execute = Connection.execute

    def change_body_between_reads(
        conn: Connection, query: Any, *args: Any, **kwargs: Any
    ) -> Any:
        result = execute(conn, query, *args, **kwargs)
        if query == dedup._HELD_SET_SIG_SQL:
            with store.tx() as writer:
                writer.execute("DELETE FROM chunks WHERE ref_id = %s", (held,))
        elif isinstance(query, str) and "r.title %% %s" in query:
            with store.tx() as writer:
                writer.execute(
                    "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                    "VALUES (%s, 0, 'paragraph', 'Restored body text')",
                    (held,),
                )
        return result

    monkeypatch.setattr(Connection, "execute", change_body_between_reads)
    outcomes = reconcile_by_title_similarity(store, dry_run=False, limit=1)
    assert [(o.survivor_ref_id, o.duplicate_ref_ids) for o in outcomes] == [
        (held, [stub])
    ]


def test_reconcile_manual_zero_limit_is_uncapped(store: Store) -> None:
    stubs = [
        store.insert_ref(kind="paper", slug=f"zero{i}", title=f"Unmatched stub {i}").id
        for i in range(2)
    ]

    reconcile_by_title_similarity(store, dry_run=False, limit=0, pending_only=False)

    assert all(_reconcile_sig(store, stub) is not None for stub in stubs)


def test_reconcile_failed_merge_yields_to_later_stubs(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    title = "Quantum Transport Across Twisted Bilayer Graphene Interfaces"
    _held(store, n=55, slug="retryheld", title=title)
    failed = store.insert_ref(kind="paper", slug="retrystub", title=title, year=2020).id
    later = store.insert_ref(
        kind="paper", slug="laterstub", title="Wetland Birds Across Alpine Valleys"
    ).id
    attempts: list[int] = []

    def fail_merge(_store: Store, *, duplicate_ref_id: int, **_kwargs: Any) -> None:
        attempts.append(duplicate_ref_id)
        raise RuntimeError("merge failed")

    monkeypatch.setattr(dedup, "merge_duplicate", fail_merge)
    reconcile_by_title_similarity(store, dry_run=False, limit=1)
    first_attempt = _reconcile_at(store, failed)
    assert first_attempt is not None
    assert _reconcile_sig(store, failed) is None

    reconcile_by_title_similarity(store, dry_run=False, limit=1)
    assert attempts == [failed]
    assert _reconcile_sig(store, later) is not None

    reconcile_by_title_similarity(store, dry_run=False, limit=1)
    assert attempts == [failed, failed]
    retry_attempt = _reconcile_at(store, failed)
    assert retry_attempt is not None and retry_attempt > first_attempt
    assert _reconcile_sig(store, failed) is None


def test_reconcile_recompares_stub_after_its_match_inputs_change(
    store: Store,
) -> None:
    """td812974: the stamp covers the stub's own title/year/authors, so
    correcting a previously compared stub re-compares it without waiting
    for a held-set change."""
    _held(
        store,
        n=60,
        slug="held60",
        title="Held Paper About Perovskite Widget Annealing",
        year=2021,
    )
    stub = store.insert_ref(
        kind="paper",
        slug="editme",
        title="Stub Title Before Correction About Nothing Held",
        year=2020,
    ).id

    reconcile_by_title_similarity(store, dry_run=False, limit=10)
    before = _reconcile_sig(store, stub)
    assert before is not None

    # The held set is unchanged; only the stub's match inputs moved.
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET title = %s, year = %s WHERE ref_id = %s",
            ("Corrected Stub Title Still About Nothing Held", 2019, stub),
        )
    reconcile_by_title_similarity(store, dry_run=False, limit=10)
    after = _reconcile_sig(store, stub)
    assert after is not None and after != before


def test_reconcile_full_view_recompares_stamped_stubs(store: Store) -> None:
    """td812974: ``pending_only=False`` — the operator's manual review —
    re-compares every stub, including ones the bounded pass already
    stamped against the unchanged held set."""
    _held(
        store,
        n=70,
        slug="held70",
        title="Held Paper About Thermoelectric Widget Films",
        year=2021,
    )
    stub = store.insert_ref(
        kind="paper",
        slug="fullview",
        title="A Stamped Stub About Nothing Held",
        year=2020,
    ).id

    reconcile_by_title_similarity(store, dry_run=False, limit=10)
    at1 = _reconcile_at(store, stub)
    assert at1 is not None

    # The bounded re-run skips the still-current stub.
    reconcile_by_title_similarity(store, dry_run=False, limit=10)
    assert _reconcile_at(store, stub) == at1

    # The full view re-compares and re-stamps it.
    reconcile_by_title_similarity(store, dry_run=False, limit=10, pending_only=False)
    at2 = _reconcile_at(store, stub)
    assert at2 is not None and at2 > at1

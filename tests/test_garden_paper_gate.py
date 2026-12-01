"""The consumer's decision record (gr512124) and the paper identity
gate (gr512125).

DB-backed (``store`` fixture), never prod. Paper bodies are synthetic
word sequences (``w123 w45 …``) — fixtures carry no paper text. The
shapes rebuild what the 2026-10-24 audit found on prod: a title/author
match with ``same_pdf=false`` and no DOI on one side, an SI twin
(``pdf_role='supplement'``, "Supporting Information:" title, ``.s001``
DOI), an arXiv copy against its journal version, and a corrigendum.
"""

from __future__ import annotations

import argparse
import json
import random
import threading
import time
from typing import Any

import pytest
from psycopg.errors import DeadlockDetected

from precis.cli import garden
from precis.embedder import MockEmbedder
from precis.graph.garden import consumer
from precis.graph.garden.apply import (
    AlreadyMerged,
    MergeRefused,
    apply_merge,
    merge_already_done,
    undo_merge,
)
from precis.graph.garden.candidates import GardenCandidate
from precis.graph.garden.consumer import (
    CONSUMER_ACTOR,
    ConsumeReport,
    ConsumerVerdict,
    _hold_for_human,
    consume_proposals,
    review_pending,
)
from precis.graph.garden.paper_gate import (
    NO_EVIDENCE_REASON,
    TEXT_OVERLAP_MIN,
    paper_identity,
)
from precis.graph.garden.proposals import (
    applied_merge_proposal,
    emit_proposal,
    key_block,
    merge_ledger,
    pending_proposal,
    pending_proposals,
    record_human_ruling,
    resolve_proposal,
)
from precis.store import Store

_EMB = MockEmbedder(dim=1024)
_TITLE = "Hydrogen Absorption in Palladium Nanocubes Under Strain"


def _sha(store: Store, ref_id: int) -> str:
    with store.pool.connection() as conn:
        row = conn.execute("SELECT precis_target_sha('ref', %s)", (ref_id,)).fetchone()
    assert row is not None and row[0] is not None
    return str(row[0])


def _words(seed: int, n: int = 600) -> list[str]:
    rng = random.Random(seed)
    return [f"w{rng.randrange(5000)}" for _ in range(n)]


def _paper(
    store: Store,
    slug: str,
    title: str = _TITLE,
    *,
    doi: str | None = None,
    arxiv: str | None = None,
    journal: str | None = None,
    pdf_sha: str | None = None,
    pdf_role: str = "main",
    body: list[str] | None = None,
    given: str = "A.",
) -> int:
    rid = int(
        store.insert_ref(
            kind="paper",
            slug=slug,
            title=title,
            year=2020,
            authors=[{"family": "Smith", "given": given}],
            meta={"journal": journal} if journal else {},
        ).id
    )
    with store.pool.connection() as conn:
        if pdf_sha:
            conn.execute(
                "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
                "size_bytes, storage_path) VALUES (%s, %s, 1, 100, '') "
                "ON CONFLICT (pdf_sha256) DO NOTHING",
                (pdf_sha, pdf_sha),
            )
        conn.execute(
            "UPDATE refs SET pdf_role = %s, pdf_sha256 = %s WHERE ref_id = %s",
            (pdf_role, pdf_sha, rid),
        )
        for kind, value in (("doi", doi), ("arxiv", arxiv)):
            if value:
                conn.execute(
                    "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
                    "VALUES (%s, %s, %s)",
                    (kind, value, rid),
                )
        words = body or []
        for i in range(0, len(words), 60):
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, %s, 'paragraph', %s)",
                (rid, i // 60, " ".join(words[i : i + 60])),
            )
    return rid


def _proposal(
    store: Store,
    winner: int,
    loser: int,
    *,
    detector: str = "paper_identity",
    same_pdf: bool = False,
) -> int:
    """Mirror the real detector's evidence: titles, dois, years,
    first authors (what the digest shows and the ruling answers)."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, title, "
            "  (SELECT array_agg(lower(i.id_value)) FROM ref_identifiers i "
            "   WHERE i.ref_id = r.ref_id AND i.id_kind = 'doi') "
            "FROM refs r WHERE ref_id = ANY(%s)",
            ([winner, loser],),
        ).fetchall()
    info = {
        int(r[0]): (str(r[1] or ""), sorted(str(d) for d in (r[2] or []))) for r in rows
    }
    w_title, w_dois = info[winner]
    l_title, l_dois = info[loser]
    shared = set(w_dois) & set(l_dois)
    rid = emit_proposal(
        store,
        GardenCandidate(
            detector=detector,
            action="merge",
            target_kind="ref",
            target_id=loser,
            other_id=winner,
            title=f"paper identity {winner}↔{loser}",
            evidence={
                "titles": [w_title, l_title],
                "doi": "same"
                if shared
                else ("missing" if not (w_dois and l_dois) else "differs"),
                "dois": [w_dois, l_dois],
                "years": [2020, 2020],
                "first_authors": ["Smith", "Smith"],
                "same_pdf": same_pdf,
            },
            payload={
                "loser": loser,
                "winner": winner,
                "kind": "paper",
                "shas": {
                    str(loser): _sha(store, loser),
                    str(winner): _sha(store, winner),
                },
            },
        ),
        rationale="Identical title and same first author",
        model="cedar",
    )
    assert rid is not None
    return rid


def _rule(store: Store, review_id: int) -> None:
    prop = pending_proposal(store, review_id)
    if prop is None:
        prop = applied_merge_proposal(store, review_id)
    assert prop is not None
    record_human_ruling(store, prop, actor="reto", why="checked identity")


class _Judge:
    def __init__(self, verdict: str = "approve", reason: str = "") -> None:
        self.verdict, self.reason = verdict, reason
        self.seen: list[int] = []

    def __call__(self, _store: Store, prop: Any) -> ConsumerVerdict:
        self.seen.append(prop.review_id)
        return ConsumerVerdict(
            verdict=self.verdict, reason=self.reason, why="judged", model="opus"
        )


def _decisions(store: Store, review_id: int) -> list[dict[str, Any]]:
    """Every row resolving ``review_id``: actor, verdict, model + garden."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT actor, verdict, model, note FROM reviews "
            "WHERE note LIKE %s ORDER BY review_id",
            (f'%"resolves": {review_id}, %',),
        ).fetchall()
    return [
        {"actor": a, "verdict": v, "model": m, **json.loads(n)["garden"]}
        for a, v, m, n in rows
    ]


def _held(
    store: Store,
    review_id: int,
    reason: str = NO_EVIDENCE_REASON,
    identity: dict[str, Any] | None = None,
) -> None:
    """Record the decision hold a live consumer pass would have left
    (``garden accept`` only rules decision holds)."""
    prop = next(p for p in pending_proposals(store) if p.review_id == review_id)
    consumer._hold_for_human(store, prop, reason=reason, why=reason, identity=identity)


def _holds(store: Store, review_id: int) -> list[dict[str, Any]]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT note FROM reviews WHERE actor = %s AND note LIKE %s",
            (CONSUMER_ACTOR, '%"garden_review"%'),
        ).fetchall()
    out = [json.loads(n)["garden_review"] for (n,) in rows]
    return [g for g in out if g.get("proposal") == review_id]


def _live(store: Store, ref_id: int) -> bool:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT retired_at IS NULL FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    return bool(row and row[0])


# ── gr512124: one decision row per decided proposal ─────────────────────────


class TestDecisionRecord:
    def test_applied_merge_leaves_exactly_one_applied_row(self, store: Store) -> None:
        a = int(store.insert_ref(kind="concept", slug=None, title="band gap").id)
        b = int(store.insert_ref(kind="concept", slug=None, title="band-gap").id)
        for rid in (a, b):
            cid = store.chunks.upsert_card_combined(rid, "band gap")
            with store.pool.connection() as conn:
                conn.execute(
                    "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, "
                    "status, attempts) VALUES (%s, 'bge-m3', %s, 'ok', 1)",
                    (cid, _EMB.embed_one("band gap")),
                )
        review_id = emit_proposal(
            store,
            GardenCandidate(
                detector="dup_pair",
                action="merge",
                target_kind="ref",
                target_id=b,
                other_id=a,
                title="dup pair concept",
                evidence={"kind": "concept", "distance": 0.0},
                payload={
                    "loser": b,
                    "winner": a,
                    "kind": "concept",
                    "shas": {str(a): _sha(store, a), str(b): _sha(store, b)},
                },
            ),
            rationale="same term",
        )
        assert review_id is not None
        report = consume_proposals(store, review=_Judge("approve"))
        assert report.applied == 1
        (row,) = _decisions(store, review_id)
        assert (row["actor"], row["verdict"], row["model"]) == (
            CONSUMER_ACTOR,
            "approved",
            "opus",
        )
        assert row["outcome"] == "applied"
        assert (row["resolves"], row["loser"], row["winner"]) == (review_id, b, a)
        assert row["applied"] == report.merges[0]
        assert row["evidence"] == {"kind": "concept", "distance": 0.0}
        assert (row["why"], row["by_model"], row["detector"]) == (
            "judged",
            "opus",
            "dup_pair",
        )
        # A second pass decides nothing more.
        consume_proposals(store, review=_Judge("approve"))
        assert len(_decisions(store, review_id)) == 1

    def test_rejected_merge_row_names_the_pair_and_evidence(self, store: Store) -> None:
        a = int(store.insert_ref(kind="concept", slug=None, title="unit cost").id)
        b = int(store.insert_ref(kind="concept", slug=None, title="cost per mass").id)
        review_id = emit_proposal(
            store,
            GardenCandidate(
                detector="dup_pair",
                action="merge",
                target_kind="ref",
                target_id=b,
                other_id=a,
                evidence={"kind": "concept", "distance": 0.2},
                payload={
                    "loser": b,
                    "winner": a,
                    "shas": {str(a): _sha(store, a), str(b): _sha(store, b)},
                },
            ),
            rationale="close",
        )
        assert review_id is not None
        consume_proposals(store, review=_Judge("reject", "specialisation"))
        (row,) = _decisions(store, review_id)
        assert (row["verdict"], row["outcome"], row["reason"]) == (
            "rejected",
            "rejected",
            "specialisation",
        )
        assert (row["loser"], row["winner"], row["model"]) == (b, a, "opus")
        assert row["evidence"] == {"kind": "concept", "distance": 0.2}


# ── gr512125: the paper identity gate ───────────────────────────────────────


class TestPaperGate:
    def test_title_author_only_is_held_not_applied(self, store: Store) -> None:
        """The prod shape: one side has the journal DOI, the other none,
        different PDFs, different bodies, and only the surname agrees."""
        w = _paper(
            store,
            "w",
            doi="10.1016/j.x.2026.1",
            journal="Physics Letters A",
            pdf_sha="a" * 64,
            body=_words(1),
        )
        lo = _paper(store, "l", pdf_sha="b" * 64, body=_words(2), given="B.")
        review_id = _proposal(store, w, lo)
        judge = _Judge("approve")
        report = consume_proposals(store, review=judge)
        assert judge.seen == [review_id]
        assert (report.applied, report.held, report.rejected) == (0, 1, 0)
        assert _live(store, lo) and _live(store, w)
        assert [p.review_id for p in pending_proposals(store)] == [review_id]
        (hold,) = _holds(store, review_id)
        assert hold["held"] == NO_EVIDENCE_REASON
        assert hold["identity"]["positive"] == []
        consume_proposals(store, review=judge)
        assert judge.seen == [review_id] and len(_holds(store, review_id)) == 1

    def test_same_pdf_applies(self, store: Store) -> None:
        w = _paper(store, "w", pdf_sha="c" * 64)
        lo = _paper(store, "l", pdf_sha="c" * 64)
        review_id = _proposal(store, w, lo)
        report = consume_proposals(store, review=_Judge("approve"))
        assert report.applied == 1 and not _live(store, lo)
        (row,) = _decisions(store, review_id)
        assert row["identity"]["positive"] == ["same_pdf"]

    def test_body_text_overlap_applies_and_names_the_score(self, store: Store) -> None:
        text = _words(7)
        w = _paper(store, "w", pdf_sha="d" * 64, body=text)
        lo = _paper(
            store, "l", pdf_sha="e" * 64, body=text[:-12] + _words(8, 12), given="B."
        )
        review_id = _proposal(store, w, lo)
        report = consume_proposals(store, review=_Judge("approve"))
        assert report.applied == 1
        (row,) = _decisions(store, review_id)
        ident = row["identity"]
        assert ident["positive"] == ["text_overlap"]
        assert ident["text_overlap"] >= TEXT_OVERLAP_MIN

    def test_partial_overlap_under_the_floor_is_held(self, store: Store) -> None:
        """Half the text shared (a revised version) scores ~0.33."""
        w = _paper(store, "w", body=_words(9))
        lo = _paper(store, "l", body=_words(9)[:300] + _words(10, 300), given="B.")
        _proposal(store, w, lo)
        with store.pool.connection() as conn:
            ident = paper_identity(store, lo, w, conn=conn)
        assert ident.text_overlap is not None
        assert ident.text_overlap < TEXT_OVERLAP_MIN
        assert ident.reason == NO_EVIDENCE_REASON
        report = consume_proposals(store, review=_Judge("approve"))
        assert (report.applied, report.held) == (0, 1)

    @pytest.mark.parametrize(
        "loser_kwargs",
        [
            {"pdf_role": "supplement"},
            {"title": "Supporting Information: " + _TITLE},
            {"doi": "10.1021/acs.est.8b01128.s001"},
        ],
        ids=["pdf_role", "title_marker", "component_doi"],
    )
    def test_supplement_shapes_are_refused(
        self, store: Store, loser_kwargs: dict[str, Any]
    ) -> None:
        w = _paper(store, "w", doi="10.1021/acs.est.8b01128", pdf_sha="f" * 64)
        lo = _paper(store, "l", pdf_sha="f" * 64, **loser_kwargs)  # same PDF even
        review_id = _proposal(store, w, lo)
        judge = _Judge("approve")
        report = consume_proposals(store, review=judge)
        assert judge.seen == [] and report.applied == 0
        (row,) = _decisions(store, review_id)
        assert (row["verdict"], row["reason"]) == ("rejected", "supplement")
        assert _live(store, lo)

    @pytest.mark.parametrize(
        ("winner_kwargs", "loser_kwargs"),
        [
            # prod review 8504: the arXiv copy carries the journal
            # copied from its published version, on BOTH sides
            (
                {"journal": "Neural Information Processing Systems"},
                {
                    "journal": "Neural Information Processing Systems",
                    "arxiv": "1310.4546",
                },
            ),
            # arXiv copy (identifier only) vs the journal version
            (
                {"journal": "Neural Information Processing Systems"},
                {"arxiv": "1310.4546"},
            ),
            # preprint-server DOI vs a journal DOI
            (
                {"doi": "10.1016/j.jcp.2026.115240"},
                {"doi": "10.48550/arxiv.2601.05050"},
            ),
        ],
        ids=[
            "prod_8504_copied_journal",
            "arxiv_vs_journal",
            "preprint_doi_vs_journal_doi",
        ],
    )
    def test_version_pairs_are_refused(
        self,
        store: Store,
        winner_kwargs: dict[str, Any],
        loser_kwargs: dict[str, Any],
    ) -> None:
        """Refused even with identical body text — a near-identical
        preprint is still a distinct record."""
        text = _words(11)
        w = _paper(store, "w", body=text, **winner_kwargs)
        lo = _paper(store, "l", body=text, **loser_kwargs)
        review_id = _proposal(store, w, lo)
        judge = _Judge("approve")
        consume_proposals(store, review=judge)
        assert judge.seen == []
        (row,) = _decisions(store, review_id)
        assert (row["verdict"], row["reason"]) == ("rejected", "version_pair")
        assert _live(store, lo)

    @pytest.mark.parametrize(
        ("winner_kwargs", "loser_kwargs", "held"),
        [
            # two venues, same text, no shared DOI/PDF: ambiguous
            (
                {"journal": "Physical Review B"},
                {"journal": "Physical Review Letters"},
                "venue_differs",
            ),
            # prod 8427 shape: arXiv DOI on one side, nothing on the other
            ({}, {"doi": "10.48550/arxiv.2603.29152"}, "version_unclear"),
        ],
        ids=["venues_differ", "preprint_vs_bare"],
    )
    def test_ambiguous_pairs_are_held_not_closed(
        self,
        store: Store,
        winner_kwargs: dict[str, Any],
        loser_kwargs: dict[str, Any],
        held: str,
    ) -> None:
        """A rejected key stays closed while the target is unchanged, so
        an ambiguous verdict holds for a human instead."""
        text = _words(12)
        w = _paper(store, "w", body=text, **winner_kwargs)
        lo = _paper(store, "l", body=text, **loser_kwargs)
        review_id = _proposal(store, w, lo)
        judge = _Judge("approve")
        report = consume_proposals(store, review=judge)
        assert judge.seen == [review_id] and (report.held, report.rejected) == (1, 0)
        assert _decisions(store, review_id) == []
        assert [p.review_id for p in pending_proposals(store)] == [review_id]
        (hold,) = _holds(store, review_id)
        assert hold["held"] == held

    @pytest.mark.parametrize(
        ("winner_journal", "loser_journal"),
        [
            ("Phys. Rev. B", "Physical Review B"),
            ("J. Chem. Phys.", "The Journal of Chemical Physics"),
        ],
    )
    def test_same_pdf_wins_over_a_journal_abbreviation(
        self, store: Store, winner_journal: str, loser_journal: str
    ) -> None:
        w = _paper(store, "w", journal=winner_journal, pdf_sha="9" * 64)
        lo = _paper(store, "l", journal=loser_journal, pdf_sha="9" * 64)
        review_id = _proposal(store, w, lo)
        report = consume_proposals(store, review=_Judge("approve"))
        assert report.applied == 1 and not _live(store, lo)
        (row,) = _decisions(store, review_id)
        assert row["identity"]["positive"] == ["same_pdf"]

    def test_same_pdf_wins_over_different_journal_strings(self, store: Store) -> None:
        """Byte-identical PDFs are one document whatever the venue
        strings say — never refused, never held on the venue."""
        w = _paper(store, "w", journal="Phys. Rev. B", pdf_sha="8" * 64)
        lo = _paper(store, "l", journal="Physical Review Letters", pdf_sha="8" * 64)
        assert paper_identity(store, lo, w).passes

    def test_abbreviated_venue_with_text_overlap_applies(self, store: Store) -> None:
        text = _words(13)
        w = _paper(store, "w", journal="J. Chem. Phys.", body=text)
        lo = _paper(
            store, "l", journal="The Journal of Chemical Physics", body=text, given="B."
        )
        ident = paper_identity(store, lo, w)
        assert ident.passes and ident.positive == ["text_overlap"]

    def test_missing_endpoint_is_target_gone(self, store: Store) -> None:
        w = _paper(store, "w")
        ident = paper_identity(store, 2_000_000_000, w)
        assert (ident.refused, ident.passes) == ("target_gone", False)

    def test_corrigendum_title_is_refused(self, store: Store) -> None:
        w = _paper(store, "w", pdf_sha="g" * 64)
        lo = _paper(store, "l", "Corrigendum: " + _TITLE, pdf_sha="g" * 64)
        review_id = _proposal(store, w, lo)
        consume_proposals(store, review=_Judge("approve"))
        (row,) = _decisions(store, review_id)
        assert (row["verdict"], row["reason"]) == ("rejected", "corrigendum")

    def test_corrects_edge_is_refused(self, store: Store) -> None:
        w = _paper(store, "w", pdf_sha="h" * 64)
        lo = _paper(store, "l", pdf_sha="h" * 64)
        store.add_link(src_ref_id=lo, dst_ref_id=w, relation="corrects")
        review_id = _proposal(store, w, lo)
        consume_proposals(store, review=_Judge("approve"))
        (row,) = _decisions(store, review_id)
        assert (row["verdict"], row["reason"]) == ("rejected", "corrigendum")

    def test_apply_door_regates_inside_the_transaction(self, store: Store) -> None:
        """The machine door refuses a title-only pair even when called
        directly; a human applying by hand (no gate) is not refused."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l", given="B.")
        review_id = _proposal(store, w, lo)
        with pytest.raises(MergeRefused) as exc:
            apply_merge(
                store,
                lo,
                w,
                actor=CONSUMER_ACTOR,
                review_id=review_id,
                identity_gate=True,
            )
        assert exc.value.reason == NO_EVIDENCE_REASON
        assert _live(store, lo) and _decisions(store, review_id) == []
        apply_merge(store, lo, w, actor="reto", review_id=review_id)
        assert not _live(store, lo)

    def test_human_ruling_survives_a_later_body_fetch(self, store: Store) -> None:
        """gr815299: a fetch that adds a body to the winner moves its sha;
        the machine door calls that stale, a human ruling re-checks live."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', 'fetched later')",
                (w,),
            )
        with pytest.raises(MergeRefused) as exc:
            apply_merge(store, lo, w, actor="reto", review_id=review_id)
        assert exc.value.reason == "stale"
        other = _paper(store, "other")
        other_review = _proposal(store, other, lo)
        _rule(store, other_review)
        with pytest.raises(MergeRefused, match="ruling_required"):
            apply_merge(
                store, lo, w, actor="reto", review_id=review_id, human_ruling=True
            )
        assert _live(store, lo) and _decisions(store, review_id) == []
        _rule(store, review_id)
        apply_merge(store, lo, w, actor="reto", review_id=review_id, human_ruling=True)
        assert not _live(store, lo)

    def test_merge_already_done_sees_either_direction(self, store: Store) -> None:
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        assert not merge_already_done(store, lo, w)
        apply_merge(store, lo, w, actor="reto")
        assert merge_already_done(store, lo, w)
        assert merge_already_done(store, w, lo)

    def test_non_paper_merges_are_not_gated(self, store: Store) -> None:
        a = int(store.insert_ref(kind="concept", slug=None, title="x").id)
        b = int(store.insert_ref(kind="concept", slug=None, title="y").id)
        prop = _proposal(store, a, b, detector="dup_pair")
        judge = _Judge("reject", "distinct_terms")
        report = consume_proposals(store, review=judge)
        assert judge.seen == [prop] and report.held == 0

    def test_apply_time_hold_is_held_not_closed(self, store: Store) -> None:
        """The pre-model gate passes on text overlap; while the model
        judges, an enrichment pass files an arXiv id on the loser (not
        part of the ref sha, so the pins still hold). The
        in-transaction gate now sees a preprint id against a bare side —
        held like the pre-model path, not closed."""
        text = _words(14)
        w = _paper(store, "w", body=text)
        lo = _paper(store, "l", body=text, given="B.")
        review_id = _proposal(store, w, lo)

        def _judge_while_enriched(s: Store, prop: Any) -> ConsumerVerdict:
            with s.pool.connection() as conn:
                conn.execute(
                    "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
                    "VALUES ('arxiv', '2601.00001', %s)",
                    (lo,),
                )
            return ConsumerVerdict(verdict="approve", why="judged", model="opus")

        report = consume_proposals(store, review=_judge_while_enriched)
        assert (report.applied, report.held, report.rejected) == (0, 1, 0)
        assert _live(store, lo) and _decisions(store, review_id) == []
        (hold,) = _holds(store, review_id)
        assert hold["held"] == "version_unclear"
        assert hold["identity"]["hold"] == "version_unclear"


def _legacy_paper_hold(store: Store, winner: int, loser: int) -> int:
    review_id = _proposal(store, winner, loser)
    proposal = pending_proposal(store, review_id)
    assert proposal is not None
    _hold_for_human(
        store, proposal, reason=NO_EVIDENCE_REASON, why="old hold", identity=None
    )
    return review_id


@pytest.mark.parametrize("same_pdf", [False, True])
def test_legacy_clear_hold_applies_and_preserves_loser_doi(
    store: Store, same_pdf: bool
) -> None:
    doi = "10.1234/legacy-hold"
    pdf = "3" * 64 if same_pdf else None
    winner = _paper(store, "winner", pdf_sha=pdf)
    loser = _paper(
        store, "loser", doi=doi, pdf_sha=pdf, given="B." if same_pdf else "A."
    )
    review_id = _legacy_paper_hold(store, winner, loser)
    judge = _Judge("reject")
    report = ConsumeReport()
    # The durable hold is found even outside the recent proposals scan.
    review_pending(store, [], report, review=judge, limit=1)
    assert judge.seen == []
    assert (report.applied, report.held) == (1, 0)
    (row,) = _decisions(store, review_id)
    assert row["identity"]["positive"] == [
        "same_pdf" if same_pdf else "same_bibliography"
    ]

    def owner() -> int:
        with store.pool.connection() as conn:
            current = conn.execute(
                "SELECT ref_id FROM ref_identifiers WHERE id_kind = 'doi' AND id_value = %s",
                (doi,),
            ).fetchone()
        assert current is not None
        return int(current[0])

    assert owner() == winner
    undo_merge(store, report.merges[0])
    assert owner() == loser


@pytest.mark.parametrize("change_loser", [False, True])
def test_legacy_hold_rejects_drift_on_either_endpoint(
    store: Store, change_loser: bool
) -> None:
    winner = _paper(store, "winner")
    loser = _paper(store, "loser")
    review_id = _legacy_paper_hold(store, winner, loser)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET title = 'Different paper' WHERE ref_id = %s",
            (loser if change_loser else winner,),
        )
    judge = _Judge()
    report = consume_proposals(store, review=judge)
    assert judge.seen == []
    assert (report.applied, report.rejected, report.digest_todo) == (0, 1, None)
    (row,) = _decisions(store, review_id)
    assert row["reason"] == "stale"


def test_ambiguous_legacy_hold_digest_carries_reject_recommendation(
    store: Store,
) -> None:
    winner = _paper(store, "winner")
    loser = _paper(store, "loser", given="B.")
    review_id = _legacy_paper_hold(store, winner, loser)
    judge = _Judge("reject", "insufficient_evidence")
    report = consume_proposals(store, review=judge)
    assert judge.seen == [review_id]
    assert (report.applied, report.rejected, report.held) == (0, 0, 1)
    assert report.digest_todo is not None
    assert pending_proposal(store, review_id) is not None
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s", (report.digest_todo,)
        ).fetchall()
    body = "\n".join(str(row[0]) for row in rows)
    assert "recommend: reject" in body
    assert "get(kind='paper'" in body
    consume_proposals(store, review=judge)
    assert judge.seen == [review_id]


# ── gr815299: a human ruling re-checks live evidence ────────────────────────


class TestHumanRuledAccept:
    """``precis garden accept`` on a held merge: the sha pins moved on a
    later fetch, the identity evidence did not — so the apply door
    re-checks that instead (gr815299)."""

    def test_accept_applies_a_held_merge_past_a_later_body_fetch(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The prod shape: an October paper_identity hold, a November
        body fetch on the winner, then the ruling — applied, not stale."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', 'fetched later')",
                (w,),
            )
        garden._accept(
            argparse.Namespace(
                review_id=str(review_id), by="reto", why="12a yes. merge."
            ),
            store,
        )
        assert f"merged ref {lo} into {w}" in capsys.readouterr().out
        assert not _live(store, lo)
        (row,) = _decisions(store, review_id)
        assert (row["verdict"], row["outcome"]) == ("approved", "applied")
        # The decision names the identity evidence it re-checked live.
        assert "identity" in row

    def test_accept_closes_a_pair_already_merged(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Reviews 18177/26924: the winner already folded into the loser
        — the pair is one paper, so the review closes, not refuses."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        apply_merge(store, w, lo, actor="reto")  # winner → loser
        garden._accept(
            argparse.Namespace(
                review_id=str(review_id), by="reto", why="dup already folded"
            ),
            store,
        )
        assert "already resolve to one live ref" in capsys.readouterr().out
        (row,) = _decisions(store, review_id)
        assert (row["verdict"], row["outcome"]) == ("approved", "already_merged")

    def test_already_done_follows_the_chain_to_a_live_survivor(
        self, store: Store
    ) -> None:
        """A pair whose endpoints resolve through merge chains to the
        same live paper is done; a pointer dead-ending on a retired ref
        is not."""
        w2 = _paper(store, "w2", doi="10.1/chain")
        w = _paper(store, "w")
        lo = _paper(store, "l")
        apply_merge(store, lo, w, actor="reto")  # lo → w
        apply_merge(store, w, w2, actor="reto")  # w → w2, so lo → w → w2
        assert merge_already_done(store, lo, w)
        dead = _paper(store, "dead")
        stub = _paper(store, "stub")
        store.update_ref(stub, meta_patch={"superseded_by": dead})
        store.retire_ref(stub)
        store.retire_ref(dead)
        assert not merge_already_done(store, stub, dead)

    def test_already_done_checks_both_chains_and_handle_kinds(
        self, store: Store
    ) -> None:
        survivor = _paper(store, "survivor")
        a, b, x, y = [_paper(store, name) for name in ("a", "b", "x", "y")]
        for ref, target in ((a, x), (b, y), (x, survivor), (y, survivor)):
            store.update_ref(ref, meta_patch={"superseded_by": f"pa{target}"})
            store.retire_ref(ref)
        assert merge_already_done(store, a, b)
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET meta = jsonb_set(meta, '{superseded_by}', to_jsonb(%s::text)) "
                "WHERE ref_id = %s",
                (f"me{survivor}", y),
            )
        assert not merge_already_done(store, a, b)

    def test_accept_refuses_when_the_evidence_turned(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A pair that drifted into a refused shape since the ruling's
        evidence still refuses — the refusal names reject as the next
        step, retryable so the key stays open, and the proposal stays
        pending."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        store.update_ref(lo, title="Corrigendum: " + _TITLE)
        with pytest.raises(SystemExit) as exc:
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
                store,
            )
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "corrigendum" in err and f"garden reject {review_id}" in err
        assert "retryable" in err
        assert _live(store, lo) and _live(store, w)
        assert [p.review_id for p in pending_proposals(store)] == [review_id]

    def test_accept_refuses_when_the_title_the_ruling_rested_on_changed(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The title is the identity evidence (no shared DOI/PDF): an
        unrelated title change since the ruling refuses evidence_changed
        even though the gate only holds (review td816400)."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        store.update_ref(lo, title="Zeolite Frameworks for Carbon Capture")
        with pytest.raises(SystemExit) as exc:
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
                store,
            )
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "evidence_changed" in err and f"garden reject {review_id}" in err
        assert "retryable" in err
        assert _live(store, lo) and _live(store, w)
        assert [p.review_id for p in pending_proposals(store)] == [review_id]

    def test_accept_refuses_when_both_titles_are_replaced(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The evidence kinds still hold — the live titles match each
        other — but both titles are a different pair than the ruling
        answered: the papers under the ruling changed (review td816400)."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        new_title = "Zeolite Frameworks for Carbon Capture"
        store.update_ref(w, title=new_title)
        store.update_ref(lo, title=new_title)
        with pytest.raises(SystemExit) as exc:
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
                store,
            )
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "evidence_changed" in err and "title" in err
        assert _live(store, lo) and _live(store, w)
        assert [p.review_id for p in pending_proposals(store)] == [review_id]

    def test_accept_refuses_when_the_recorded_doi_is_replaced(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The ruling saw one DOI on the winner; a fetch now carries a
        different one — the recorded value the ruling answered is gone,
        and the identical titles alone are not the ruling's evidence
        (review td816400)."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE ref_identifiers SET id_value = '10.1/xyz' "
                "WHERE ref_id = %s AND id_kind = 'doi'",
                (w,),
            )
        with pytest.raises(SystemExit) as exc:
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
                store,
            )
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "evidence_changed" in err and "10.1/abc" in err
        assert _live(store, lo) and _live(store, w)
        assert [p.review_id for p in pending_proposals(store)] == [review_id]

    def test_accept_refuses_when_a_conflicting_journal_doi_appears(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """One side had no DOI at the ruling; a fetch now gives each
        side its own published DOI — the pair reads as two records."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
                "VALUES ('doi', '10.1000/other', %s)",
                (lo,),
            )
        with pytest.raises(SystemExit) as exc:
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
                store,
            )
        assert exc.value.code == 2
        assert "evidence_changed" in capsys.readouterr().err
        assert _live(store, lo) and _live(store, w)

    def test_accept_refuses_when_the_recorded_positive_evidence_is_gone(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The hold recorded a byte-identical PDF as positive evidence;
        one side's PDF changed since — the ruling answered evidence
        that no longer holds."""
        w = _paper(store, "w", pdf_sha="pdf-shared")
        lo = _paper(store, "l", pdf_sha="pdf-shared")
        review_id = _proposal(store, w, lo)
        _held(store, review_id, identity={"positive": ["same_pdf"], "hold": None})
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
                "size_bytes, storage_path) VALUES ('pdf-other', 'pdf-other', "
                "1, 100, '') ON CONFLICT (pdf_sha256) DO NOTHING"
            )
            conn.execute(
                "UPDATE refs SET pdf_sha256 = 'pdf-other' WHERE ref_id = %s", (lo,)
            )
        with pytest.raises(SystemExit) as exc:
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
                store,
            )
        assert exc.value.code == 2
        assert "evidence_changed" in capsys.readouterr().err
        assert _live(store, lo) and _live(store, w)

    @pytest.mark.parametrize(
        ("year", "surname", "refusal"),
        [(2023, "Smith", "publication years"), (2020, "Jones", "first-author")],
    )
    def test_accept_rechecks_title_based_compatibility(
        self,
        store: Store,
        capsys: pytest.CaptureFixture[str],
        year: int,
        surname: str,
        refusal: str,
    ) -> None:
        w = _paper(store, "w")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET year = %s, authors = %s::jsonb WHERE ref_id = %s",
                (year, json.dumps([{"family": surname}]), lo),
            )
        with pytest.raises(SystemExit):
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why=None), store
            )
        err = capsys.readouterr().err
        assert "evidence_changed" in err and refusal in err
        assert _live(store, lo)

    @pytest.mark.parametrize("source", ["proposal", "applied"])
    def test_accept_rechecks_pdf_evidence_beyond_the_hold(
        self, store: Store, capsys: pytest.CaptureFixture[str], source: str
    ) -> None:
        w = _paper(store, "w", pdf_sha="pdf-shared")
        lo = _paper(store, "l", pdf_sha="pdf-shared")
        review_id = _proposal(store, w, lo, same_pdf=source == "proposal")
        if source == "applied":
            applied = apply_merge(
                store, lo, w, actor="machine", review_id=review_id, identity_gate=True
            )
            undo_merge(store, applied.merge_id)
        else:
            _held(store, review_id)
        with store.pool.connection() as conn:
            conn.execute("UPDATE refs SET pdf_sha256 = NULL WHERE ref_id = %s", (lo,))
        with pytest.raises(SystemExit):
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why=None), store
            )
        err = capsys.readouterr().err
        assert "evidence_changed" in err and "same_pdf" in err
        assert _live(store, lo)
        if source == "applied":
            assert f"garden accept {review_id}" in err
            assert "garden reject" not in err
            assert len(_decisions(store, review_id)) == 1

    @pytest.mark.parametrize("rejected", [False, True])
    def test_reapply_checks_for_a_newer_decision_inside_apply(
        self, store: Store, rejected: bool
    ) -> None:
        w = _paper(store, "w")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        applied = apply_merge(store, lo, w, actor="reto", review_id=review_id)
        undo_merge(store, applied.merge_id)
        assert applied_merge_proposal(store, review_id) is not None
        _rule(store, review_id)
        newer = _proposal(store, w, lo)
        assert newer != review_id
        if rejected:
            assert resolve_proposal(store, newer, actor="reto", verdict="rejected")
        assert applied_merge_proposal(store, review_id) is None
        with pytest.raises(MergeRefused, match="retry_changed"):
            apply_merge(
                store,
                lo,
                w,
                actor="reto",
                review_id=review_id,
                human_ruling=True,
                reapply=True,
            )
        assert _live(store, lo)
        assert len(_decisions(store, review_id)) == 1
        assert [p.review_id for p in pending_proposals(store)] == (
            [] if rejected else [newer]
        )

    def test_accept_applies_a_body_fetch_even_with_recorded_title_evidence(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The other drift direction: a body arrives on the winner and
        the ruling rested on the identical title — content-only drift,
        applies."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
                "VALUES (%s, 0, 'paragraph', 'fetched later')",
                (w,),
            )
        garden._accept(
            argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
            store,
        )
        assert f"merged ref {lo} into {w}" in capsys.readouterr().out
        assert not _live(store, lo)

    def test_apply_merge_close_if_merged_closes_under_the_locks(
        self, store: Store
    ) -> None:
        """The close-or-apply decision rides the apply door's endpoint
        locks: no window where a raced merge retires an endpoint and
        leaves the review pending (review td816400)."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        apply_merge(store, lo, w, actor="reto")
        with pytest.raises(MergeRefused, match="ruling_required"):
            apply_merge(
                store,
                lo,
                w,
                actor="reto",
                review_id=review_id,
                human_ruling=True,
                close_if_merged=True,
            )
        assert _decisions(store, review_id) == []
        _rule(store, review_id)
        other = _paper(store, "other")
        apply_merge(store, other, w, actor="reto")
        with pytest.raises(MergeRefused, match="proposal_mismatch"):
            apply_merge(
                store,
                lo,
                other,
                actor="reto",
                review_id=review_id,
                human_ruling=True,
                close_if_merged=True,
            )
        assert _decisions(store, review_id) == []
        rec = apply_merge(
            store,
            lo,
            w,
            actor="reto",
            review_id=review_id,
            human_ruling=True,
            close_if_merged=True,
        )
        assert isinstance(rec, AlreadyMerged)
        (row,) = _decisions(store, review_id)
        assert (row["verdict"], row["outcome"]) == ("approved", "already_merged")

    def test_accept_reapplies_a_merge_undo_reversed(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Reviews 8742/9127/9253/12417: undo_merge restored the refs
        but left the terminal verdict; accepting again re-applies under
        a fresh verdict row, both rulings preserved."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        garden._accept(
            argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
            store,
        )
        capsys.readouterr()
        (first,) = _decisions(store, review_id)
        undo_merge(store, first["applied"])
        assert _live(store, lo)
        garden._accept(
            argparse.Namespace(review_id=str(review_id), by="reto", why="still one"),
            store,
        )
        assert "re-merged" in capsys.readouterr().out
        assert not _live(store, lo)
        rows = _decisions(store, review_id)
        assert len(rows) == 2
        assert rows[0]["applied"] != rows[1]["applied"]
        assert all(r["outcome"] == "applied" for r in rows)
        assert all(str(r["applied"]).startswith("garden-merge:") for r in rows)
        with store.pool.connection() as conn:
            n = conn.execute(
                "SELECT count(*) FROM reviews WHERE note LIKE %s",
                (f'%"garden_ruling"%"proposal": {review_id}%',),
            ).fetchone()
        assert n is not None
        assert int(n[0]) == 2

    def test_accept_on_a_still_applied_merge_reports_it(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A retry with the merge still applied is a no-op with a
        message — no second ruling, no error."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        garden._accept(
            argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
            store,
        )
        capsys.readouterr()
        garden._accept(
            argparse.Namespace(review_id=str(review_id), by="reto", why="again"),
            store,
        )
        assert "already applied" in capsys.readouterr().out
        assert not _live(store, lo)
        with store.pool.connection() as conn:
            n = conn.execute(
                "SELECT count(*) FROM reviews WHERE note LIKE %s",
                (f'%"garden_ruling"%"proposal": {review_id}%',),
            ).fetchone()
        assert n is not None
        assert int(n[0]) == 1

    def test_a_non_paper_merge_keeps_its_sha_pins(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The ruling exception is scoped to papers: a non-paper merge
        under a human ruling still refuses stale on drift."""
        a = int(store.insert_ref(kind="concept", slug=None, title="x").id)
        b = int(store.insert_ref(kind="concept", slug=None, title="y").id)
        review_id = emit_proposal(
            store,
            GardenCandidate(
                detector="dup_pair",
                action="merge",
                target_kind="ref",
                target_id=b,
                other_id=a,
                title="dup pair concept",
                evidence={"kind": "concept"},
                payload={
                    "loser": b,
                    "winner": a,
                    "kind": "concept",
                    "shas": {str(a): _sha(store, a), str(b): _sha(store, b)},
                },
            ),
            rationale="same term",
        )
        assert review_id is not None
        _held(store, review_id, reason="human")
        store.update_ref(b, title="drifted since the proposal")
        with pytest.raises(SystemExit) as exc:
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
                store,
            )
        assert exc.value.code == 2
        assert "stale" in capsys.readouterr().err
        assert _live(store, a) and _live(store, b)

    def test_a_ruled_dup_pair_merge_rechecks_the_floor_not_the_gate(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A dup_pair proposal asked the duplicate question, not the
        paper-identity one: the pair's titles legitimately differ, so
        the paper gate would misread them as evidence_changed. Under a
        human ruling the apply re-runs the dup floor instead — the pair
        still qualifies and merges (review td816400)."""
        w = _paper(store, "w", title="Quantum Dot Solar Cells")
        lo = _paper(store, "l", title="Quantum-Dot Solar Cell Performance")
        # The floor's shared-term leg: the loser is aliased to the
        # winner's title even though its own title differs.
        store.update_ref(lo, meta_patch={"aliases": ["Quantum Dot Solar Cells"]})
        review_id = _proposal(store, w, lo, detector="dup_pair")
        _held(store, review_id, reason="human")
        garden._accept(
            argparse.Namespace(review_id=str(review_id), by="reto", why="dup"),
            store,
        )
        assert f"merged ref {lo} into {w}" in capsys.readouterr().out
        assert not _live(store, lo)
        (row,) = _decisions(store, review_id)
        assert (row["verdict"], row["outcome"]) == ("approved", "applied")
        assert row["identity"] == {"recheck": "dup_pair_qualifies"}

    def test_a_ruled_dup_pair_merge_refuses_when_the_floor_breaks(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The floor re-check decides both ways: a dup_pair pair that no
        longer qualifies — no shared term, no sub-floor embedding —
        refuses as apply_refused naming the dup floor, with reject as
        the retryable next step (review td816400)."""
        w = _paper(store, "w", title="Quantum Dot Solar Cells")
        lo = _paper(store, "l", title="Zeolite Frameworks for Carbon Capture")
        review_id = _proposal(store, w, lo, detector="dup_pair")
        _held(store, review_id, reason="human")
        with pytest.raises(SystemExit) as exc:
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why="dup"),
                store,
            )
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "dup floor" in err and f"garden reject {review_id}" in err
        assert _live(store, w) and _live(store, lo)

    def test_reject_after_an_evidence_refusal_reopens_the_key(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The refusal's named next step must not close the merge key
        for good: the ruled-but-refused proposal records an
        ``apply_refused`` hold, ``garden reject`` on it is retryable, and
        a fresh proposal for the same pair emits (review td816400)."""
        w = _paper(store, "w", doi="10.1/abc")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        # Drift on the winner only — the ruling's recorded DOI is gone.
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE ref_identifiers SET id_value = '10.1/drifted' "
                "WHERE ref_id = %s AND id_kind = 'doi'",
                (w,),
            )
        with pytest.raises(SystemExit):
            garden._accept(
                argparse.Namespace(review_id=str(review_id), by="reto", why="merge"),
                store,
            )
        capsys.readouterr()
        assert any(h["held"] == "apply_refused" for h in _holds(store, review_id))
        garden._reject(
            argparse.Namespace(review_id=str(review_id), by="reto"),
            store,
        )
        assert "retryable" in capsys.readouterr().out
        (row,) = _decisions(store, review_id)
        assert (
            row["verdict"],
            row["reason"],
            row["retryable"],
        ) == ("rejected", "apply_refused", True)
        # The merge key is open: the same pair proposes again.
        assert _proposal(store, w, lo) != review_id

    def test_accept_ignores_identity_seen_only_during_a_refusal(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        w = _paper(store, "w", doi="10.1/abc", pdf_sha="pdf-shared")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        _held(store, review_id)
        args = argparse.Namespace(review_id=str(review_id), by="reto", why="merge")
        with store.tx() as conn:
            conn.execute(
                "UPDATE ref_identifiers SET id_value = '10.1/drifted' "
                "WHERE ref_id = %s AND id_kind = 'doi'",
                (w,),
            )
            conn.execute(
                "UPDATE refs SET pdf_sha256 = 'pdf-shared' WHERE ref_id = %s", (lo,)
            )
        with pytest.raises(SystemExit):
            garden._accept(args, store)
        assert "evidence_changed" in capsys.readouterr().err
        hold = next(h for h in _holds(store, review_id) if h["held"] == "apply_refused")
        assert "same_pdf" in hold["identity"]["positive"]

        with store.tx() as conn:
            conn.execute(
                "UPDATE ref_identifiers SET id_value = '10.1/abc' "
                "WHERE ref_id = %s AND id_kind = 'doi'",
                (w,),
            )
            conn.execute("UPDATE refs SET pdf_sha256 = NULL WHERE ref_id = %s", (lo,))
        garden._accept(args, store)
        assert "merged ref" in capsys.readouterr().out
        assert not _live(store, lo)

    def test_replacement_is_pending_when_its_transaction_started_before_reject(
        self, store: Store
    ) -> None:
        w = _paper(store, "w")
        lo = _paper(store, "l")
        review_id = _proposal(store, w, lo)
        candidate = GardenCandidate(
            detector="paper_identity",
            action="merge",
            target_kind="ref",
            target_id=lo,
            other_id=w,
            title="Replacement paper identity proposal",
            payload={"loser": lo, "winner": w, "kind": "paper"},
        )
        with store.tx() as proposing:
            proposing.execute("SELECT now()")
            rejection = resolve_proposal(
                store,
                review_id,
                actor="reto",
                verdict="rejected",
                extra={"retryable": True},
            )
            assert rejection is not None
            replacement_id = emit_proposal(
                store, candidate, rationale="fresh evidence", conn=proposing
            )
            assert replacement_id is not None
            assert replacement_id > rejection.review_id

        assert pending_proposal(store, review_id) is None
        replacement = pending_proposal(store, replacement_id)
        assert replacement is not None
        assert replacement.at < rejection.at
        assert [p.review_id for p in pending_proposals(store)] == [replacement_id]
        assert key_block(store, "ref", lo, candidate.key) == "pending"
        assert [(entry.review_id, entry.verdict) for entry in merge_ledger(store)] == [
            (replacement_id, "proposed")
        ]


# ── td816400: one ascending pair lock for every merge door ──────────────────


class TestMergePairLockOrder:
    """``apply_merge`` locks the pair ``ORDER BY ref_id FOR UPDATE``; an
    undo that locked the loser first (the higher id) deadlocked against
    it. ``undo_merge`` now probes its record unlocked, then takes the
    same ascending pair lock (review td816400)."""

    def test_proposal_emission_does_not_wait_on_merge_endpoint(
        self, store: Store
    ) -> None:
        x, a, b = [_paper(store, name) for name in ("x", "a", "b")]
        candidate = GardenCandidate(
            detector="paper_identity",
            action="merge",
            target_kind="ref",
            target_id=x,
            other_id=a,
            title="Another merge touching the winner",
            payload={"loser": x, "winner": a, "kind": "paper"},
        )
        with store.tx() as merging, store.tx() as proposing:
            merging.execute(
                "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) ORDER BY ref_id FOR UPDATE",
                ([a, b],),
            )
            proposing.execute("SET LOCAL statement_timeout = '2s'")
            assert emit_proposal(
                store, candidate, rationale="same paper", conn=proposing
            )

    def test_undo_parks_on_the_winner_with_no_loser_lock(self, store: Store) -> None:
        """The winner's id sits below the loser's: an undo waiting on
        the winner holds nothing on the loser — the lock order that
        cannot deadlock against an apply."""
        w = _paper(store, "w", doi="10.1/lock")
        lo = _paper(store, "l")
        assert w < lo
        rec = apply_merge(store, lo, w, actor="reto")
        assert not _live(store, lo)
        errors: list[BaseException] = []

        def undo() -> None:
            try:
                undo_merge(store, rec.merge_id)
            except BaseException as exc:
                errors.append(exc)

        with store.pool.connection() as conn:
            conn.execute("SELECT 1 FROM refs WHERE ref_id = %s FOR UPDATE", (w,))
            worker = threading.Thread(target=undo)
            worker.start()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and worker.is_alive():
                row = conn.execute(
                    "SELECT count(*) FROM pg_locks WHERE NOT granted"
                ).fetchone()
                if row is not None and row[0] > 0:
                    break
                time.sleep(0.05)
            assert worker.is_alive(), "undo did not wait on the winner lock"
            # Parked on the winner, the undo holds nothing on the loser.
            conn.execute("SET LOCAL lock_timeout = '5s'")
            conn.execute("SELECT 1 FROM refs WHERE ref_id = %s FOR UPDATE", (lo,))
            conn.commit()
        worker.join(30)
        assert not worker.is_alive()
        assert errors == []
        assert _live(store, lo)

    def test_apply_and_undo_on_the_pair_do_not_deadlock(self, store: Store) -> None:
        """Both doors raced on the same pair while a third transaction
        holds the winner: each parks on the lower id, then finishes —
        whichever loses the race sees a clean state, never a deadlock."""
        w = _paper(store, "w", doi="10.1/race")
        lo = _paper(store, "l")
        assert w < lo

        def race_once(merge_id: str) -> list[BaseException]:
            """Park apply and undo on the winner lock, release, join."""
            errors: list[BaseException] = []

            def apply_again() -> None:
                try:
                    apply_merge(store, lo, w, actor="reto")
                except BaseException as exc:
                    errors.append(exc)

            def undo_again() -> None:
                try:
                    undo_merge(store, merge_id)
                except BaseException as exc:
                    errors.append(exc)

            with store.pool.connection() as conn:
                conn.execute("SELECT 1 FROM refs WHERE ref_id = %s FOR UPDATE", (w,))
                workers = [
                    threading.Thread(target=f) for f in (apply_again, undo_again)
                ]
                for t in workers:
                    t.start()
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline and all(
                    t.is_alive() for t in workers
                ):
                    row = conn.execute(
                        "SELECT count(*) FROM pg_locks l JOIN pg_class c "
                        "ON l.relation = c.oid "
                        "WHERE NOT l.granted AND c.relname = 'refs'"
                    ).fetchone()
                    if row is not None and int(row[0]) >= 2:
                        break
                    time.sleep(0.05)
                conn.commit()
            for t in workers:
                t.join(30)
            assert not any(t.is_alive() for t in workers)
            return errors

        for _ in range(3):
            if _live(store, lo):
                merge_id = apply_merge(store, lo, w, actor="reto").merge_id
            else:
                with store.pool.connection() as conn:
                    row = conn.execute(
                        "SELECT meta->'garden_merge'->>'merge_id' FROM refs "
                        "WHERE ref_id = %s",
                        (lo,),
                    ).fetchone()
                assert row is not None and row[0]
                merge_id = str(row[0])
            for e in race_once(merge_id):
                assert not isinstance(e, DeadlockDetected)


# ── gr548654: a merge carries the only body to the survivor ─────────────────


def _body_ords(store: Store, ref_id: int) -> list[int]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ord FROM chunks WHERE ref_id = %s AND ord >= 0 "
            "  AND retired_at IS NULL ORDER BY ord",
            (ref_id,),
        ).fetchall()
    return [int(r[0]) for r in rows]


def _pdf_of(store: Store, ref_id: int) -> str | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT pdf_sha256 FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    return row[0] if row else None


class TestMergeCarriesBody:
    def test_bodyless_winner_takes_the_losers_body_and_pdf(self, store: Store) -> None:
        w = _paper(store, "w", doi="10.1/carry")
        lo = _paper(store, "l", pdf_sha="a" * 64, body=_words(21, 600))
        other = _paper(store, "o", "Unrelated Citing Paper")
        anchored = store.add_link(
            src_ref_id=other, dst_ref_id=lo, relation="related-to", dst_pos=3
        )
        review_id = _proposal(store, w, lo)
        assert _body_ords(store, w) == [] and len(_body_ords(store, lo)) == 10

        apply_merge(store, lo, w, actor="reto", review_id=review_id)

        assert _body_ords(store, w) == list(range(10))
        assert _body_ords(store, lo) == []
        assert _pdf_of(store, w) == "a" * 64 and _pdf_of(store, lo) is None
        assert not _live(store, lo)
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT l.dst_ref_id, c.ref_id, c.ord FROM links l "
                "JOIN chunks c ON c.chunk_id = l.dst_chunk_id "
                "WHERE l.link_id = %s",
                (anchored.id,),
            ).fetchone()
            meta = conn.execute(
                "SELECT meta FROM refs WHERE ref_id = %s", (lo,)
            ).fetchone()
        assert row == (w, w, 3)
        assert meta is not None
        assert meta[0]["garden_merge"]["body_moved"] == ["pdf", "body"]
        assert meta[0]["superseded_by"] == w
        (decision,) = _decisions(store, review_id)
        assert decision["body_moved_from"] == lo
        assert decision["body_moved"] == ["pdf", "body"]

    def test_machine_door_carries_the_body_on_same_pdf(self, store: Store) -> None:
        w = _paper(store, "w", pdf_sha="b" * 64)
        lo = _paper(store, "l", pdf_sha="b" * 64, body=_words(22, 600))
        review_id = _proposal(store, w, lo)
        report = consume_proposals(store, review=_Judge("approve"))
        assert report.applied == 1 and not _live(store, lo)
        assert _body_ords(store, w) == list(range(10))
        assert _body_ords(store, lo) == []
        assert _pdf_of(store, w) == "b" * 64
        (row,) = _decisions(store, review_id)
        assert row["body_moved_from"] == lo and row["body_moved"] == ["body"]

    def test_survivor_with_a_body_keeps_it(self, store: Store) -> None:
        text = _words(23, 600)
        w = _paper(store, "w", pdf_sha="c" * 64, body=text)
        lo = _paper(store, "l", pdf_sha="d" * 64, body=text[:-12] + _words(24, 12))
        review_id = _proposal(store, w, lo)
        report = consume_proposals(store, review=_Judge("approve"))
        assert report.applied == 1
        assert _body_ords(store, w) == list(range(10))
        assert _pdf_of(store, w) == "c" * 64
        (row,) = _decisions(store, review_id)
        assert "body_moved_from" not in row

    def test_accept_keeps_the_fuller_body_and_undo_restores_the_short_copy(
        self, store: Store, capsys: pytest.CaptureFixture[str]
    ) -> None:
        doi = "10.1234/full-body"
        short = _paper(
            store, "short", doi=doi, journal="Journal of Chemistry", body=_words(25)
        )
        full = _paper(
            store, "full", pdf_sha="f" * 64, body=_words(26, 6000), given="B."
        )
        review_id = _proposal(store, short, full)
        report = consume_proposals(store, review=_Judge("approve"))
        assert report.held == 1

        garden._accept(
            argparse.Namespace(review_id=str(review_id), by="reto", why=None), store
        )

        output = capsys.readouterr().out
        assert f"merged ref {short} into {full}" in output
        assert f"kept body from ref {full} (100 chunks)" in output
        assert not _live(store, short) and _live(store, full)
        assert _body_ords(store, full) == list(range(100))
        assert _body_ords(store, short) == list(range(10))
        assert _pdf_of(store, full) == "f" * 64
        with store.pool.connection() as conn:
            assert conn.execute(
                "SELECT ref_id FROM ref_identifiers WHERE id_kind = 'doi' AND id_value = %s",
                (doi,),
            ).fetchone() == (full,)
            assert conn.execute(
                "SELECT meta->>'journal' FROM refs WHERE ref_id = %s", (full,)
            ).fetchone() == ("Journal of Chemistry",)
        decision = next(
            row for row in _decisions(store, review_id) if row.get("applied")
        )
        assert decision["winner"] == full and decision["loser"] == short
        assert decision["body_kept_from"] == full and decision["body_chunks"] == 100

        undo_merge(store, decision["applied"])

        assert _live(store, short) and _live(store, full)
        assert _body_ords(store, short) == list(range(10))
        assert _body_ords(store, full) == list(range(100))
        with store.pool.connection() as conn:
            assert conn.execute(
                "SELECT ref_id FROM ref_identifiers WHERE id_kind = 'doi' AND id_value = %s",
                (doi,),
            ).fetchone() == (short,)

    def test_reversed_merge_carries_the_losers_pdf_to_a_pdf_less_survivor(
        self, store: Store
    ) -> None:
        short = _paper(
            store,
            "short",
            doi="10.1234/pdf-carry",
            pdf_sha="a" * 64,
            body=_words(27),
        )
        full = _paper(store, "full", body=_words(28, 6000))
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
                "VALUES ('pdf_sha256', %s, %s)",
                ("a" * 64, short),
            )
        review_id = _proposal(store, short, full)

        apply_merge(store, full, short, actor="reto", review_id=review_id)

        assert not _live(store, short) and _live(store, full)
        assert _body_ords(store, full) == list(range(100))
        assert _body_ords(store, short) == list(range(10))
        assert _pdf_of(store, full) == "a" * 64
        assert _pdf_of(store, short) is None
        with store.pool.connection() as conn:
            assert conn.execute(
                "SELECT ref_id FROM ref_identifiers "
                "WHERE id_kind = 'pdf_sha256' AND id_value = %s",
                ("a" * 64,),
            ).fetchone() == (full,)
            meta = conn.execute(
                "SELECT meta FROM refs WHERE ref_id = %s", (short,)
            ).fetchone()
        assert meta is not None
        assert meta[0]["garden_merge"]["body_moved"] == ["pdf"]
        (decision,) = _decisions(store, review_id)
        assert decision["body_moved_from"] == short
        assert decision["body_moved"] == ["pdf"]

    def test_both_bodiless_moves_nothing(self, store: Store) -> None:
        w = _paper(store, "w", pdf_sha="e" * 64)
        lo = _paper(store, "l", pdf_sha="e" * 64)
        review_id = _proposal(store, w, lo)
        apply_merge(store, lo, w, actor="reto", review_id=review_id)
        (row,) = _decisions(store, review_id)
        assert "body_moved_from" not in row
